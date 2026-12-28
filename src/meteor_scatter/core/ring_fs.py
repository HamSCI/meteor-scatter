"""ring_fs: slot WAVs served straight from the ring, with no file written.

Opt-in with METEOR_SCATTER_RING_FS=1.  The daemon mounts a small read-only FUSE file system
(libfuse3 through mfusepy) at METEOR_SCATTER_RING_FS_DIR, default $RUNTIME_DIRECTORY/ringfs
when the unit sets RuntimeDirectory=, else <spool_dir>/.ringfs.  Each
slot appears there as <radiod>-<mode>/<the spool name>, a 16-bit WAV whose bytes are made on
demand from the ring's own chunks (ring.RingSlice): the same bytes write_wav would have put in
the spool, without the 360 KB per channel per 15 s slot written to disk and read back.  jt9
reads it like any file.  A slot jt9 decoded something in is written to the spool for real
before the MSQP archive takes it, so the archive is unchanged.

capture = "iq" keeps writing real files (its I/Q record and the audio made from it).
Without mfusepy or libfuse3, or when the mount fails, the daemon logs it and writes WAVs as
before.  Mounting itself needs fusermount3 (setuid), which NoNewPrivileges=true and a
capability bounding set without CAP_SYS_ADMIN prevent.  Instead the unit can mount as root
with ring_fs_mount and pass the /dev/fuse fd in (systemd's fd store); the daemon serves it
as "/dev/fd/N" and keeps its full sandbox.

METEOR_SCATTER_RING_FS_VERIFY=1 (a check, for trials): each slot also keeps the plain
extracted copy, and when the decode finishes the bytes served are compared with that copy
rendered through the same writer.  A mismatch logs an ERROR.
"""

from __future__ import annotations

import errno
import logging
import os
import stat
import struct
import subprocess
import threading
import time
from pathlib import Path
from typing import Dict, Optional

import numpy as np

from meteor_scatter.core.ring import RingSlice
from meteor_scatter.core.wav import WavStats, _peak_norm_gain_db, _to_int16, sanitize

logger = logging.getLogger(__name__)

HEADER_BYTES = 44
VERIFY = os.environ.get("METEOR_SCATTER_RING_FS_VERIFY", "") == "1"

_current: Optional["RingFS"] = None


def current() -> Optional["RingFS"]:
    """The serving RingFS of this process, or None."""
    fs = _current
    return fs if fs is not None and fs.serving else None


def int16_wav_header(sample_rate: int, n_samples: int) -> bytes:
    """Exactly write_wav's header: mono 16-bit PCM."""
    data_size = 2 * n_samples
    return struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", 36 + data_size, b"WAVE", b"fmt ", 16,
                       1, 1, sample_rate, sample_rate * 2, 2, 16, b"data", data_size)


def slot_stats(sl: RingSlice, sample_rate: int, scale_db: Optional[float]) -> WavStats:
    """The WavStats write_wav would return for this slot, read from the slice one second at
    a time: gain (scale_db, or peak-normalize to -1 dBFS), clipping, noise floor, non-finite
    count.  Same arithmetic as write_wav/quiet_floor_dbfs, block by block."""
    n = sl.n_samples
    block = max(1, sample_rate // 10)
    n_blocks = n // block
    span = block * 10
    peak = 0.0
    bad = 0
    rms_parts = []
    for a in range(0, n, span):
        x = sl.read(a, a + span)
        finite = np.isfinite(x)
        bad += int(x.size - np.count_nonzero(finite))
        clean = np.where(finite, x, 0).astype(x.dtype) if not finite.all() else x
        if clean.size:
            peak = max(peak, float(np.abs(clean).max()))
        # quiet_floor_dbfs over the whole blocks only, on the samples as they are.
        b_end = min(a + span, n_blocks * block)
        if b_end > a:
            xb = x[: b_end - a].astype(np.float64).reshape(-1, block)
            fb = np.isfinite(xb)
            counts = fb.sum(axis=1)
            sq = np.where(fb, xb, 0.0) ** 2
            live = counts > 0
            if live.any():
                rms_parts.append(np.sqrt(sq.sum(axis=1)[live] / counts[live]))
    gain_db = scale_db if scale_db is not None else _peak_norm_gain_db(
        np.array([peak], dtype=np.float32))
    noise = None
    if rms_parts:
        floor = float(np.percentile(np.concatenate(rms_parts), 10))
        if floor > 0.0:
            noise = 20.0 * np.log10(floor)
    clipped = 0
    for a in range(0, n, span):
        clean, _ = sanitize(sl.read(a, a + span))
        clipped += _to_int16(clean, gain_db)[1]
    return WavStats(gain_db=gain_db, clipped_samples=clipped, noise_dbfs=noise,
                    nonfinite_samples=bad)


class SliceWav:
    """A virtual 16-bit WAV of one RingSlice at a fixed gain."""

    def __init__(self, sl: RingSlice, sample_rate: int, gain_db: float):
        self.slice = sl
        self.sample_rate = int(sample_rate)
        self.gain_db = float(gain_db)
        self.header = int16_wav_header(self.sample_rate, sl.n_samples)
        self.size = HEADER_BYTES + 2 * sl.n_samples
        self.mtime_ns = time.time_ns()
        self.opens = 0

    def read(self, size: int, offset: int) -> bytes:
        end = min(self.size, offset + size)
        if offset >= end:
            return b""
        out = []
        if offset < HEADER_BYTES:
            out.append(self.header[offset:min(end, HEADER_BYTES)])
        if end > HEADER_BYTES:
            b0 = max(offset, HEADER_BYTES) - HEADER_BYTES
            b1 = end - HEADER_BYTES
            i0, i1 = b0 // 2, (b1 + 1) // 2
            clean, _ = sanitize(self.slice.read(i0, i1))
            data = _to_int16(clean, self.gain_db)[0].astype("<i2").tobytes()
            out.append(data[b0 - 2 * i0:b1 - 2 * i0])
        return b"".join(out)


def _load_mfusepy():
    os.environ.setdefault("FUSE_LIBRARY_NAME", "fuse3")
    import mfusepy  # noqa: WPS433  (imported only when ring_fs is on)
    return mfusepy


def inherited_fuse_fd(name: str = "ringfs") -> Optional[int]:
    """The /dev/fuse fd systemd passed us (LISTEN_FDNAMES), already mounted
    by ring_fs_mount as root; None when there is none."""
    try:
        if int(os.environ.get("LISTEN_PID", "0")) != os.getpid():
            return None
        n = int(os.environ.get("LISTEN_FDS", "0"))
    except ValueError:
        return None
    names = os.environ.get("LISTEN_FDNAMES", "").split(":")
    for i in range(n):
        if i < len(names) and names[i] == name:
            fd = 3 + i
            os.set_inheritable(fd, False)       # never into wsprd/jt9
            return fd
    return None


class RingFS:
    """A read-only FUSE tree of SliceWav files, one directory level deep.

    libfuse's loop runs single-threaded in a daemon thread of the daemon, so reads come
    straight from the daemon's own rings.
    """

    def __init__(self, mountpoint: Path, fuse_fd: Optional[int] = None):
        self.mountpoint = Path(mountpoint)
        # Set: serve this already-mounted /dev/fuse fd (ring_fs_mount made the
        # mount as root) instead of mounting through setuid fusermount3.
        self.fuse_fd = fuse_fd
        self._ready = threading.Event()
        self._files: Dict[str, SliceWav] = {}
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._error: Optional[BaseException] = None
        self.serving = False
        self.stats = {"published": 0, "released": 0, "bytes_read": 0,
                      "materialized": 0, "verified": 0, "verify_mismatches": 0}

    # -- publishing (worker side) --------------------------------------------

    def path_for(self, key: str) -> Path:
        return self.mountpoint / key

    def key_for(self, path: Path) -> Optional[str]:
        """The key of a path this file system serves, else None."""
        try:
            rel = Path(path).relative_to(self.mountpoint)
        except ValueError:
            return None
        return rel.as_posix()

    def publish(self, key: str, wav: SliceWav) -> Path:
        with self._lock:
            old = self._files.pop(key, None)
            self._files[key] = wav
            self.stats["published"] += 1
        if old is not None:
            self._retire(old)
        return self.path_for(key)

    def get(self, key: str) -> Optional[SliceWav]:
        with self._lock:
            return self._files.get(key)

    def remove(self, key: str) -> None:
        with self._lock:
            wav = self._files.pop(key, None)
        if wav is not None:
            self._retire(wav)

    def _retire(self, wav: SliceWav) -> None:
        wav.slice.release()
        self.stats["released"] += 1

    def to_dict(self) -> dict:
        with self._lock:
            live = len(self._files)
        return {"mountpoint": str(self.mountpoint), "live_files": live,
                "serving": self.serving, **self.stats}

    # -- mount ---------------------------------------------------------------

    @property
    def mounted(self) -> bool:
        return os.path.ismount(self.mountpoint)

    def start(self, timeout: float = 20.0) -> bool:
        """Mount and serve.  Must be called from the main thread: libfuse installs
        SIGINT/SIGTERM/SIGHUP handlers when it starts, and this puts Python's back
        afterwards.  Returns False (logged) on failure."""
        global _current
        import signal as _signal
        try:
            mfusepy = _load_mfusepy()
        except Exception as e:                                # noqa: BLE001
            logger.warning("ring_fs: cannot load mfusepy/libfuse3 (%s); writing real WAVs", e)
            return False
        if self.fuse_fd is None:
            self._unmount_stale()
            self.mountpoint.mkdir(parents=True, exist_ok=True)
        saved = {s: _signal.getsignal(s)
                 for s in (_signal.SIGINT, _signal.SIGTERM, _signal.SIGHUP)}
        ops = _make_operations(mfusepy, self)

        target = (f"/dev/fd/{self.fuse_fd}" if self.fuse_fd is not None
                  else str(self.mountpoint))

        def run():
            try:
                # direct_io: every read reaches us, so nothing is kept in the page cache.
                # Zero timeouts: names can repeat, and a cached size would be stale.
                mfusepy.FUSE(ops, target, foreground=True,
                             nothreads=True, ro=True, default_permissions=True,
                             direct_io=True, entry_timeout=0, attr_timeout=0,
                             negative_timeout=0,
                             fsname="meteor-ringfs", subtype="meteor-ringfs")
            except BaseException as e:                        # noqa: BLE001
                self._error = e
                logger.warning("ring_fs: FUSE loop ended: %s", e)
            finally:
                self.serving = False

        self._thread = threading.Thread(target=run, name="ring-fs", daemon=True)
        self._thread.start()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not self._is_up():
            if not self._thread.is_alive():
                break
            time.sleep(0.05)
        for s, h in saved.items():
            if h is not None:
                try:
                    _signal.signal(s, h)
                except (ValueError, OSError):
                    pass
        if not self._is_up():
            # A slow mount may still come up after we give up: take it down
            # and end the FUSE thread, or it would outlive this RingFS with
            # nobody to stop it (B3-dev review, 2026-12-24).
            self._abandon()
            logger.warning("ring_fs: mount at %s failed (%s); writing real WAVs",
                           self.mountpoint, self._error or "timed out")
            return False
        self.serving = self._thread.is_alive()
        _current = self
        logger.info("ring_fs: serving slot WAVs from the ring at %s%s", self.mountpoint,
                    " (verifying every slot)" if VERIFY else "")
        return True

    def _is_up(self) -> bool:
        # With an inherited fd the mount exists before we serve it: up means
        # libfuse has answered the kernel's INIT.
        return self._ready.is_set() if self.fuse_fd is not None else self.mounted

    def _fusermount_unmount(self) -> None:
        """Lazy unmount of a mount we made ourselves (no-fd mode).  A station
        with only libfuse3 has no fusermount3; that is not an error here."""
        try:
            subprocess.run(["fusermount3", "-u", "-z", str(self.mountpoint)],
                           capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError) as e:
            logger.warning("ring_fs: could not unmount %s: %s", self.mountpoint, e)

    def _abandon(self) -> None:
        """Unmount (lazily) whatever the FUSE thread mounted and wait for it."""
        if self.fuse_fd is not None:
            # Not ours to unmount (no privilege); the unit's ExecStopPost does.
            # The loop never got INIT, so nothing will open a file here.
            return
        self._fusermount_unmount()
        if self._thread is not None:
            self._thread.join(timeout=10)

    def stop(self) -> None:
        global _current
        self.serving = False
        if _current is self:
            _current = None
        if self.mounted and self.fuse_fd is None:
            self._fusermount_unmount()
        with self._lock:
            files, self._files = list(self._files.values()), {}
        for wav in files:
            self._retire(wav)

    def _unmount_stale(self) -> None:
        """A daemon killed without unmounting leaves a dead mount ("Transport endpoint is
        not connected"); clear it."""
        try:
            os.stat(self.mountpoint)
            stale = False
        except OSError as e:
            stale = e.errno == errno.ENOTCONN
        if stale or self.mounted:
            self._fusermount_unmount()


def _make_operations(mfusepy, fs: RingFS):
    FuseOSError = mfusepy.FuseOSError
    uid, gid = os.getuid(), os.getgid()
    start_ns = time.time_ns()
    dir_attr = {"st_mode": stat.S_IFDIR | 0o755, "st_nlink": 2, "st_uid": uid,
                "st_gid": gid, "st_size": 0, "st_mtime": start_ns,
                "st_ctime": start_ns, "st_atime": start_ns}

    class Ops(mfusepy.Operations):
        use_ns = True

        def init(self, path):
            fs._ready.set()             # the kernel's INIT is answered

        def _get(self, path: str) -> SliceWav:
            wav = fs.get(path.lstrip("/"))
            if wav is None:
                raise FuseOSError(errno.ENOENT)
            return wav

        def getattr(self, path, fh=None):
            key = path.strip("/")
            if not key:
                return dir_attr
            wav = fs.get(key)
            if wav is not None:
                return {"st_mode": stat.S_IFREG | 0o444, "st_nlink": 1,
                        "st_uid": uid, "st_gid": gid, "st_size": wav.size,
                        "st_mtime": wav.mtime_ns, "st_ctime": wav.mtime_ns,
                        "st_atime": wav.mtime_ns}
            with fs._lock:
                is_dir = any(k.startswith(key + "/") for k in fs._files)
            if is_dir:
                return dir_attr
            raise FuseOSError(errno.ENOENT)

        def readdir(self, path, fh):
            prefix = path.strip("/")
            prefix = prefix + "/" if prefix else ""
            with fs._lock:
                keys = list(fs._files)
            names = {k[len(prefix):].split("/", 1)[0] for k in keys if k.startswith(prefix)}
            return [".", ".."] + sorted(names)

        def open(self, path, flags):
            if flags & (os.O_WRONLY | os.O_RDWR):
                raise FuseOSError(errno.EROFS)
            self._get(path).opens += 1
            return 0

        def read(self, path, size, offset, fh):
            wav = self._get(path)
            try:
                data = wav.read(size, offset)
            except ValueError:                 # slice released mid-read
                raise FuseOSError(errno.EIO)
            fs.stats["bytes_read"] += len(data)
            return data

        def statfs(self, path):
            return {"f_bsize": 4096, "f_frsize": 4096, "f_blocks": 0, "f_bfree": 0,
                    "f_bavail": 0, "f_files": len(fs._files), "f_ffree": 0,
                    "f_namemax": 255}

    return Ops()
