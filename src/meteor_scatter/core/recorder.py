"""MeteorScatterRecorder: orchestrates one or more radiod sources.

A single MeteorScatterRecorder process drives one ``ReceiverManager`` per
source (= one radiod control plane).  Legacy single-radiod
deployments pass a one-element list and behavior is unchanged.
Multi-source deployments pass several blocks and the same process
talks to a local radiod plus remote radiods over the LAN — mirrors
wspr-recorder's multi-source pattern.

MeteorScatterRecorder remains responsible for the process-global concerns
(chrony settle gate, spot deposit to the SQLite sink via the cycle
batcher, lifetime keepalive thread, stats aggregator, main loop,
watchdog, signal handling).  Per-radiod provisioning lives in
:class:`ReceiverManager`.  Decoded MSK144 spots are deposited into the
shared ``psk.spots`` sink (per-row ``mode="msk144"``) and delivered by the
single-host uploader's psk→PSKReporter pipeline (the same stream psk-recorder
uses; see :mod:`meteor_scatter.core.ch_tailer`).
"""

from __future__ import annotations

import functools
import logging
import os
import signal
import threading
import time
from pathlib import Path
from typing import Optional, Union

from meteor_scatter.config import (
    derive_source_key,
    get_freqs,
    get_msqp,
    get_variant,
    resolve_radiod_status,
)
# ChannelSink imports numpy via meteor_scatter.core.stream — kept under
# TYPE_CHECKING so this module imports cleanly in lightweight test
# environments without numpy.  The real instantiation lives in
# ReceiverManager.provision_channels which lazy-imports stream.
from typing import TYPE_CHECKING
if TYPE_CHECKING:  # pragma: no cover
    from meteor_scatter.core.stream import ChannelSink
from meteor_scatter.core.backlog import BacklogMonitors
from meteor_scatter.core.ch_tailer import ChTailer, _default_writer_factory
from meteor_scatter.core.cycle_batcher import MeteorScatterCycleBatcher
# MSK144 spots are attempted QSOs → uploaded to PSKReporter the same way
# FT4/FT8 are (psk-recorder's HsPskReporterUploader).  The ChTailer
# deposits rows into sigmond's local SQLite sink (psk.spots); the
# uploader pumps that queue to pskreporter.info via the hs-uploader
# PskReporterTcp transport (which maps mode "msk144" → "MSK144").
from meteor_scatter.core.hs_uploader_shim import HsPskReporterUploader
from meteor_scatter.core.receiver_manager import (
    RadiodUnavailable,
    ReceiverManager,
)

logger = logging.getLogger(__name__)

# The MSQP archive is pruned to its age/size caps this often (stats thread).
MSQP_PRUNE_INTERVAL_SEC = 3600.0


def _software_version() -> str:
    """``<package version>+<git short sha>`` — spot rows and MSQP sidecars."""
    try:
        from meteor_scatter.version import GIT_INFO
        short = (GIT_INFO or {}).get("short", "")
    except Exception:
        short = ""
    try:
        from importlib.metadata import version as pkg_version
        ver = pkg_version("meteor-scatter")
    except Exception:
        ver = "0.1.0"
    return f"{ver}+{short}" if short else ver


def _supervise(name, alive, fn, *args):
    """Run a background-thread loop, converting a silent thread death into a
    loud log + backed-off auto-restart.

    These loops already guard their expected per-iteration errors inline, so
    an exception reaching here is unexpected -- and a bare daemon thread that
    dies takes its subsystem (spot batching / channel-lifetime refresh /
    stats) down silently, with no operator signal and (for the batcher) an
    unbounded _batches backlog.  Re-invoke the loop after a capped backoff
    while the daemon is still running.  ``alive`` is a predicate (e.g.
    ``lambda: self._running``); ``fn`` returns normally only on a stop.
    """
    backoff = 1.0
    while alive():
        try:
            fn(*args)
            return
        except Exception:
            logger.exception("%s thread crashed unexpectedly", name)
            if not alive():
                return
            time.sleep(backoff)
            backoff = min(backoff * 2.0, 30.0)
            logger.warning("%s thread restarting after crash", name)


class _ProgressGate:
    """Decide whether to pet the systemd watchdog from a data-path progress
    signal, so a *wedged* (not crashed) daemon stops pinging and gets
    restarted while a healthy-but-idle one keeps pinging.

    ``update(progress, now)`` returns True to ping, False to withhold.
    Withholds only after the progress counter has stalled past ``stall_sec``;
    enforcement of that threshold begins only once progress has advanced at
    least once.  A separate, longer ``startup_grace_sec`` covers the
    never-progressed case (dead-from-start) without false-firing during slow
    provisioning.  ``progress is None`` means "unknown" -> always ping
    (fail-safe: uncertainty must never withhold the ping).
    """

    def __init__(self, stall_sec, startup_grace_sec=None):
        self._stall = stall_sec
        self._startup_grace = (
            startup_grace_sec if startup_grace_sec is not None
            else stall_sec * 2
        )
        self._last = None
        self._last_advance = None
        self._seen = False
        self._start = None

    def update(self, progress, now) -> bool:
        if self._start is None:
            self._start = now
        if progress is None:
            return True
        if self._last_advance is None:
            self._last = progress
            self._last_advance = now
        if progress != self._last:
            self._last = progress
            self._last_advance = now
            self._seen = True
        if self._seen:
            stalled = (now - self._last_advance) > self._stall
        else:
            stalled = (now - self._start) > self._startup_grace
        return not stalled


def _env_float(name: str, default: float, *, scale: float = 1.0) -> float:
    """Parse a positive float env var.  `scale` converts the env-var
    unit to the constant's unit (e.g. 1e-6 for µs→s) and is applied
    consistently to BOTH the env value and the default so the caller
    states `default` in the env-var's natural unit.  Invalid or
    non-positive values fall back to `default * scale` with a warning."""
    raw = os.environ.get(name)
    if raw is None:
        return default * scale
    try:
        v = float(raw) * scale
        if v <= 0:
            raise ValueError("must be > 0")
        return v
    except (ValueError, TypeError):
        logger.warning(
            "meteor-scatter: ignoring invalid %s=%r (using default %g)",
            name, raw, default,
        )
        return default * scale


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        v = int(raw)
        if v < 1:
            raise ValueError("must be >= 1")
        return v
    except (ValueError, TypeError):
        logger.warning(
            "meteor-scatter: ignoring invalid %s=%r (using default %d)",
            name, raw, default,
        )
        return default



def _sqlite_sink_available() -> bool:
    """True when the SQLite sink the hs-uploader reads from is in play.

    Mirrors `hs_uploader.sources.sqlite._ConnectionConfig.from_env`:
    an explicit `SIGMOND_SQLITE_PATH`, or the default sink file already
    on disk.  When the sink is in play the hs-uploader shim selects
    `SqliteSource`, so the per-slot `.spots.txt` spool files would
    never be consumed — the recorder skips writing them.
    """
    if (os.environ.get("SIGMOND_SQLITE_PATH") or "").strip():
        return True
    return Path("/var/lib/sigmond/sink.db").exists()


class _StopRequested(Exception):
    """A stop signal arrived while waiting for radiod at startup."""


class _EpisodeGuard:
    """For one waiting episode: quiet the per-try log lines, pet the watchdog.

    Per-try records at or below ERROR from ka9q and from the client's
    receiver manager are dropped, so an outage logs the episode's one
    WARNING and one INFO and nothing between.  A thread sends WATCHDOG=1
    every half WATCHDOG_USEC (floor 1 s), because provisioning against a
    radiod that resolves but stays silent blocks for up to two minutes
    with no chance to pet from the caller.  A missing, zero or negative
    WATCHDOG_USEC means no petting.  Call start(), then stop() in a finally.
    """

    class _Drop(logging.Filter):
        def filter(self, record):
            return record.levelno > logging.ERROR

    def __init__(self, notify, logger_names):
        self._notify = notify
        self._names = tuple(logger_names)
        self._filter = self._Drop()
        self._stop = threading.Event()
        self._thread = None
        try:
            usec = int(os.environ.get("WATCHDOG_USEC", "0"))
        except ValueError:
            usec = 0
        self._period = max(1.0, usec / 1_000_000 / 2) if usec > 0 else None

    def start(self):
        for name in self._names:
            logging.getLogger(name).addFilter(self._filter)
        if self._period is not None:
            self._thread = threading.Thread(
                target=self._pet, name="watchdog-pet", daemon=True)
            self._thread.start()

    def _pet(self):
        while not self._stop.wait(self._period):
            self._notify(b"WATCHDOG=1")

    def stop(self):
        for name in self._names:
            logging.getLogger(name).removeFilter(self._filter)
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
            self._thread = None


class MeteorScatterRecorder:
    """Orchestrates one or more ReceiverManagers from a single process.

    Accepts either a single ``radiod_block`` (legacy single-source
    deployments via ``--radiod-id``) or a list of blocks (multi-source
    deployments where the same process drives several radiods).
    """

    def __init__(
        self,
        config: dict,
        radiod_blocks: Union[dict, list[dict]],
        *,
        reporter_id: Optional[str] = None,
    ):
        self._config = config
        self._variant = get_variant(config)
        if self._variant:
            logger.info(
                "variant %s: side-by-side instance; spots stay local "
                "(no sender, sink rows local=1)", self._variant)
        self._reporter_id = reporter_id
        # Accept dict (legacy single-source) or list (multi-source).
        # Internal storage is always a list for uniform iteration.
        if isinstance(radiod_blocks, dict):
            self._radiod_blocks: list[dict] = [radiod_blocks]
        else:
            self._radiod_blocks = list(radiod_blocks)
        if not self._radiod_blocks:
            raise ValueError(
                "MeteorScatterRecorder requires at least one [[radiod]] block"
            )
        # Convenience handles for code that pre-dated multi-source.
        # ``_radiod`` / ``_radiod_id`` refer to the FIRST block — only
        # safe for fields that are global across sources (e.g. station
        # info lives at config root, not the block).  Per-source state
        # — including the canonical ``rx_source`` tag — belongs in
        # the corresponding ReceiverManager.
        self._radiod = self._radiod_blocks[0]
        # Phase 6: canonical identifier is the mDNS status name.
        self._radiod_id = resolve_radiod_status(self._radiod)
        self._paths = config.get("paths", {})
        self._station = config.get("station", {})

        spool_root = Path(
            self._paths.get("spool_dir", "/var/lib/meteor-scatter"),
        )
        log_dir = Path(self._paths.get("log_dir", "/var/log/meteor-scatter"))

        # radiod LIFETIME tag (ka9q-python ≥3.13.0).  0 = an explicit
        # LIFETIME 0 (never expires) + no keep-alive; >0 = self-destruct after N frames,
        # refreshed at frames/4 cadence while we're alive.  See DEFAULTS
        # in config.py.  Phase A of the WSPR fix proved the keepalive-
        # vs-expiry race wedges channels at Template defaults under
        # multi-source load; multi-source deployments should leave this at 0.
        proc = config.get("processing", {})
        self._radiod_lifetime_frames: int = int(
            proc.get("radiod_lifetime_frames", 0)
        )

        # One ReceiverManager per radiod_block; process-global state
        # (uploaders, lifetime thread, stats thread) lives below.
        self._receivers: list[ReceiverManager] = [
            ReceiverManager(
                config=config,
                radiod_block=block,
                spool_root=spool_root,
                log_dir=log_dir,
                radiod_lifetime_frames=self._radiod_lifetime_frames,
                reporter_id=self._reporter_id,
            )
            for block in self._radiod_blocks
        ]

        # Populated by _start_uploaders() with the HsPskReporterUploader
        # (unless METEOR_SCATTER_DELIVERY_MODE disables it).  _shutdown
        # iterates this to stop each uploader cleanly.
        self._uploaders: list = []
        self._running = False
        # Set by the signal handler so a startup wait for radiod ends at once.
        self._stop_event = threading.Event()

        # Aggregate of every ReceiverManager's lifetime entries —
        # populated after ``provision_channels`` and refreshed by the
        # single process-global keepalive thread so we don't spawn
        # N threads for N sources.
        self._lifetime_entries: list[tuple[object, int]] = []
        # Recorded so a scoped rebuild can repeat the original call.
        self._provision_kwargs: dict = {}
        # One MsqpRuntime per ReceiverManager (core/msqp.py), built in
        # _provision_all_receivers; a scoped rebuild reuses its source's.
        self._msqp_runtimes: dict = {}
        self._msqp_last_prune: Optional[float] = None
        # One ladder per source: a fault on one radiod must never
        # escalate a healthy peer.
        self._ladders: dict = {}
        self._delivered_prev: dict = {}
        self._lifetime_thread: Optional[threading.Thread] = None

        # Phase C: one MeteorScatterCycleBatcher per process; all
        # ReceiverManagers' ChTailers feed it.  Started in run()
        # before tailers spawn; stopped in _shutdown() after them.
        self._cycle_batcher: Optional[MeteorScatterCycleBatcher] = None

    # --- Per-source iteration helpers ---------------------------------

    @property
    def receivers(self) -> list[ReceiverManager]:
        """Read-only access to the per-source ReceiverManagers."""
        return list(self._receivers)

    def _iter_sinks(self):
        """Yield every ChannelSink across every ReceiverManager."""
        for rx in self._receivers:
            for sink in rx.sinks:
                yield sink

    # Settled-capture gate (V1 fix per
    # docs/TIMING-PIPELINE-WIRING.md §6.6 / §10.3).  Block on
    # ensure_channel() until chrony has reported a settled state
    # for SETTLE_REQUIRED_CYCLES consecutive readings, so the
    # per-channel ChannelInfo anchors captured by ka9q-python
    # inherit an ε_0 ≈ 0 system_time.  Without this gate, channels
    # whose SSRCs were created before chrony settled (or before a
    # radiod restart) carry stale anchors and produce slot
    # timestamps wrong by minutes to hours — corrupting psk.spots'
    # UTC field silently.  Verified 2026-05-11.
    #
    # Defaults assume bare-metal hosts with hardware GPS PPS where
    # chrony tracks within tens of µs.  On VMs and hosts with looser
    # discipline, chrony's Last offset may stably sit at 200-500 µs
    # — the 100 µs default would always time out.  Each constant
    # below is overridable via the matching `METEOR_SCATTER_SETTLE_*` env var:
    #
    #   METEOR_SCATTER_SETTLE_MAX_OFFSET_US     ceiling on |Last offset| (µs).
    #                                Set to e.g. 1000 on a VM.
    #   METEOR_SCATTER_SETTLE_REQUIRED_CYCLES   consecutive settled polls before
    #                                we consider chrony stable.
    #   METEOR_SCATTER_SETTLE_POLL_SEC          poll interval (s).
    #   METEOR_SCATTER_SETTLE_TIMEOUT_SEC       overall wait cap (s) before
    #                                proceeding with degraded anchors.
    #
    # All env reads happen at class-load time (process start), so a
    # restart picks up the new value.  Invalid values fall back to
    # the conservative default and log a warning at gate time.
    # Resolved at module-load time; env overrides apply per process.
    SETTLE_MAX_OFFSET_S = _env_float(
        "METEOR_SCATTER_SETTLE_MAX_OFFSET_US", 100.0, scale=1e-6,
    )
    SETTLE_REQUIRED_CYCLES = _env_int(
        "METEOR_SCATTER_SETTLE_REQUIRED_CYCLES", 3,
    )
    SETTLE_POLL_SEC = _env_float(
        "METEOR_SCATTER_SETTLE_POLL_SEC", 5.0,
    )
    SETTLE_TIMEOUT_SEC = _env_float(
        "METEOR_SCATTER_SETTLE_TIMEOUT_SEC", 60.0,
    )

    def run(self) -> None:
        """Main entry: provision channels, start streams, block until signal."""
        self._running = True
        signal.signal(signal.SIGTERM, self._on_signal)
        signal.signal(signal.SIGINT, self._on_signal)
        self._ring_fs = self._start_ring_fs()

        try:
            # V1 fix layer 1: gate ensure_channel() on chrony being
            # settled.  See docs/TIMING-PIPELINE-WIRING.md §6.6.
            # One gate, not per-source — when chrony is settled it's
            # settled for all radiods this process talks to.
            self._wait_for_chrony_settled()
            self._provision_all_receivers()
            self._start_all_streams()
            self._start_uploaders()
            self._start_all_ch_tailers()
            self._start_stats_thread()
            self._start_lifetime_keepalive()
            self._notify_ready()
            self._main_loop()
        except _StopRequested:
            logger.info("Stopped while waiting for radiod")
        except Exception:
            logger.exception("Fatal error in recorder")
        finally:
            self._shutdown()
            if self._ring_fs is not None:
                self._ring_fs.stop()

    def _start_ring_fs(self):
        """METEOR_SCATTER_RING_FS=1: serve slot WAVs from the rings (core/ring_fs.py).

        From the main thread, before any channel starts.  None when off or when it cannot
        mount; the workers then write spool WAVs as before.
        """
        if os.environ.get("METEOR_SCATTER_RING_FS", "") != "1":
            return None
        from meteor_scatter.core.ring_fs import RingFS, inherited_fuse_fd
        # Default outside the spool, which cleanup and status tools walk
        # (B3-dev review): systemd's RuntimeDirectory= when the unit sets one.
        root = Path(self._paths.get("spool_dir", "/var/lib/meteor-scatter"))
        rt = (os.environ.get("RUNTIME_DIRECTORY") or "").split(":")[0]
        default = Path(rt) / "ringfs" if rt else root / ".ringfs"
        # An fd from the unit (ring_fs_mount, as root) is served as is: the daemon then
        # needs no privilege to mount.
        fs = RingFS(Path(os.environ.get("METEOR_SCATTER_RING_FS_DIR") or default),
                    fuse_fd=inherited_fuse_fd())
        return fs if fs.start() else None

    # --- Per-source orchestration -------------------------------------

    def _provision_all_receivers(self) -> None:
        """Drive each ReceiverManager's provision_channels.

        Decoder / spool config is process-global (one ka9q-radio binary,
        one decoder binary, one spool root), so resolve it once here and
        hand it to every manager.  Lifetime entries are gathered across
        managers for the single process-global keepalive thread.
        """
        decoder_kind = str(
            self._paths.get("decoder_kind", "jt9"),
        ).lower()
        # MSK144 decodes with WSJT-X's jt9 (`jt9 --msk144`).  An empty
        # decoder path means "resolve the bundled arch-specific binary at
        # runtime" (core.decoder._resolve_decoder_binary); an explicit
        # paths.decoder_jt9 / paths.decoder overrides that resolution.
        decoder = self._paths.get(
            "decoder_jt9", self._paths.get("decoder", ""),
        )
        # Tee per-slot decoder output into <wav>.spots.txt files only
        # when there is no SQLite sink for the uploader's shim to read
        # — that's the file-fallback mode FileTreeSource picks up.
        spool_spots = not _sqlite_sink_available()
        logger.info(
            "decoder_kind=%s path=%s spool_spots=%s sources=%d",
            decoder_kind, decoder, spool_spots,
            len(self._receivers),
        )

        self._build_msqp_runtimes()
        self._provision_kwargs = dict(
            decoder=decoder,
            decoder_kind=decoder_kind,
            spool_spots=spool_spots,
        )
        for rx in self._receivers:
            self._provision_with_backoff(rx)
            # Gather this manager's lifetime entries for the global
            # keepalive thread.  Each manager's list is stable after
            # provision_channels returns.
            self._lifetime_entries.extend(rx.lifetime_entries)

    def _build_msqp_runtimes(self) -> None:
        """One MSQP runtime per source: its own front-end log, listener and
        archive root (<archive_dir>/<instance>).  A bad [msqp] block costs
        the archive, never the decodes."""
        try:
            from meteor_scatter.core.msqp import MsqpRuntime
            cfg = get_msqp(self._config)
            version = _software_version()
            for rx in self._receivers:
                if rx not in self._msqp_runtimes:
                    self._msqp_runtimes[rx] = MsqpRuntime(cfg, version, rx.msqp_instance_id,
                                                          spool_root=rx.spool_dir)
        except Exception as exc:  # noqa: BLE001
            logger.error("MSQP archive disabled: %s", exc)
            self._msqp_runtimes = {}

    def _msqp_housekeeping(self, now_mono: float) -> None:
        """Stats-thread hook: leave ``<spool>/<radiod_id>/msqp-state.json``
        every call; prune the archive once an hour.  Best-effort, like
        _write_applied_state: neither may take the stats thread down."""
        spool_root = Path(self._paths.get("spool_dir", "/var/lib/meteor-scatter"))
        prune_due = (self._msqp_last_prune is None
                     or now_mono - self._msqp_last_prune >= MSQP_PRUNE_INTERVAL_SEC)
        if prune_due:
            self._msqp_last_prune = now_mono
        pruned_roots: set = set()
        for rx, runtime in list(self._msqp_runtimes.items()):
            if prune_due and runtime.archive.root not in pruned_roots:
                # Sources sharing an instance id share a root; prune it once.
                pruned_roots.add(runtime.archive.root)
                try:
                    from datetime import datetime, timezone
                    runtime.prune(datetime.now(timezone.utc).date())
                except Exception as exc:  # noqa: BLE001
                    logger.warning("MSQP archive prune failed: %s", exc)
            try:
                runtime.write_state(spool_root / rx.radiod_id / "msqp-state.json")
            except Exception as exc:  # noqa: BLE001
                logger.debug("msqp-state write for %s failed: %s", rx.radiod_id, exc)

    def _start_all_streams(self) -> None:
        for rx in self._receivers:
            rx.start_streams()

    def _start_all_ch_tailers(self) -> None:
        callsign = self._station.get("callsign", "")
        grid = self._station.get("grid_square", "")
        proc_version = _software_version()

        # forward_to_pskreporter rides each row into the wsprdaemon tar and
        # gates the SERVER-side PSKReporter forwarder (wd30's
        # pskreporter_forwarder only ships rows flagged 1).  Mirror
        # psk-recorder's delivery-mode semantics: in "deposit" mode the
        # server owns the PSKReporter hop (flag True, like ft8/ft4); in
        # "direct" mode the in-process uploader POSTs from this host, so
        # the flag stays False to keep the server from double-posting.
        # "off"/"none"/"disabled" start no sender here and flag False, so a
        # host's hs-uploader daemon (psk-pskreporter) posts the rows.
        forward_flag = self._effective_delivery_mode() == "deposit"

        # One shared cycle batcher per process; every ReceiverManager's
        # tailers receive the same batcher reference, so spots collapse
        # into one batch per (cycle, source) before the SQLite write.
        if self._cycle_batcher is None:
            # A variant's rows are local: kept for review, never uploaded.
            self._cycle_batcher = MeteorScatterCycleBatcher(
                writer_factory=(
                    functools.partial(_default_writer_factory, local=True)
                    if getattr(self, "_variant", None)
                    else _default_writer_factory),
            )
            self._cycle_batcher.start()

        for rx in self._receivers:
            rx.start_ch_tailers(
                callsign=callsign,
                host_grid=grid,
                proc_version=proc_version,
                forward_flag=forward_flag,
                cycle_batcher=self._cycle_batcher,
            )

    def _wait_for_chrony_settled(self) -> bool:
        """Block until chrony's Last offset has been below
        ``SETTLE_MAX_OFFSET_S`` for ``SETTLE_REQUIRED_CYCLES``
        consecutive readings.  Returns True if chrony settled within
        the timeout, False if we timed out (degraded mode, logged
        loudly).

        Capturing per-channel anchors when chrony is settled means
        the ChannelInfo's (gps_time, rtp_timesnap) pair inherits an
        ε_0 ≈ 0 system_time.  Sample-clock arithmetic in
        ka9q.rtp_to_utc then projects slot start times to
        true UTC ± ε_now (chrony's current discipline error), not
        ε_now − ε_0 with ε_0 frozen at the wrong value.

        Silent no-op when chronyc is unavailable.  See
        docs/TIMING-PIPELINE-WIRING.md §6.6 for the empirical
        evidence and §10.3 for the architectural pattern.
        """
        import subprocess as _sub
        try:
            _sub.run(['chronyc', '-h'], capture_output=True, timeout=2.0)
        except (FileNotFoundError, OSError, _sub.TimeoutExpired):
            logger.warning(
                "meteor-scatter settled-capture gate: chronyc unavailable — "
                "channel anchors will be captured without verification "
                "(ε_0 may be non-zero, V1 not prevented; "
                "slot timestamps may be silently wrong)"
            )
            return False

        consecutive = 0
        wait_start = time.monotonic()
        deadline = wait_start + self.SETTLE_TIMEOUT_SEC
        logger.info(
            "meteor-scatter settled-capture gate: waiting for chrony "
            "(threshold |Last offset| <= %.0f µs, need %d consecutive readings, "
            "timeout %.0fs)",
            self.SETTLE_MAX_OFFSET_S * 1e6,
            self.SETTLE_REQUIRED_CYCLES,
            self.SETTLE_TIMEOUT_SEC,
        )
        while time.monotonic() < deadline:
            try:
                proc = _sub.run(
                    ['chronyc', '-n', 'tracking'],
                    capture_output=True, text=True, timeout=5.0,
                )
            except (_sub.TimeoutExpired, OSError) as exc:
                logger.debug("meteor-scatter settled-capture: chronyc failed: %s", exc)
                time.sleep(self.SETTLE_POLL_SEC)
                consecutive = 0
                continue
            if proc.returncode != 0:
                time.sleep(self.SETTLE_POLL_SEC)
                consecutive = 0
                continue

            last_offset = self._parse_chronyc_last_offset(proc.stdout)
            if last_offset is None:
                logger.debug(
                    "meteor-scatter settled-capture: could not parse "
                    "Last offset from chronyc tracking output"
                )
                time.sleep(self.SETTLE_POLL_SEC)
                consecutive = 0
                continue

            if abs(last_offset) <= self.SETTLE_MAX_OFFSET_S:
                consecutive += 1
                logger.info(
                    "meteor-scatter settled-capture: chrony Last offset "
                    "%+.1f µs OK (%d/%d)",
                    last_offset * 1e6,
                    consecutive,
                    self.SETTLE_REQUIRED_CYCLES,
                )
                if consecutive >= self.SETTLE_REQUIRED_CYCLES:
                    elapsed = time.monotonic() - wait_start
                    logger.info(
                        "meteor-scatter settled-capture: chrony settled after "
                        "%.1fs — proceeding to provision channels", elapsed,
                    )
                    return True
            else:
                if consecutive > 0:
                    logger.info(
                        "meteor-scatter settled-capture: chrony Last offset "
                        "%+.1f µs > threshold; resetting counter",
                        last_offset * 1e6,
                    )
                consecutive = 0
            time.sleep(self.SETTLE_POLL_SEC)

        logger.warning(
            "meteor-scatter settled-capture: timeout after %.0fs — "
            "proceeding with degraded anchors (slot timestamps may "
            "be wrong on some channels; visible as future-dated "
            "WAV filenames per docs/TIMING-PIPELINE-WIRING.md §6.6)",
            self.SETTLE_TIMEOUT_SEC,
        )
        return False

    @staticmethod
    def _parse_chronyc_last_offset(text: str) -> Optional[float]:
        """Parse `chronyc tracking`'s ``Last offset`` line.

        Returns the offset in seconds (float), or None if unparseable.
        Matches the parser in hf-timestd's CoreRecorderV2.
        """
        for line in (text or '').splitlines():
            s = line.strip()
            if s.startswith('Last offset'):
                _, _, val = s.partition(':')
                val = val.strip()
                if not val:
                    return None
                token = val.split()[0]
                try:
                    return float(token)
                except ValueError:
                    return None
        return None

    @staticmethod
    def _delivery_mode() -> str:
        """Resolved METEOR_SCATTER_DELIVERY_MODE (default "deposit").

        "direct"  — only by explicit config.  In-process HsPskReporterUploader POSTs to PSKReporter
                    from this host; rows carry forward_to_pskreporter=False
                    so the wsprdaemon server does not double-post.
        "deposit" — sink-only here; rows carry forward_to_pskreporter=True
                    and the wsprdaemon server's pskreporter_forwarder owns
                    the PSKReporter hop (same server-merge path as ft8/ft4).
        "off"/"none"/"disabled" — no in-process sender; rows carry
                    forward_to_pskreporter=False, so a host's hs-uploader
                    daemon (psk-pskreporter) posts them.  Without the daemon
                    nothing publishes; rows still ride the tar.
        """
        return (
            os.environ.get("METEOR_SCATTER_DELIVERY_MODE") or "deposit"
        ).strip().lower()

    def _effective_delivery_mode(self) -> str:
        """_delivery_mode, except that a variant instance never delivers: it records the
        control's radiod under the control's reporter id (config.VARIANTS), so its spots would
        arrive twice.  "off" here, with its sink rows written local."""
        if getattr(self, "_variant", None):
            return "off"
        return self._delivery_mode()

    def _start_uploaders(self) -> None:
        # MSK144 spots are attempted QSOs → published to PSKReporter the
        # same way FT4/FT8 are.  A single HsPskReporterUploader thread
        # pumps the ``psk.spots`` SQLite queue (filled by the ChTailer
        # → MeteorScatterCycleBatcher path) to pskreporter.info via the
        # hs-uploader PskReporterTcp transport (mode "msk144" → "MSK144").
        # The SqliteSource is selected when sigmond's sink is present;
        # else it falls back to the per-slot spool FileTreeSource.
        #
        # METEOR_SCATTER_DELIVERY_MODE controls this: "direct" (explicit
        # config only) runs the uploader; "deposit" (default)/"off"/"none" leaves spots in the
        # sink only (deposit → the server forwards; see _delivery_mode).
        mode = self._effective_delivery_mode()
        if mode in ("deposit", "off", "none", "disabled"):
            logger.info(
                "METEOR_SCATTER_DELIVERY_MODE=%s — PSKReporter uploader "
                "disabled; MSK144 spots deposit to the psk.spots sink only%s",
                mode,
                (" (server-side pskreporter_forwarder owns delivery)"
                 if mode == "deposit" else ""),
            )
            return

        callsign = self._station.get("callsign", "")
        grid = self._station.get("grid_square", "")
        if not callsign or not grid:
            logger.warning(
                "callsign/grid not configured — PSKReporter uploader "
                "will not start",
            )
            return
        antenna = self._station.get("antenna", "")
        # Default to TCP (delivery-confirmed, no silent drops under load).
        use_tcp = bool(self._paths.get("pskreporter_tcp", True))
        spool_dir = Path(self._paths.get(
            "spool_dir", "/var/lib/meteor-scatter",
        )) / self._radiod_id

        uploader = HsPskReporterUploader(
            callsign=callsign,
            grid_square=grid,
            antenna=antenna,
            radiod_id=self._radiod_id,
            use_tcp=use_tcp,
            spool_dir=spool_dir,
        )
        logger.info(
            "uploader: %s (MSK144 → PSKReporter)", type(uploader).__name__,
        )
        uploader.start()
        self._uploaders.append(uploader)

    # Delays between connect attempts while a radiod does not answer; the
    # last value repeats without end.  AC0G-B2, 2026-10-15 and 2026-11-04:
    # one failed mDNS lookup ended a client's run with exit 0, and systemd's start
    # limit (10 in 300 s) locked the unit out until a person noticed.
    CONNECT_RETRY_DELAYS = (5, 10, 20, 40, 60)

    def _wait(self, seconds: float) -> bool:
        """Sleep up to ``seconds``; True if a stop signal arrived.

        The episode's _EpisodeGuard thread pets the watchdog meanwhile.
        """
        return self._stop_event.wait(seconds)

    def _provision_with_backoff(self, rx) -> None:
        """provision_channels(), retrying while radiod is unreachable.

        Retries ConnectionError (name will not resolve) and
        RadiodUnavailable (resolved, but no channel verified).  Sends
        READY=1 and a waiting STATUS before the first wait, so Type=notify's
        start timeout never fires, and WATCHDOG=1 during it.  Logs one
        WARNING when the episode starts and one INFO when it ends; ka9q's
        per-try ERROR records are filtered for the episode.  A stop signal
        raises _StopRequested.  Retries one receiver at a time, so a later
        source waits behind an absent earlier one.
        """
        from ka9q import ConnectionError as RadiodConnectionError
        waiting_since = None
        attempt = 0
        guard = None
        try:
            while True:
                try:
                    rx.provision_channels(
                        **self._provision_kwargs,
                        msqp_runtime=self._msqp_runtimes.get(rx),
                    )
                except (RadiodConnectionError, RadiodUnavailable) as exc:
                    try:
                        rx.stop()   # drop the half-built control/listener
                    except Exception:
                        logger.debug("teardown after failed try", exc_info=True)
                    if waiting_since is None:
                        waiting_since = time.monotonic()
                        guard = _EpisodeGuard(
                            lambda m: self._sd_notify(m),
                            ("ka9q.control", "ka9q.utils",
                             "ka9q.status_listener",
                             ReceiverManager.__module__),
                        )
                        guard.start()
                        logger.warning(
                            "radiod %s unreachable (%s); staying up and "
                            "retrying (5 s, doubling to 60 s, without end)",
                            getattr(rx, "_radiod_id", "?"), exc,
                        )
                        self._sd_notify(
                            b"READY=1\nSTATUS=waiting for radiod "
                            + str(getattr(rx, "_radiod_id", "?")).encode()
                        )
                    delay = self.CONNECT_RETRY_DELAYS[
                        min(attempt, len(self.CONNECT_RETRY_DELAYS) - 1)
                    ]
                    attempt += 1
                    if self._wait(delay):
                        raise _StopRequested() from exc
                    continue
                if waiting_since is not None:
                    logger.info(
                        "radiod reachable after %.0f s; resuming startup",
                        time.monotonic() - waiting_since,
                    )
                    self._sd_notify(b"STATUS=running")
                return
        finally:
            if guard is not None:
                guard.stop()

    @staticmethod
    def _sd_notify(message: bytes) -> None:
        """Send one datagram to systemd's notify socket, if any."""
        try:
            addr = os.environ.get("NOTIFY_SOCKET")
            if addr:
                import socket
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
                try:
                    if addr.startswith("@"):
                        addr = "\0" + addr[1:]
                    sock.connect(addr)
                    sock.sendall(message)
                finally:
                    sock.close()
        except Exception:
            logger.debug("sd_notify failed (not running under systemd?)")

    def _notify_ready(self) -> None:
        """Send sd_notify READY=1 if running under systemd."""
        self._sd_notify(b"READY=1")
        logger.info("sd_notify READY=1 sent")

    def _start_stats_thread(self) -> None:
        self._stats_thread = threading.Thread(
            target=lambda: _supervise(
                "stats", lambda: self._running, self._stats_loop,
            ),
            daemon=True, name="stats",
        )
        self._stats_thread.start()

    def _start_lifetime_keepalive(self) -> None:
        """Refresh radiod's LIFETIME on every active SSRC at frames/4 cadence.

        No-op when radiod_lifetime_frames is 0 or no channels opted in.
        Failure to refresh (network blip, radiod restart) must not crash
        the recorder — log and continue; MultiStream's drop/restore path
        will re-apply the slot's lifetime when reception resumes.
        """
        if not self._lifetime_entries:
            return
        # Refresh every quarter of the lifetime — gives 4× safety margin
        # against radiod self-destruct if a single refresh is missed.
        # Floor at 1 s so absurd configs don't busy-loop.
        interval = max(self._radiod_lifetime_frames / 50.0 / 4.0, 1.0)
        logger.info(
            "lifetime keepalive: %d channels, %d frames, refresh every %.1fs",
            len(self._lifetime_entries),
            self._radiod_lifetime_frames,
            interval,
        )
        self._lifetime_thread = threading.Thread(
            target=lambda: _supervise(
                "lifetime", lambda: self._running,
                self._lifetime_loop, interval,
            ),
            daemon=True,
            name="lifetime",
        )
        self._lifetime_thread.start()

    def _lifetime_loop(self, interval_sec: float) -> None:
        while self._running:
            time.sleep(interval_sec)
            if not self._running:
                break
            for multi, ssrc in self._lifetime_entries:
                try:
                    multi.set_channel_lifetime(
                        ssrc, self._radiod_lifetime_frames
                    )
                except Exception as exc:
                    logger.warning(
                        "lifetime keepalive failed (ssrc=%s): %s", ssrc, exc,
                    )
            self._check_source_health()

    def _check_source_health(self) -> None:
        """Rebuild a source that has stopped delivering.

        _ProgressGate already catches a wholly stalled pipeline by
        withholding the systemd watchdog ping, which restarts the entire
        process.  That is right as a backstop and expensive as a first
        resort: it discards every sink and decoder, including peers on a
        radiod that was fine.  This notices one source going quiet and
        rebuilds just that one.

        Delivery progress is the signal.  A sink whose delivered count
        stops advancing is not receiving, whatever its thread is doing --
        the state a radiod restart leaves behind, since the SSRC it was
        reading no longer exists.  Failures are logged, never raised: a
        recovery attempt that kills the recorder is worse than the fault.
        """
        try:
            from ka9q import RecoveryAction, RecoveryLadder
        except Exception:  # noqa: BLE001 — older ka9q-python: backstop still works
            return
        for rx in self._receivers:
            key = rx.radiod_id
            try:
                delivered = sum(
                    int(sink.stats_snapshot().get("delivered", 0))
                    for sink in rx.sinks
                )
            except Exception:  # noqa: BLE001
                continue
            prev = self._delivered_prev.get(key)
            self._delivered_prev[key] = delivered
            if prev is None:
                continue                      # first observation: no verdict
            ladder = self._ladders.setdefault(key, RecoveryLadder())
            action = ladder.observe(healthy=delivered > prev)
            if action is RecoveryAction.NONE:
                continue
            logger.warning(
                "source %s: no delivery progress for %d check(s) — %s",
                key, ladder.consecutive_degraded, action.value,
            )
            if rx.reset_source(**self._provision_kwargs,
                               msqp_runtime=self._msqp_runtimes.get(rx)):
                # A rebuild replaces the MultiStreams the keepalive
                # thread was holding, so refresh its entry list.
                self._lifetime_entries = [
                    e for r in self._receivers for e in r.lifetime_entries
                ]
                self._delivered_prev[key] = sum(
                    int(sink.stats_snapshot().get("delivered", 0))
                    for sink in rx.sinks
                )

    def _stats_loop(self) -> None:
        """Every 60 s, log a summary of decode + spot activity per mode.

        Spot count comes from counting lines added to each mode-log file
        (the normalized jt9 lines slot.py writes and the ChTailer reads).
        Decode count comes from each SlotWorker's own counters.
        """
        log_dir = Path(self._paths.get("log_dir", "/var/log/meteor-scatter"))
        prev_ok: dict[str, int] = {}
        prev_fail: dict[str, int] = {}
        prev_empty: dict[str, int] = {}
        prev_spot_lines: dict[str, int] = {}
        backlog_monitors = BacklogMonitors()

        def count_lines(p: Path) -> int:
            try:
                with open(p, "rb") as f:
                    return sum(1 for _ in f)
            except OSError:
                return 0

        # Align first report to the minute boundary + 60 s so the first
        # window isn't a partial-minute artifact.
        time.sleep(60.0)

        # Per-(radiod, mode) line-count tracking — keys "<rid>:<mode>".
        # Spot-log file is per-radiod so multi-source aggregation must
        # sum the deltas, not point at one file.

        while self._running:
            self._write_applied_state()
            self._msqp_housekeeping(time.monotonic())
            if getattr(self, "_ring_fs", None) is not None:
                logger.info("ring_fs: %s", self._ring_fs.to_dict())
            # Aggregate per (radiod, mode) so the multi-source case
            # surfaces each source's contribution.  Single-source
            # deployments emit one line per mode exactly like before.
            by_key: dict[tuple[str, str], dict] = {}
            for sink in self._iter_sinks():
                snap = sink.stats_snapshot()
                m = snap["mode"]
                rid = getattr(sink, "radiod_id", "") or ""
                # Some sinks predate the radiod_id attribute; fall
                # back to the rx that owns them.
                if not rid:
                    for rx in self._receivers:
                        if sink in rx.sinks:
                            rid = rx.radiod_id
                            break
                key = (rid, m)
                agg = by_key.setdefault(key, {
                    "freqs": 0, "decodes_ok": 0, "decodes_fail": 0,
                    "slots_empty": 0,
                })
                agg["freqs"] += 1
                agg["decodes_ok"] += snap["decodes_ok"]
                agg["decodes_fail"] += snap["decodes_fail"]
                agg["slots_empty"] += snap["slots_empty"]
                agg["inflight"] = agg.get("inflight", 0) + snap.get("inflight", 0)
                agg["oldest_inflight_s"] = max(agg.get("oldest_inflight_s", 0.0),
                                               snap.get("oldest_inflight_s", 0.0))

            for (rid, mode), agg in by_key.items():
                spot_log = log_dir / f"{rid}-{mode}.log"
                spot_lines_total = count_lines(spot_log)
                prev_key = f"{rid}:{mode}"
                spots_delta = spot_lines_total - prev_spot_lines.get(
                    prev_key, spot_lines_total,
                )
                ok_delta = agg["decodes_ok"] - prev_ok.get(prev_key, 0)
                fail_delta = agg["decodes_fail"] - prev_fail.get(prev_key, 0)
                empty_delta = agg["slots_empty"] - prev_empty.get(prev_key, 0)

                # Include the radiod_id tag so multi-source operators
                # can tell which source is producing what; single-
                # source readers can still grep ``stats FT8`` etc.
                inflight = agg.get("inflight", 0)
                oldest_s = agg.get("oldest_inflight_s", 0.0)
                logger.info(
                    "stats %s rx=%s: spots=%d decodes=%d/%d "
                    "slots_empty=%d freqs=%d inflight=%d oldest=%.0fs (60s window)",
                    mode.upper(), rid, spots_delta,
                    ok_delta, ok_delta + fail_delta,
                    empty_delta, agg["freqs"], inflight, oldest_s,
                )
                # Decode-backlog monitor (core/backlog.py): warn when decodes
                # pile up behind the slot cadence, before the 60 s kill
                # deadline is the only thing that notices.
                backlog_monitors.observe(f"{rid}:{mode.upper()}", inflight, oldest_s,
                                         agg["freqs"], time.monotonic())

                prev_ok[prev_key] = agg["decodes_ok"]
                prev_fail[prev_key] = agg["decodes_fail"]
                prev_empty[prev_key] = agg["slots_empty"]
                prev_spot_lines[prev_key] = spot_lines_total

            time.sleep(60.0)

    def _write_applied_state(self) -> None:
        """Leave each instance's §3 ``timing_authority_applied`` block at
        ``<spool>/<radiod_id>/timing-authority.json`` for ``inventory
        --json`` (another process) to report.  See core/applied_state.py.
        Best-effort: the report must never take the recorder down."""
        from hamsci_dsp.timing import write_applied_state
        from meteor_scatter.core.applied_state import applied_state_for
        spool_root = Path(self._paths.get("spool_dir", "/var/lib/meteor-scatter"))
        for rx in self._receivers:
            try:
                write_applied_state(
                    spool_root / rx.radiod_id / "timing-authority.json",
                    applied_state_for(rx.sinks, client_radiod=rx.radiod_id),
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug("applied-state write for %s failed: %s",
                             rx.radiod_id, exc)

    def _pipeline_progress(self):
        """Monotonic count of decode slots processed across all channels:
        sum of each SlotWorker's (decodes_ok + decodes_fail + slots_empty).

        Advances every decode cadence (the T/R period, default 15 s) whenever
        RTP is flowing --
        and, even if every decode hangs, at least every ~60 s via the
        kill-deadline reap (see slot.DECODE_TIMEOUT_SEC) -- regardless of
        whether anything actually decodes.  Freezes only when the
        record->decode pipeline has wedged.  Returns None on any error so the
        watchdog fails safe (keeps pinging).
        """
        try:
            total = 0
            for sink in self._iter_sinks():
                snap = sink.stats_snapshot()
                total += (snap.get("decodes_ok", 0)
                          + snap.get("decodes_fail", 0)
                          + snap.get("slots_empty", 0))
            return total
        except Exception:
            return None

    def _main_loop(self) -> None:
        """Block until signalled, petting the systemd watchdog only while the
        record->decode pipeline is making progress.

        Pinging unconditionally would keep a wedged (not crashed) daemon alive
        forever.  _ProgressGate withholds WATCHDOG=1 once the pipeline has
        stalled past the threshold, so systemd's WatchdogSec restarts it;
        a healthy-but-quiet recorder (no signal to decode) still advances the
        slot counters and keeps pinging.
        """
        watchdog_usec = os.environ.get("WATCHDOG_USEC")
        pet_interval = (
            int(watchdog_usec) / 1_000_000 / 2
            if watchdog_usec else 30.0
        )
        # stall_sec < WatchdogSec(120) and comfortably > the worst-case
        # ~60 s slot-progress interval and any radiod re-provision window.
        gate = _ProgressGate(stall_sec=90.0)

        while self._running:
            time.sleep(min(pet_interval, 5.0))
            if gate.update(self._pipeline_progress(), time.monotonic()):
                self._pet_watchdog()
            else:
                logger.error(
                    "record->decode pipeline stalled; withholding systemd "
                    "watchdog ping so the unit is restarted",
                )

    def _pet_watchdog(self) -> None:
        try:
            addr = os.environ.get("NOTIFY_SOCKET")
            if addr:
                import socket
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
                try:
                    if addr.startswith("@"):
                        addr = "\0" + addr[1:]
                    sock.connect(addr)
                    sock.sendall(b"WATCHDOG=1")
                finally:
                    sock.close()
        except Exception:
            pass

    def _on_signal(self, signum, frame) -> None:
        logger.info("Received signal %d, shutting down", signum)
        self._running = False
        self._stop_event.set()

    def _shutdown(self) -> None:
        logger.info("Shutting down...")
        for uploader in self._uploaders:
            try:
                uploader.stop()
            except Exception:
                logger.exception("Error stopping uploader")
        # Stop each ReceiverManager — handles its own ChTailers,
        # MultiStreams, sinks, log fds, and RadiodControl close.
        # Stopping tailers first ensures no new rows hit the batcher
        # while it's draining.
        for rx in self._receivers:
            try:
                rx.stop()
            except Exception:
                logger.exception(
                    "Error stopping ReceiverManager %s", rx.radiod_id,
                )
        # Drain + stop the cycle batcher last so any spots already
        # queued in its pending batches make it to psk.spots before
        # the process exits.
        if self._cycle_batcher is not None:
            try:
                self._cycle_batcher.stop()
            except Exception:
                logger.exception("Error stopping cycle batcher")
        logger.info("Shutdown complete")
