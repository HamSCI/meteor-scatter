"""ReceiverManager: per-radiod channels, streams, and tailers.

One ReceiverManager per source (= one radiod control plane).  A
MeteorScatterRecorder process holds N of these — one for single-radiod
deployments (legacy ``--radiod-id`` mode) or several for multi-source
deployments where the same process drives a local radiod plus remote
radiods over the LAN (mirrors wspr-recorder's multi-source pattern).

The class owns everything radiod-specific:

  * ``RadiodControl`` connection
  * ``ChannelSink`` instances (one per (mode, freq))
  * ``MultiStream`` instances (grouped by multicast destination)
  * Lifetime-keepalive entries (handed to the process-global keep-alive
    thread in :mod:`recorder` so we don't spawn one thread per source)
  * Per-mode log file descriptors and ``ChTailer`` instances
  * Spool dir under ``<spool_root>/<radiod_id>``

MeteorScatterRecorder remains the process-global orchestrator: chrony settle gate,
uploader fanout, stats aggregation, main loop, and watchdog.
"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from meteor_scatter.config import (
    IQ_HIGH_EDGE_HZ,
    IQ_LOW_EDGE_HZ,
    derive_source_key,
    resolve_msqp_instance_id,
    get_freqs,
    get_mode_params,
    get_noise_cal_dbfs,
    get_scale_db,
    resolve_radiod_status,
)
from meteor_scatter.core.ch_tailer import ChTailer

# ChannelSink imports numpy via meteor_scatter.core.stream; defer the
# import so this module stays importable in lightweight test
# environments that don't carry numpy.  All annotation references go
# through the TYPE_CHECKING block (``from __future__ import
# annotations`` at the top of the file makes them lazy at runtime),
# and provision_channels does its own local import before
# instantiating sinks.
if TYPE_CHECKING:  # pragma: no cover
    from meteor_scatter.core.stream import ChannelSink

logger = logging.getLogger(__name__)

# Channel-verify softening.  radiod's control plane is slow to confirm a
# freshly-created channel while it is busy — a just-started (cold) RX888, or
# one already serving many peer-client channels (wspr-recorder's 17 bands +
# our 19).  The old behaviour used ka9q's 5 s hard verify and let the first
# slow channel's TimeoutError abort the whole daemon, which systemd then
# restart-looped — so a momentarily-busy radiod meant psk never came up at
# all.  Give each channel a generous verify budget, retry a few times, and
# treat a still-unverifiable channel as a skip (warn + continue) rather than
# a fatal error.  Both knobs are env-overridable for tuning without a
# redeploy.
_VERIFY_TIMEOUT_S = float(os.environ.get("METEOR_SCATTER_CHANNEL_VERIFY_TIMEOUT_S", "10"))
_VERIFY_RETRIES = int(os.environ.get("METEOR_SCATTER_CHANNEL_VERIFY_RETRIES", "1"))
_VERIFY_RETRY_BACKOFF_S = 1.5
# Total wall-clock budget for the whole provisioning sweep.  psk notifies
# systemd READY only AFTER provisioning every channel (recorder.py:_run),
# so the sweep must finish well inside the unit's TimeoutStartSec (3 min)
# or systemd SIGKILLs the daemon mid-provision.  Once the budget is spent
# we stop verifying and skip the remaining channels so the daemon still
# comes up (degraded) with whatever verified — the keepalive/refresh path
# can pick up stragglers later.
_VERIFY_BUDGET_S = float(os.environ.get("METEOR_SCATTER_CHANNEL_VERIFY_BUDGET_S", "120"))


def _resolve_encoding(enc_str: str) -> int:
    """Map config encoding string to ka9q.Encoding integer.

    Kept here (and re-exported from :mod:`recorder` for backwards
    compatibility) so ReceiverManager has no upward dependency on
    its caller.
    """
    mapping = {
        "s16be": 2,
        "s16le": 1,
        "f32": 4,
        "f32le": 4,
        "f32be": 8,
    }
    return mapping.get(enc_str.lower(), 2)


class RadiodUnavailable(RuntimeError):
    """radiod's name resolved but no channel could be provisioned.

    A radiod that is restarting, or a router that is rebooting, lands here:
    the multicast join succeeds without radiod answering, then every verify
    times out.  The recorder treats it like a failed connect and waits.
    """


class ReceiverManager:
    """All radiod-specific state and lifecycle for one source.

    Construction is cheap (no I/O); ``provision_channels`` opens the
    control connection and creates channels.  Call ``start_streams`` +
    ``start_ch_tailers`` after provisioning.  ``stop`` is idempotent
    and safe to call from a signal handler.
    """

    def __init__(
        self,
        *,
        config: dict,
        radiod_block: dict,
        spool_root: Path,
        log_dir: Path,
        radiod_lifetime_frames: int,
        reporter_id: Optional[str] = None,
    ) -> None:
        self._config = config
        self._radiod = radiod_block
        # RADIOD-IDENTIFICATION.md §3.1: the mDNS multicast status name
        # IS the identifier.  No fallback — provision_channels would
        # fail without it anyway.
        self._radiod_id = resolve_radiod_status(radiod_block)
        self._reporter_id = reporter_id
        self._rx_source = f"radiod:{self._radiod_id}"
        self._spool_root = Path(spool_root) / self._radiod_id
        self._log_dir = Path(log_dir)
        self._radiod_lifetime_frames = int(radiod_lifetime_frames)

        self._control = None
        self._status_listener = None
        # MsqpRuntime (core/msqp.py) handed in by provision_channels; owns the
        # front-end listener this manager starts and stops.
        self._msqp_runtime = None
        self._sinks: list[ChannelSink] = []
        self._multi_streams: list = []
        # (MultiStream, ssrc) pairs the process-global keepalive
        # thread refreshes.  MeteorScatterRecorder.start_lifetime_keepalive
        # gathers these across all ReceiverManagers.
        self._lifetime_entries: list[tuple[object, int]] = []
        self._ch_tailers: list[ChTailer] = []
        self._log_fds: dict[str, object] = {}

    # --- accessors used by MeteorScatterRecorder ---------------------------------

    @property
    def radiod_id(self) -> str:
        return self._radiod_id

    @property
    def rx_source(self) -> str:
        return self._rx_source

    @property
    def sinks(self) -> list[ChannelSink]:
        return self._sinks

    @property
    def lifetime_entries(self) -> list[tuple[object, int]]:
        return self._lifetime_entries

    @property
    def spool_dir(self) -> Path:
        """This radiod's spool directory, <paths.spool_dir>/<radiod_id>."""
        return self._spool_root

    @property
    def log_dir(self) -> Path:
        return self._log_dir

    @property
    def msqp_instance_id(self) -> str:
        """Who this source's MSQP recordings belong to: the reporter id, else
        the radiod id.  Names the sidecar's reporter_id and the archive root."""
        return resolve_msqp_instance_id(self._config, self._reporter_id, self._radiod_id)

    # --- provisioning --------------------------------------------------

    def provision_channels(
        self,
        *,
        decoder: str,
        decoder_kind: str,
        spool_spots: bool,
        msqp_runtime=None,
    ) -> None:
        """Create ChannelSinks and register them with MultiStream(s).

        One MultiStream per unique multicast group, keyed on the
        (mcast_addr, port) returned by ensure_channel().  In the common
        case (FT8+FT4 share preset/sample_rate/encoding) all channels
        land on one group and we end up with a single MultiStream.

        ``msqp_runtime`` (core/msqp.MsqpRuntime) archives each decoded
        recording with its sidecar; None deletes every recording after decode.
        """
        from ka9q import MultiStream, RadiodControl
        # Lazy: stream.py imports numpy.  See module docstring.
        from meteor_scatter.core.stream import ChannelSink

        status = resolve_radiod_status(self._radiod)
        # Re-derive the source key now that status is guaranteed
        # resolvable — env override may have appeared after __init__.
        self._rx_source = f"radiod:{status}"
        logger.info(
            "ReceiverManager %s: connecting to radiod at %s",
            self._radiod_id, status,
        )
        # client_id makes ka9q-python derive a per-(client, radiod)
        # multicast destination so this recorder's channels never share
        # a multicast group with peer clients on the same radiod
        # (wspr-recorder, hfdl-recorder, hf-timestd, etc.).  CONTRACT
        # v0.3 §7 / ka9q-python ≥ 3.14.0.
        self._control = RadiodControl(status, client_id="meteor-scatter")

        # Keep each channel_info fresh from radiod's status broadcasts
        # (~2 Hz) so the slide-follow hook (ChannelSink._anchor_utc_now)
        # reads radiod's CURRENT GPS reference instead of the
        # provisioning-time snapshot.  Without this the slide-follow
        # mechanism is inert (audit finding F19).  psk-recorder pattern,
        # mirrored verbatim.  Best-effort: a listener failure must not
        # block provisioning.
        try:
            from ka9q.status_listener import StatusListener
            self._status_listener = StatusListener(status)
            self._status_listener.start()
            logger.info("ReceiverManager %s: status anchor listener started on %s",
                        self._radiod_id, status)
        except Exception as e:
            logger.warning("ReceiverManager %s: status anchor listener unavailable: %s",
                           self._radiod_id, e)
            self._status_listener = None

        # MSQP front-end listener: same status group, passive.  Best-effort
        # like the StatusListener above — without it the sidecars say the
        # front end is "missing", and decoding carries on regardless.
        self._msqp_runtime = msqp_runtime
        if msqp_runtime is not None:
            try:
                msqp_runtime.start_listener(status)
            except Exception as e:  # noqa: BLE001
                logger.warning("ReceiverManager %s: MSQP front-end listener unavailable: %s",
                               self._radiod_id, e)
        msqp_reporter = self.msqp_instance_id

        # Surface the Fusion governor identity at startup so the journal
        # record makes multi-radiod attribution clear.
        try:
            from hamsci_dsp.timing import AuthorityReader
            snap = AuthorityReader().read()
            governor = snap.governor_radiod if snap is not None else None
        except Exception as e:
            logger.debug("authority.json read at startup failed: %s", e)
            governor = None
        if governor and governor != status:
            logger.info(
                "Timing attribution: client_radiod=%s, "
                "fusion_governor_radiod=%s (differ — per-host clock-skew "
                "uncertainty applies to all spots)",
                status, governor,
            )
        elif governor:
            logger.info(
                "Timing attribution: client_radiod=fusion_governor_radiod=%s",
                status,
            )
        else:
            logger.info(
                "Timing attribution: client_radiod=%s, "
                "fusion_governor_radiod=<none> (hf-timestd authority not "
                "published — recorder will anchor via wall clock at "
                "stream start)",
                status,
            )

        multi_by_group: dict[tuple, object] = {}
        failed: list = []
        # Bound the whole sweep so READY is sent inside TimeoutStartSec.
        deadline = time.monotonic() + _VERIFY_BUDGET_S

        for mode in ("msk144",):
            freqs = get_freqs(self._radiod, mode)
            if not freqs:
                continue

            params = get_mode_params(self._radiod, mode)
            sample_rate = params["sample_rate"]
            capture = params["capture"]
            # capture = "iq": one F32 I/Q channel per frequency on radiod's `iq` preset, whatever
            # the config's `preset` says.  radiod derives a different SSRC for it than for the
            # usb channel at the same frequency (the preset is in ka9q-python's hash).
            preset = "iq" if capture == "iq" else params["preset"]
            tr_period_sec = params["tr_period_sec"]
            # The WAV writer (wav.py) peak-normalizes f32 -> s16be at
            # write time, so radiod MUST emit f32 on the wire: an s16
            # channel quantizes a low-level signal (e.g. a 25 dB-down FT8
            # channel) into the noise floor at the radiod before we ever
            # see it.  Force f32 regardless of the config `encoding` key.
            cfg_encoding = params.get("encoding", "f32")
            if cfg_encoding.lower() not in ("f32", "f32le"):
                logger.warning(
                    "ReceiverManager %s: %s config encoding=%s ignored; "
                    "forcing f32 (WAV writer requires float32 channel input)",
                    self._radiod_id, mode.upper(), cfg_encoding,
                )
            encoding_str = "f32"
            encoding_int = _resolve_encoding("f32")

            # Whatever a crash left in the spool is no slot's any more.
            from meteor_scatter.core.slot import sweep_spool
            swept = sweep_spool(self._spool_root / mode, 2 * tr_period_sec)
            logger.info("ReceiverManager %s: spool sweep removed %d stale file(s) from %s",
                        self._radiod_id, swept, self._spool_root / mode)

            log_path = self._log_dir / f"{self._radiod_id}-{mode}.log"
            if mode not in self._log_fds:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                # Text mode (not binary) — Python str flows through.
                self._log_fds[mode] = open(log_path, "a", encoding="utf-8")

            for freq_hz in freqs:
                logger.info(
                    "ReceiverManager %s: provisioning %s %d Hz "
                    "(sr=%d, preset=%s, enc=%s, capture=%s)",
                    self._radiod_id, mode.upper(), freq_hz,
                    sample_rate, preset, encoding_str, capture,
                )
                msqp = self._msqp_channel(msqp_runtime, freq_hz, msqp_reporter,
                                          tr_period_sec, preset, capture)
                sink = ChannelSink(
                    mode=mode,
                    frequency_hz=freq_hz,
                    sample_rate=sample_rate,
                    preset=preset,
                    encoding=encoding_int,
                    spool_dir=self._spool_root,
                    log_fd=self._log_fds[mode],
                    decoder_path=decoder,
                    decoder_kind=decoder_kind,
                    msqp=msqp,
                    spool_spots=spool_spots,
                    tr_period_sec=tr_period_sec,
                    capture=capture,
                    client_radiod=self._radiod_id,
                )
                if self._provision_one_with_retry(
                        sink, multi_by_group, deadline):
                    self._sinks.append(sink)
                else:
                    failed.append((mode, freq_hz))

        self._multi_streams = list(multi_by_group.values())
        logger.info(
            "ReceiverManager %s: provisioned %d channels across %d "
            "multicast group(s) on radiod %s",
            self._radiod_id, len(self._sinks),
            len(self._multi_streams), status,
        )
        if failed:
            logger.warning(
                "ReceiverManager %s: %d channel(s) could not be verified "
                "after %d attempt(s) and were skipped (radiod busy?): %s",
                self._radiod_id, len(failed), _VERIFY_RETRIES + 1,
                ", ".join(f"{m.upper()} {f} Hz" for m, f in failed),
            )
        if not self._sinks:
            raise RadiodUnavailable(
                f"ReceiverManager {self._radiod_id}: no channels could be "
                f"provisioned on {status} ({len(failed)} verify attempt(s) "
                f"timed out — is radiod streaming?)"
            )

    def _msqp_channel(self, msqp_runtime, freq_hz: int, reporter_id: str,
                      tr_period_sec: float, preset: str = "usb", capture: str = "usb"):
        """This band's MsqpChannel, or None.  A bad per-band calibration value
        costs the band its archive, never its decodes."""
        if msqp_runtime is None:
            return None
        try:
            return msqp_runtime.channel(
                freq_hz,
                reporter_id=reporter_id,
                scale_db=get_scale_db(self._radiod, freq_hz),
                noise_cal_dbfs=get_noise_cal_dbfs(self._radiod, freq_hz),
                cadence_sec=tr_period_sec,
                preset=preset,
                **({"capture": capture} if capture != "usb" else {}),
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("ReceiverManager %s: %d Hz not archived for MSQP: %s",
                           self._radiod_id, freq_hz, e)
            return None

    def _provision_one_with_retry(self, sink, multi_by_group, deadline) -> bool:
        """Provision one channel, retrying on verify timeout within budget.

        Each attempt's verify timeout is capped to the time left in the
        sweep-wide ``deadline`` (monotonic).  Returns True once verified, or
        False if it could not be verified (retries exhausted, or the budget
        ran out) — the caller logs a summary and skips it instead of
        aborting the whole daemon.  A momentarily-busy radiod must neither
        take meteor-scatter down nor make it miss systemd's start deadline.
        """
        attempts = _VERIFY_RETRIES + 1
        for attempt in range(1, attempts + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 1.0:
                logger.warning(
                    "ReceiverManager %s: provisioning budget exhausted — "
                    "skipping %s %d Hz (and any later channels) without "
                    "verify so the daemon still comes up",
                    self._radiod_id, sink.mode.upper(), sink.frequency_hz,
                )
                return False
            attempt_timeout = min(_VERIFY_TIMEOUT_S, remaining)
            try:
                self._add_sink_to_multi(
                    sink, multi_by_group, timeout=attempt_timeout)
                if attempt > 1:
                    logger.info(
                        "ReceiverManager %s: %s %d Hz verified on attempt "
                        "%d/%d", self._radiod_id, sink.mode.upper(),
                        sink.frequency_hz, attempt, attempts,
                    )
                return True
            except TimeoutError as exc:
                can_retry = (
                    attempt < attempts
                    and (deadline - time.monotonic()
                         > _VERIFY_RETRY_BACKOFF_S + 1.0)
                )
                if can_retry:
                    logger.warning(
                        "ReceiverManager %s: %s %d Hz verify timed out "
                        "(attempt %d/%d): %s — retrying in %.1fs",
                        self._radiod_id, sink.mode.upper(),
                        sink.frequency_hz, attempt, attempts, exc,
                        _VERIFY_RETRY_BACKOFF_S,
                    )
                    time.sleep(_VERIFY_RETRY_BACKOFF_S)
                else:
                    logger.error(
                        "ReceiverManager %s: %s %d Hz could not be verified "
                        "(attempt %d/%d): %s — skipping",
                        self._radiod_id, sink.mode.upper(),
                        sink.frequency_hz, attempt, attempts, exc,
                    )
                    return False
        return False

    def _follow_restore(self, restored):
        """Wrap a sink's on_stream_restored so the status listener moves too.

        After a radiod restart MultiStream hands the sink a NEW ChannelInfo.
        The listener refreshed only the one registered at provisioning, so
        the sink's copy froze at the restart and its slots stopped following
        radiod's mapping until this process restarted.
        """
        def on_restored(channel_info):
            listener = self._status_listener
            if listener is not None and channel_info is not None:
                try:
                    listener.register_channel(channel_info)
                except Exception as e:  # noqa: BLE001 -- never block recovery
                    logger.warning("status listener did not take the restored "
                                   "channel %s: %s",
                                   getattr(channel_info, "ssrc", "?"), e)
            restored(channel_info)
        return on_restored

    def _add_sink_to_multi(
        self, sink: ChannelSink, multi_by_group: dict,
        timeout: float = _VERIFY_TIMEOUT_S,
    ) -> None:
        """Attach sink to the MultiStream for its multicast group.

        Resolves the multicast group up-front via ensure_channel() so
        we can pick the right MultiStream (or create one) by
        (mcast_addr, port). MultiStream.add_channel() calls
        ensure_channel again internally — idempotent, one extra cheap
        status probe — but this keeps the grouping deterministic
        instead of relying on ValueError as control flow.
        """
        from ka9q import MultiStream

        # ``lifetime=None`` when configured to 0 — distinguishes "no
        # LIFETIME tag at all" (radiod template default applies) from
        # "finite N frames" (self-destruct timer enabled).  Phase A of
        # the WSPR fix proved the keepalive-vs-expiry race wedges
        # channels at Template defaults; same race exists here.
        lifetime_arg: Optional[int] = (
            self._radiod_lifetime_frames
            if self._radiod_lifetime_frames > 0 else None
        )

        # AGC off at 0 dB, stated rather than left to ka9q-python's defaults:
        # MSQP recordings and their scale_db rest on a fixed channel gain
        # (core/msqp.channel_requested records the same request).
        # An I/Q channel asks for the usb preset's passband (+50 to +3000 Hz re the dial
        # frequency) by ka9q-python's keyword names, as codar-sounder does; usb asks for none.
        edges = ({"low_edge": IQ_LOW_EDGE_HZ, "high_edge": IQ_HIGH_EDGE_HZ}
                 if sink.capture == "iq" else {})
        info = self._control.ensure_channel(
            frequency_hz=float(sink.frequency_hz),
            preset=sink.preset,
            sample_rate=sink.sample_rate,
            encoding=sink.encoding,
            agc_enable=0,
            gain=0.0,
            lifetime=lifetime_arg,
            timeout=timeout,
            **edges,
        )
        key = (info.multicast_address, info.port)
        multi = multi_by_group.get(key)
        if multi is None:
            multi = MultiStream(control=self._control)
            multi_by_group[key] = multi

        ch_info = multi.add_channel(
            frequency_hz=float(sink.frequency_hz),
            preset=sink.preset,
            sample_rate=sink.sample_rate,
            encoding=sink.encoding,
            agc_enable=0,
            gain=0.0,
            on_samples=sink.on_samples,
            on_stream_dropped=sink.on_stream_dropped,
            on_stream_restored=self._follow_restore(sink.on_stream_restored),
            lifetime=lifetime_arg,
            timeout=timeout,
            **edges,
        )
        # Hand the freshly-discovered ChannelInfo (with GPS_TIME /
        # RTP_TIMESNAP / chain_delay_correction populated) to the sink
        # so on_samples can use rtp_to_utc as the UTC anchor source.
        sink.set_channel_info(ch_info)
        # Register this same ChannelInfo so the listener refreshes its
        # anchor in place — keeping the object the sink holds current (F19).
        if self._status_listener is not None:
            try:
                self._status_listener.register_channel(ch_info)
            except Exception as e:
                logger.debug("register_channel failed for ssrc %s: %s",
                             getattr(ch_info, "ssrc", "?"), e)
        if lifetime_arg is not None:
            self._lifetime_entries.append((multi, ch_info.ssrc))

    def start_streams(self) -> None:
        for sink in self._sinks:
            try:
                sink.start()
            except Exception:
                logger.exception(
                    "ReceiverManager %s: failed to start sink %s %d Hz",
                    self._radiod_id, sink.mode, sink.frequency_hz,
                )
        for multi in self._multi_streams:
            try:
                multi.start()
            except Exception:
                logger.exception(
                    "ReceiverManager %s: failed to start MultiStream",
                    self._radiod_id,
                )

    def start_ch_tailers(
        self,
        *,
        callsign: str,
        host_grid: str,
        proc_version: str,
        forward_flag: bool,
        cycle_batcher: Optional[object] = None,
    ) -> None:
        """Start one ChTailer per (radiod, mode) — CONTRACT v0.6 §17.

        Each tailer watches the ``<radiod_id>-msk144.log`` file that
        slot.py writes normalized jt9 decodes into, parses new lines, and
        forwards rows to ``cycle_batcher`` (cycle-aligned commit, log line
        in WSPR-parity format, foundation for cross-rx dedup).  When
        ``cycle_batcher`` is None the tailer falls back to the direct-to-
        sink Writer — kept so tests don't have to spin up a batcher.
        Rows land in the SQLite sink (``msk144.spots``); external upload
        is deferred (Phase 3).
        """
        callhash_path = self._spool_root / "callhash.json"
        for tailer_mode in ("msk144",):
            if not get_freqs(self._radiod, tailer_mode):
                continue
            log_path = self._log_dir / f"{self._radiod_id}-{tailer_mode}.log"
            try:
                tailer = ChTailer(
                    log_path=log_path,
                    mode=tailer_mode,
                    radiod_id=self._radiod_id,
                    reporter_id=self._reporter_id,
                    rx_source=self._rx_source,
                    host_call=callsign,
                    host_grid=host_grid,
                    processing_version=proc_version,
                    callhash_path=callhash_path,
                    forward_to_pskreporter=forward_flag,
                    cycle_batcher=cycle_batcher,
                )
                tailer.start()
                self._ch_tailers.append(tailer)
            except Exception:
                logger.exception(
                    "ReceiverManager %s: ch_tailer %s startup failed",
                    self._radiod_id, tailer_mode,
                )

    # --- shutdown ------------------------------------------------------

    def reset_source(self, **provision_kwargs) -> bool:
        """Tear this radiod's channels down and rebuild them in place.

        The scoped alternative to letting _ProgressGate withhold the
        systemd watchdog ping.  That works and costs the whole process:
        every sink, every decoder, and any peer radiod that was perfectly
        healthy.  This rebuilds one source.

        Returns True when the rebuild completed.  A failure is logged and
        reported, never raised: the caller is a recovery loop, and a
        recovery attempt that kills the recorder is worse than the fault
        it was answering.
        """
        logger.warning(
            "ReceiverManager %s: rebuilding source in place (scoped reset)",
            self._radiod_id,
        )
        try:
            self.stop()
        except Exception:
            logger.exception(
                "ReceiverManager %s: error during reset teardown",
                self._radiod_id,
            )
        try:
            self.provision_channels(**provision_kwargs)
            self.start_streams()
        except Exception as exc:  # noqa: BLE001 — recovery must not kill us
            logger.error(
                "ReceiverManager %s: scoped reset failed: %s",
                self._radiod_id, exc,
            )
            return False
        logger.info(
            "ReceiverManager %s: source rebuilt, %d sink(s)",
            self._radiod_id, len(self._sinks),
        )
        return True

    def stop(self) -> None:
        """Idempotent shutdown — safe to call multiple times."""
        if self._status_listener is not None:
            try:
                self._status_listener.stop()
            except Exception:
                logger.exception(
                    "ReceiverManager %s: error stopping status listener",
                    self._radiod_id,
                )
            self._status_listener = None

        if self._msqp_runtime is not None:
            try:
                self._msqp_runtime.stop_listener()
            except Exception:
                logger.exception(
                    "ReceiverManager %s: error stopping MSQP front-end listener",
                    self._radiod_id,
                )
            self._msqp_runtime = None

        for tailer in self._ch_tailers:
            try:
                tailer.stop()
            except Exception:
                logger.exception(
                    "ReceiverManager %s: error stopping ch_tailer",
                    self._radiod_id,
                )
        self._ch_tailers.clear()

        for multi in self._multi_streams:
            try:
                multi.stop()
            except Exception:
                logger.exception(
                    "ReceiverManager %s: error stopping MultiStream",
                    self._radiod_id,
                )
        self._multi_streams.clear()

        for sink in self._sinks:
            try:
                sink.stop()
            except Exception:
                logger.exception(
                    "ReceiverManager %s: error stopping sink",
                    self._radiod_id,
                )
        # Sinks intentionally kept in self._sinks so a final
        # stats_snapshot in MeteorScatterRecorder's stats thread can still
        # read them.

        for fd in self._log_fds.values():
            try:
                fd.close()
            except Exception:
                pass
        self._log_fds.clear()

        if self._control is not None:
            try:
                self._control.close()
            except Exception:
                pass
            self._control = None
