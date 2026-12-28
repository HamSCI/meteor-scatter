"""ring_fs: slot WAVs served from the ring (core/ring_fs.py, ring.RingSlice).

The served bytes and WavStats must equal write_wav's for the same slot; a decoded slot must
reach the archive as the same file; nothing may be left in the spool or held in the ring.
"""

import io
import os
import tempfile
import time
import threading
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from ka9q import SlotClock

from meteor_scatter.core import ring_fs
from meteor_scatter.core.ring import Ring
from meteor_scatter.core.slot import SlotWorker
from meteor_scatter.core.wav import write_wav

SR = 12000
N = 15 * SR


def _audio(seed=1, nonfinite=False, amp=0.02):
    rng = np.random.default_rng(seed)
    x = (amp * rng.standard_normal(N)).astype(np.float32)
    x[50000:50400] *= 40                      # a ping
    if nonfinite:
        x[[10, 777, 123456]] = [np.nan, np.inf, -np.inf]
    return x


def _ring_with(x, chunk=480, gap=None):
    """A ring holding x at offset 1000 in packet-sized chunks; gap=(a, b) leaves a hole."""
    r = Ring(max_seconds=60, sample_rate=SR)
    for i in range(0, len(x), chunk):
        if gap and gap[0] <= i < gap[1]:
            continue
        r.push(x[i:i + chunk].copy(), 1000 + i)
    return r


def _write_wav_bytes(x, scale_db=None):
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "a.wav"
        stats = write_wav(path=p, samples=x, sample_rate=SR, scale_db=scale_db)
        return p.read_bytes(), stats


class RingSliceTests(unittest.TestCase):
    def test_slice_equals_extract_with_a_gap(self):
        r = _ring_with(_audio(), gap=(48000, 60000))
        ref = r.extract_by_offset(1000, N)
        sl = r.lease_by_offset(1000, N)
        np.testing.assert_array_equal(sl.read(0, N), ref)
        np.testing.assert_array_equal(sl.read(47990, 60010), ref[47990:60010])

    def test_slice_survives_eviction_and_clear(self):
        x = _audio()
        r = _ring_with(x)
        sl = r.lease_by_offset(1000, N)
        ref = r.extract_by_offset(1000, N)
        r.push(np.ones(70 * SR, dtype=np.float32), 1000 + N)   # evicts every slot chunk
        self.assertIsNone(r.extract_by_offset(1000, N))
        np.testing.assert_array_equal(sl.read(0, N), ref)
        r.clear()
        np.testing.assert_array_equal(sl.read(0, N), ref)

    def test_same_ninety_percent_rule(self):
        r = _ring_with(_audio(), gap=(0, 30000))
        self.assertIsNone(r.extract_by_offset(1000, N))
        self.assertIsNone(r.lease_by_offset(1000, N))

    def test_released_slice_refuses_reads(self):
        sl = _ring_with(_audio()).lease_by_offset(1000, N)
        sl.release()
        with self.assertRaises(ValueError):
            sl.read(0, 10)


class SliceWavTests(unittest.TestCase):
    CASES = [dict(seed=1), dict(seed=2, nonfinite=True), dict(seed=3, amp=0.0),
             dict(seed=4, scale_db=60.0), dict(seed=5, gap=(90000, 99000))]

    def test_bytes_and_stats_match_write_wav(self):
        for case in self.CASES:
            with self.subTest(**case):
                case = dict(case)
                scale_db, gap = case.pop("scale_db", None), case.pop("gap", None)
                r = _ring_with(_audio(**case), gap=gap)
                ref = r.extract_by_offset(1000, N)
                expected, est = _write_wav_bytes(ref, scale_db)
                sl = r.lease_by_offset(1000, N)
                st = ring_fs.slot_stats(sl, SR, scale_db)
                self.assertEqual(st.gain_db, est.gain_db)
                self.assertEqual(st.clipped_samples, est.clipped_samples)
                self.assertEqual(st.noise_dbfs, est.noise_dbfs)
                self.assertEqual(st.nonfinite_samples, est.nonfinite_samples)
                if scale_db is not None:
                    self.assertGreater(st.clipped_samples, 0)
                wav = ring_fs.SliceWav(sl, SR, st.gain_db)
                self.assertEqual(wav.size, len(expected))
                for step in (131072, 4096, 7, 44, 1 << 20):
                    got = b"".join(wav.read(step, o) for o in range(0, wav.size, step))
                    self.assertEqual(got, expected, f"read size {step}")
                rng = np.random.default_rng(9)
                for _ in range(200):
                    o = int(rng.integers(0, wav.size))
                    n = int(rng.integers(1, 9000))
                    self.assertEqual(wav.read(n, o), expected[o:o + n])


def _decoding_jt9(tmpdir, line):
    fake = Path(tmpdir) / "jt9"
    fake.write_text("#!/usr/bin/env python3\nimport sys\n"
                    "if '-h' in sys.argv:\n    print('jt9 --msk144')\nelse:\n"
                    + (f"    print({line!r})\n" if line else "")
                    + "    print('<DecodeFinished>   0   0        0')\n")
    fake.chmod(0o755)
    return str(fake)


class WorkerRingFsTests(unittest.TestCase):
    """The worker's ring_fs path with the file system unmounted: publish, decode, retire."""

    def _worker(self, td, line, msqp=None, spool_spots=False):
        clock = SlotClock(cadence_sec=15.0, sample_rate=SR, settle_sec=1.5)
        r = _ring_with(_audio())
        w = SlotWorker(ring=r, mode="msk144", frequency_hz=28145000, cadence_sec=15.0,
                       spool_dir=Path(td) / "spool" / "AI6VN" / "msk144",
                       log_fd=io.StringIO(), decoder_path=_decoding_jt9(td, line),
                       clock=clock, get_latest_rtp=lambda: None,
                       clock_lock=threading.Lock(), get_anchor_utc_now=lambda: None,
                       msqp=msqp, spool_spots=spool_spots)
        fs = ring_fs.RingFS(Path(td) / "mnt")
        fs.serving = True
        return w, r, fs

    def _run(self, w, r, fs, t0=1797206370.0):
        sl = r.lease_by_offset(1000, N)
        with mock.patch.object(ring_fs, "_current", fs):
            wav = w._publish_ring_wav(fs, sl, t0, 1000)
            self.assertEqual(fs.to_dict()["live_files"], 1)
            w._fork_decoder(wav, t0)
            for _ in range(200):
                w._reap_finished()
                if not w._pending_procs:
                    break
                time.sleep(0.05)
        return wav, sl

    def test_undecoded_slot_leaves_nothing(self):
        with tempfile.TemporaryDirectory() as td:
            w, r, fs = self._worker(td, line=None)
            wav, sl = self._run(w, r, fs)
            self.assertEqual(wav.parent, Path(td) / "mnt" / "AI6VN-msk144")
            self.assertTrue(sl.released)
            self.assertEqual(fs.to_dict()["live_files"], 0)
            self.assertEqual(w._slot_stats, {})
            spool = Path(td) / "spool"
            # jt9's own -a work dir (decdata, plotspec) is not a slot file.
            self.assertEqual([p for p in spool.rglob("*")
                              if p.is_file() and "work_" not in str(p)], [])

    def test_verify_mode_checks_the_slot_and_leaves_nothing(self):
        with tempfile.TemporaryDirectory() as td:
            w, r, fs = self._worker(td, line=None)
            with mock.patch.object(ring_fs, "VERIFY", True):
                self._run(w, r, fs)
            self.assertEqual(fs.stats["verified"], 1)
            self.assertEqual(fs.stats["verify_mismatches"], 0)
            spool = Path(td) / "spool"
            self.assertEqual([p for p in spool.rglob("*")
                              if p.is_file() and "work_" not in str(p)], [])

    def test_decoded_slot_reaches_the_archive_as_write_wav_bytes(self):
        from meteor_scatter.core.archive import Archive
        from meteor_scatter.core.frontend import FrontendLog
        from meteor_scatter.core.msqp import MsqpChannel
        from meteor_scatter.core.noise_watch import NoiseWatch
        with tempfile.TemporaryDirectory() as td:
            ch = MsqpChannel(Archive(Path(td) / "arch", 90, 2), FrontendLog(), 28145000,
                             "AC0G/B4", None, NoiseWatch(None), "test", preset="usb",
                             capture="usb")
            w, r, fs = self._worker(td, "000000  -5  0.2 1500 & CQ AC0G EM38", msqp=ch,
                                    spool_spots=True)
            expected, _ = _write_wav_bytes(r.extract_by_offset(1000, N))
            wav, sl = self._run(w, r, fs)
            kept = [p for p in (Path(td) / "arch").rglob("*.wav")]
            self.assertEqual(len(kept), 1)
            self.assertEqual(kept[0].read_bytes(), expected)
            self.assertEqual(fs.stats["materialized"], 1)
            self.assertTrue(sl.released)
            spool = Path(td) / "spool" / "AI6VN" / "msk144"
            self.assertEqual(sorted(p.name for p in spool.glob("*.wav")), [])
            self.assertEqual(len(list(spool.glob("*.spots.txt"))), 1)


@unittest.skipUnless(os.path.exists("/dev/fuse") and os.environ.get("RING_FS_MOUNT_TEST") == "1",
                     "set RING_FS_MOUNT_TEST=1 on a host with libfuse3 and mfusepy")
class MountTests(unittest.TestCase):
    def test_served_file_reads_back_as_write_wav(self):
        with tempfile.TemporaryDirectory() as td:
            fs = ring_fs.RingFS(Path(td) / "mnt")
            self.assertTrue(fs.start())
            try:
                r = _ring_with(_audio())
                expected, _ = _write_wav_bytes(r.extract_by_offset(1000, N))
                for k in range(20):
                    sl = r.lease_by_offset(1000 + (k % 3), N - (k % 2) * SR)
                    st = ring_fs.slot_stats(sl, SR, None)
                    p = fs.publish("AI6VN-msk144/same.wav", ring_fs.SliceWav(sl, SR, st.gain_db))
                    got = p.read_bytes()
                    ref, _ = _write_wav_bytes(r.extract_by_offset(1000 + (k % 3),
                                                                  N - (k % 2) * SR))
                    self.assertEqual(got, ref)
                    self.assertIn("same.wav", os.listdir(p.parent))
                    fs.remove("AI6VN-msk144/same.wav")
                self.assertEqual(expected[:44], ring_fs.int16_wav_header(SR, N))
            finally:
                fs.stop()
            self.assertFalse(fs.mounted)


class MountTimeoutTests(unittest.TestCase):
    def test_a_mount_that_times_out_leaves_no_thread(self):
        """B3-dev review: a slow mount must not leave the FUSE thread behind."""
        import types
        fake = types.SimpleNamespace(Operations=object, FuseOSError=OSError,
                                     FUSE=lambda *a, **k: time.sleep(0.5))
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(ring_fs, "_load_mfusepy", lambda: fake):
            fs = ring_fs.RingFS(Path(td) / "mnt")
            self.assertFalse(fs.start(timeout=0.1))
            self.assertFalse(fs._thread.is_alive())
            self.assertIsNone(ring_fs.current())


class Ka9qDeliveryTests(unittest.TestCase):
    """RingSlice holds the ring's chunk arrays instead of copying them, which is
    only safe while ka9q-python hands over a new array per delivery that shares
    no memory with a packet buffer (B3-dev review).  If a buffer pool ever
    changes that, this fails instead of audio being corrupted silently."""

    def test_each_delivery_is_a_new_array_owning_its_samples(self):
        from ka9q._delivery import DeliveryAssembler
        from ka9q.stream_quality import StreamQuality
        out = []
        asm = DeliveryAssembler(sample_rate=SR, deliver_interval=1)
        q = StreamQuality()
        for k in range(3):
            pkt = np.full(240, k + 1, dtype=np.float32)    # one packet, one piece
            asm.add([pkt], [], 1000 + 240 * k, q, lambda s, qq: out.append(s))
            pkt[:] = -9.0                                  # the buffer is reused
        self.assertEqual(len(out), 3)
        for k, s in enumerate(out):
            np.testing.assert_array_equal(s, np.full(240, k + 1, dtype=np.float32))
        self.assertFalse(np.shares_memory(out[0], out[1]))


class InheritedFdTests(unittest.TestCase):
    """The unit's root ring_fs_mount makes the mount; the daemon serves the fd."""

    def test_fd_names(self):
        r, w = os.pipe()                 # a free fd stands in for /dev/fuse
        try:
            names = ["other"] * (r - 3) + ["ringfs"]
            env = {"LISTEN_PID": str(os.getpid()), "LISTEN_FDS": str(len(names)),
                   "LISTEN_FDNAMES": ":".join(names)}
            os.set_inheritable(r, True)
            with mock.patch.dict(os.environ, env):
                self.assertEqual(ring_fs.inherited_fuse_fd(), r)
                self.assertFalse(os.get_inheritable(r))
            with mock.patch.dict(os.environ, dict(env, LISTEN_PID="1")):
                self.assertIsNone(ring_fs.inherited_fuse_fd())
        finally:
            os.close(r)
            os.close(w)

    def test_up_only_once_init_is_answered(self):
        import types
        for answers in (True, False):
            seen = {}

            def fake_fuse(ops, target, **kw):
                seen["target"] = target
                if answers:
                    ops.init("/")
                time.sleep(0.3)

            fake = types.SimpleNamespace(Operations=object, FuseOSError=OSError,
                                         FUSE=fake_fuse)
            with tempfile.TemporaryDirectory() as td, \
                    mock.patch.object(ring_fs, "_load_mfusepy", lambda: fake), \
                    mock.patch.object(ring_fs.subprocess, "run",
                                      side_effect=AssertionError("no fusermount3")):
                fs = ring_fs.RingFS(Path(td) / "mnt", fuse_fd=7)
                self.assertIs(fs.start(timeout=0.2), answers)
                self.assertEqual(seen["target"], "/dev/fd/7")
                self.assertFalse((Path(td) / "mnt").exists())
                fs.stop()


class NoFusermountTests(unittest.TestCase):
    def test_library_only_station_stops_cleanly(self):
        """A library-only station has no fusermount3; nothing raises on the way out."""
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(ring_fs.subprocess, "run",
                                  side_effect=FileNotFoundError("fusermount3")), \
                mock.patch.object(ring_fs.RingFS, "mounted",
                                  new_callable=mock.PropertyMock, return_value=True):
            fs = ring_fs.RingFS(Path(td) / "mnt")
            fs._fusermount_unmount()
            fs.stop()
