"""TOML config loader and defaults for meteor-scatter."""

from __future__ import annotations

import logging
import os
import re
import warnings
from pathlib import Path
from typing import Any, Optional

from .msqp_dates import ARCHIVE_WHEN, parse_party

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib  # type: ignore[no-redef]


log = logging.getLogger(__name__)

# zenodo.org/communities/hamsci, "Ham Radio Science Citizen Investigation", the
# community the MSQP procedure names (found 2026-10-18).  `msqp draft` refuses
# while the key is empty; a sandbox run sets a sandbox community's id instead.
ZENODO_COMMUNITY_ID = "1479b1c5-2a33-4f9e-9f09-fffcc9f4fe0b"

DEFAULT_CONFIG_PATH = Path("/etc/meteor-scatter/meteor-scatter-config.toml")
PER_INSTANCE_CONFIG_DIR = Path("/etc/meteor-scatter")


def resolve_config_path(
    instance: Optional[str] = None,
    explicit_path: Optional[Path] = None,
) -> Path:
    """Resolve which config file to load for this invocation.

    Resolution order (most → least specific):
      1. `explicit_path` (operator passed --config) — always wins.
      2. `$METEOR_SCATTER_CONFIG` env var — explicit override.
      3. `/etc/meteor-scatter/<instance>.toml` when `instance` is given
         and the file exists — the per-instance v0.8 world
         (sigmond's MULTI-INSTANCE-ARCHITECTURE.md §4).
      4. `/etc/meteor-scatter/meteor-scatter-config.toml` (legacy shared)
         — emits a DeprecationWarning when `instance` was given but
         the per-instance file does not exist (operator hasn't run
         `sudo smd instance migrate` yet).
      5. `/etc/meteor-scatter/meteor-scatter-config.toml` (legacy shared)
         silently when no instance was given (pre-instance world).
    """
    if explicit_path is not None:
        return Path(explicit_path)
    env_override = os.environ.get("METEOR_SCATTER_CONFIG")
    if env_override:
        return Path(env_override)
    if instance:
        per_instance = PER_INSTANCE_CONFIG_DIR / f"{instance}.toml"
        if per_instance.exists():
            return per_instance
        warnings.warn(
            f"per-instance config {per_instance} not found; falling "
            f"back to legacy shared config {DEFAULT_CONFIG_PATH}. "
            f"Migrate this host with `sudo smd instance migrate` "
            f"(MULTI-INSTANCE-ARCHITECTURE.md §6) — the legacy path "
            f"will be removed after the deprecation window.",
            DeprecationWarning,
            stacklevel=2,
        )
    return DEFAULT_CONFIG_PATH


def extract_reporter_id(config: dict) -> Optional[str]:
    """Read the reporter ID from the per-instance `[instance]` block.

    Returns None when the config has no `[instance]` block (legacy
    shared-config world).  Callers should fall back to a derived
    identifier (e.g. the radiod_id) when None is returned, so every
    spot row still carries a meaningful identifier during the
    deprecation window.
    """
    inst = config.get("instance")
    if not isinstance(inst, dict):
        return None
    rid = inst.get("reporter_id")
    if not isinstance(rid, str) or not rid:
        return None
    return rid

DEFAULTS: dict[str, Any] = {
    "paths": {
        "spool_dir": "/var/lib/meteor-scatter",
        "log_dir": "/var/log/meteor-scatter",
        # Empty by default — jt9 is resolved from /usr/local/bin at runtime
        # (sigmond's from-source wsjtx-decoders build; see
        # core.decoder.resolve_jt9_binary).  Set paths.decoder_jt9 to override.
        "decoder": "",
    },
    "processing": {
        # radiod LIFETIME tag (ka9q-python ≥3.13.0, ka9q-radio ≥0f8b622).
        # Channels self-destruct after this many radiod main-loop frames
        # (~50 Hz at the default 20 ms blocktime, so 6000 ≈ 2 min).  The
        # recorder refreshes lifetime every (frames / 4) seconds while
        # running, so a crashed/killed recorder leaves no residual
        # channels on radiod within ~2 min.
        # 0 = infinite (an explicit LIFETIME 0, no keep-alive — the
        # channel lives until radiod restarts or someone removes it).
        # Use only when you truly want a channel to outlive the recorder.
        "radiod_lifetime_frames": 6000,
    },
}

MSQP_DEFAULTS: dict[str, Any] = {
    "archive_dir": "/var/lib/meteor-scatter/archive",
    # "complex64" keeps a decoded slot's I/Q as the F32 WAV; "f16" keeps it as <stem>.iq16.zst
    # (binary16 x 4096, half the size).  Only capture = "iq" slots have I/Q to convert.
    "archive_dtype": "complex64",
    # "party": keep a decoded slot's recording only during a Meteor Scatter QSO Party (the dates
    # in msqp_dates.py, plus parties below).  "always" / "never" do as they say.
    "archive_when": "party",
    # Party dates this release does not know yet: ["2027-01-03/2027-01-05"], UTC days, inclusive.
    "parties": [],
    "archive_max_days": 90,
    "archive_max_gb": 2.0,
    "operator": "",
    "contact_email": "",
    "antenna": "",
    "comments": "",
    # Callsigns `msqp package` leaves out: a recording that holds only these goes, and their
    # decodes leave ALL.TXT and classification.csv.  exclude_reason says why, in the description.
    "exclude_calls": [],
    "exclude_reason": "",
    "zenodo_url": "https://zenodo.org",
    "zenodo_community": ZENODO_COMMUNITY_ID,
    "zenodo_token_path": "/etc/meteor-scatter/zenodo-token",
}


def resolve_msqp_instance_id(config: dict, reporter_id: Optional[str], radiod_id: str) -> str:
    """Who one source's MSQP recordings belong to: the reporter id the daemon was given,
    else the config's [instance] reporter id, else the radiod id.  Names the sidecar's
    reporter_id and the archive root; the daemon and `msqp package` both call it, each with
    the reporter id from resolve_reporter_id."""
    return reporter_id or extract_reporter_id(config) or radiod_id


# The files systemd/meteor-scatter@.service loads, in its order (EnvironmentFile=, each
# optional).  A later file overrides an earlier one.
COORDINATION_ENV = Path("/etc/sigmond/coordination.env")
INSTANCE_ENV_DIR = Path("/etc/meteor-scatter/env")
REPORTER_ID_VAR = "STATION_REPORTER_ID"


def parse_env_file(path: Path) -> dict[str, str]:
    """KEY=VALUE lines read the way systemd's EnvironmentFile= reads them: blank lines and
    lines starting with # or ; skipped, whitespace around key and value trimmed, one pair of
    surrounding quotes stripped.  A missing or unreadable file gives {}."""
    out: dict[str, str] = {}
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line[0] in "#;" or "=" not in line:
            continue
        key, _, val = line.partition("=")
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        out[key.strip()] = val
    return out


def unit_environment_files(instance: str) -> list[Path]:
    """The env files meteor-scatter@<instance>.service loads, in order: coordination.env, then
    env/%i.env (the instance as the unit name spells it), then env/%I.env (systemd's
    unescaping, which also turns "-" into "/").  Any spelling of a reporter id names the same
    unit: AC0G/B4, AC0G=B4 and AC0G\\x3dB4 all give the unit AC0G\\x3dB4."""
    from meteor_scatter._reporter_id import (systemd_instance, to_storage,
                                             unescape_systemd_instance)
    name = unescape_systemd_instance(instance.strip())
    if "/" in name:
        try:
            name = to_storage(name)
        except ValueError:
            pass
    percent_i = systemd_instance(name)
    percent_I = unescape_systemd_instance(percent_i.replace("-", "/"))
    return [COORDINATION_ENV, INSTANCE_ENV_DIR / f"{percent_i}.env",
            INSTANCE_ENV_DIR / f"{percent_I}.env"]


def resolve_reporter_id(config: dict, instance: Optional[str] = None,
                        environ=None) -> tuple[Optional[str], Optional[str]]:
    """(reporter id, where it came from) by the daemon's rule: the config's [instance]
    reporter_id, else STATION_REPORTER_ID.  When the variable is absent from this process's
    environment (sudo resets it) and an instance is named, read it from the files the unit
    would load for that instance, so a root-run command finds what the daemon was given.
    An empty value means no reporter id.  The source reads "config", "environment", the
    file's path, or None."""
    rid = extract_reporter_id(config)
    if rid:
        return rid, "config"
    env = os.environ if environ is None else environ
    if REPORTER_ID_VAR in env:
        val = (env.get(REPORTER_ID_VAR) or "").strip()
        return (val, "environment") if val else (None, None)
    if not instance:
        return None, None
    val, src = None, None
    for path in unit_environment_files(instance):
        got = parse_env_file(path)
        if REPORTER_ID_VAR in got:
            val, src = got[REPORTER_ID_VAR].strip(), str(path)
    return (val, src) if val else (None, None)


# A callsign as exclude_calls takes it: letters, digits and "/", holding a letter and a digit.
CALLSIGN_RE = re.compile(r"(?=[A-Z0-9/]*[A-Z])(?=[A-Z0-9/]*[0-9])[A-Z0-9/]{3,}")


def get_msqp(config: dict) -> dict:
    """Return the [msqp] block merged over MSQP_DEFAULTS, validated."""
    raw = dict(MSQP_DEFAULTS)
    raw.update(config.get("msqp", {}) or {})
    days, gb = raw["archive_max_days"], raw["archive_max_gb"]
    if isinstance(days, bool) or not isinstance(days, int) or days < 1:
        raise ValueError(f"msqp.archive_max_days must be a positive int; got {days!r}")
    if isinstance(gb, bool) or not isinstance(gb, (int, float)) or gb <= 0:
        raise ValueError(f"msqp.archive_max_gb must be a positive number; got {gb!r}")
    raw["archive_max_gb"] = float(gb)
    for key in ("operator", "contact_email", "antenna", "comments", "exclude_reason",
                "zenodo_url", "zenodo_community"):
        if not isinstance(raw[key], str):
            raise ValueError(f"msqp.{key} must be a string; got {raw[key]!r}")
    calls = raw["exclude_calls"]
    if not isinstance(calls, list) or not all(isinstance(c, str) and CALLSIGN_RE.fullmatch(
            c.strip().upper()) for c in calls):
        raise ValueError(f'msqp.exclude_calls must be a list of callsigns, like ["KE0OP"]; '
                         f"got {calls!r}")
    raw["exclude_calls"] = list(dict.fromkeys(c.strip().upper() for c in calls))
    if raw["archive_when"] not in ARCHIVE_WHEN:
        raise ValueError(f'msqp.archive_when must be "party", "always" or "never"; '
                         f'got {raw["archive_when"]!r}')
    if not isinstance(raw["parties"], list):
        raise ValueError(f'msqp.parties must be a list, like ["2027-01-03/2027-01-05"]; '
                         f'got {raw["parties"]!r}')
    for party in raw["parties"]:
        try:
            parse_party(party)
        except ValueError as exc:
            raise ValueError(f"msqp.parties: {exc}") from None
    if raw["archive_dtype"] not in ("complex64", "f16"):
        raise ValueError(f'msqp.archive_dtype must be "complex64" or "f16"; '
                         f'got {raw["archive_dtype"]!r}')
    for key in ("archive_dir", "zenodo_token_path"):
        if not isinstance(raw[key], str) or not raw[key]:
            raise ValueError(f"msqp.{key} must be a non-empty string; got {raw[key]!r}")
    return raw


def _per_band(radiod_block: dict, key: str, freq_hz: int) -> Optional[float]:
    table = (radiod_block.get("msk144", {}) or {}).get(key, {}) or {}
    v = table.get(str(int(freq_hz)))
    return float(v) if v is not None else None


def get_scale_db(radiod_block: dict, freq_hz: int) -> Optional[float]:
    """Calibrated dB scale for one band, or None when uncalibrated."""
    return _per_band(radiod_block, "scale_db", freq_hz)


def get_noise_cal_dbfs(radiod_block: dict, freq_hz: int) -> Optional[float]:
    """Calibrated noise floor (dBFS) for one band, or None."""
    return _per_band(radiod_block, "noise_cal_dbfs", freq_hz)


# MSK144 T/R sequence length (seconds).  This MUST match the T/R period the
# transmitting WSJT-X stations use, or the recorded slots won't frame their
# transmissions cleanly (a mismatch still decodes — MSK144 frames are self-
# contained — but the same TX shows up in adjacent slots with a wandering dt).
# The WSJT-X User Guide sets MSK144 to 15 s, so that is our default; WSJT-X
# also offers 5, 10 and 30 s.  A 30 s transmission spans two of our slots, and
# ch_tailer spots its repeat in the second slot once.  Overridable per radiod
# via the
# ``[radiod.msk144] tr_period_sec`` key.  We record one T/R-aligned slot per
# period and decode it once with ``jt9 --msk144 -p <tr_period_sec>``.
MSK144_CADENCE_SEC = 15.0
# Single decode mode for this client.  Kept as a tuple so the per-mode loops
# inherited from the FT4/FT8 skeleton iterate cleanly over just this one.
MODES = ("msk144",)
DEFAULT_SAMPLE_RATE = 12000
DEFAULT_PRESET = "usb"
DEFAULT_ENCODING = "s16be"
# [radiod.msk144] capture: "usb" asks radiod for 12 kHz USB audio per frequency (today's path);
# "iq" asks for one F32 I/Q channel per frequency, makes the audio from it, and keeps the I/Q of
# slots decoded in an MSQP.  "usb" stays the default until the side-by-side proof passes.
CAPTURE_MODES = ("usb", "iq")
DEFAULT_CAPTURE = "usb"
# capture = "iq" asks radiod for the `usb` preset's passband, in Hz relative to the dial frequency.
IQ_SAMPLE_RATE = 12000      # the I/Q channel's rate; jt9's MSK144 path expects 12 kHz audio
IQ_LOW_EDGE_HZ = 50.0
IQ_HIGH_EDGE_HZ = 3000.0


def load_config(path: Path | None = None) -> dict:
    """Load and merge config with defaults."""
    config_path = path or Path(
        os.environ.get("METEOR_SCATTER_CONFIG", str(DEFAULT_CONFIG_PATH))
    )
    if not config_path.exists():
        raise FileNotFoundError(f"Config not found: {config_path}")

    with open(config_path, "rb") as f:
        raw = tomllib.load(f)

    raw.setdefault("paths", {})
    if "keep_wav" in raw["paths"]:
        log.warning(
            "paths.keep_wav retired: meteor-scatter now keeps decoded "
            "recordings in msqp.archive_dir"
        )
    for key, val in DEFAULTS["paths"].items():
        raw["paths"].setdefault(key, val)

    raw.setdefault("processing", {})
    for key, val in DEFAULTS["processing"].items():
        raw["processing"].setdefault(key, val)

    lifetime = raw["processing"]["radiod_lifetime_frames"]
    if not isinstance(lifetime, int) or lifetime < 0:
        raise ValueError(
            f"processing.radiod_lifetime_frames must be a non-negative int "
            f"(frames; ~50 Hz at default blocktime); got {lifetime!r}"
        )

    _apply_variant(raw)

    # [msqp] is validated where it is used, not here: the daemon logs a bad block and runs
    # without an archive (recorder._build_msqp_runtimes), `validate` warns, `config apply`
    # refuses, and `msqp package` / `draft` refuse.  A typo there must never stop decoding.
    return raw


# A variant is a second instance that records the same radiod and reporter id as the station's
# own instance, for a side-by-side test (Geminids 2026: F32 I/Q against the 16-bit USB control).
# `[instance] variant = "f32"` sets it; `smd admin instance add <client> <id> --variant f32`
# writes it.  A variant keeps its spool, spot log and archive apart from the control's (the
# spool and log are keyed by radiod status, which the two share) and never delivers: its sink
# rows are written local, which no upload source reads, and it starts no sender.  Otherwise
# every spot would reach wsprdaemon.org and PSKReporter twice under one reporter id.
VARIANTS: dict[str, dict[str, Any]] = {
    # capture = "iq" is the point of the variant, so it overrides the copied [radiod.msk144];
    # the archive cap defaults higher because a slot decoded in a party keeps its F32 I/Q.
    "f32": {"capture": "iq", "archive_max_gb": 20.0},
}


def get_variant(config: dict) -> Optional[str]:
    """The `[instance] variant` this config names, lower-cased, or None.  Raises ValueError
    for a variant meteor-scatter does not know."""
    inst = config.get("instance")
    v = inst.get("variant") if isinstance(inst, dict) else None
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    if not isinstance(v, str) or v.strip().lower() not in VARIANTS:
        raise ValueError(f"instance.variant must be one of {sorted(VARIANTS)}; got {v!r}")
    return v.strip().lower()


def _apply_variant(raw: dict) -> None:
    """Give a variant instance its own spool, log and archive, and its variant's settings.
    Idempotent: a directory that already ends in the variant's name is left as it is, so a
    config written before variants existed (spool_dir = ".../f32") keeps its paths."""
    variant = get_variant(raw)
    if variant is None:
        return
    spec = VARIANTS[variant]
    for key in ("spool_dir", "log_dir"):
        d = str(raw["paths"][key]).rstrip("/")
        if Path(d).name != variant:
            raw["paths"][key] = f"{d}/{variant}"
    msqp = raw.setdefault("msqp", {})
    if isinstance(msqp, dict):
        adir = str(msqp.get("archive_dir", MSQP_DEFAULTS["archive_dir"])).rstrip("/")
        if not adir.endswith(f"-{variant}"):
            msqp["archive_dir"] = f"{adir}-{variant}"
        msqp.setdefault("archive_max_gb", spec["archive_max_gb"])
    blocks = raw.get("radiod", [])
    for block in [blocks] if isinstance(blocks, dict) else blocks:
        if isinstance(block, dict):
            block.setdefault("msk144", {})["capture"] = spec["capture"]


def resolve_radiod_block(config: dict, radiod_id: str | None) -> dict:
    """Find the [[radiod]] block matching radiod_id.

    Match on the canonical ``status`` field (mDNS multicast name) per
    RADIOD-IDENTIFICATION.md §3.1.  Phase 6 cutover (this release)
    removed acceptance of the legacy ``id`` field; operators still
    using legacy configs must run ``sudo smd radiod migrate --yes``
    before restarting daemons.

    If radiod_id is None, the config must contain exactly one [[radiod]].
    """
    radiod_blocks = config.get("radiod", [])
    if isinstance(radiod_blocks, dict):
        radiod_blocks = [radiod_blocks]

    if not radiod_blocks:
        raise ValueError("Config contains no [[radiod]] blocks")

    if radiod_id is None:
        if len(radiod_blocks) != 1:
            raise ValueError(
                f"--radiod-id required: config has {len(radiod_blocks)} "
                f"[[radiod]] blocks"
            )
        return radiod_blocks[0]

    for block in radiod_blocks:
        if block.get("status") == radiod_id:
            return block

    available = [b.get("status", "<unnamed>") for b in radiod_blocks]
    raise ValueError(
        f"No [[radiod]] block with status={radiod_id!r}. "
        f"Available: {', '.join(available)}.  "
        "If you see legacy `id` fields in the config, run "
        "`sudo smd radiod migrate --yes` to rewrite them per "
        "RADIOD-IDENTIFICATION.md §3.1."
    )


def get_freqs(radiod_block: dict, mode: str = "msk144") -> list[int]:
    """Extract frequency list for a mode (this client uses only 'msk144')."""
    mode_block = radiod_block.get(mode, {})
    return list(mode_block.get("freqs_hz", []))


def get_mode_params(radiod_block: dict, mode: str) -> dict:
    """Extract sample_rate, preset, encoding, tr_period_sec, capture for a mode.

    Raises ValueError for a ``capture`` other than "usb" or "iq", and for capture = "iq" with a
    ``sample_rate`` other than 12000.
    """
    mode_block = radiod_block.get(mode, {})
    capture = _capture(mode_block)
    sample_rate = int(mode_block.get("sample_rate", DEFAULT_SAMPLE_RATE))
    if capture == "iq" and sample_rate != IQ_SAMPLE_RATE:
        raise ValueError(
            f"radiod.{mode}.sample_rate must be {IQ_SAMPLE_RATE} with capture = \"iq\"; "
            f"got {sample_rate}"
        )
    return {
        "sample_rate": sample_rate,
        "preset": mode_block.get("preset", DEFAULT_PRESET),
        "encoding": mode_block.get("encoding", DEFAULT_ENCODING),
        "tr_period_sec": float(
            mode_block.get("tr_period_sec", MSK144_CADENCE_SEC)
        ),
        "capture": capture,
    }


def _capture(mode_block: dict) -> str:
    capture = mode_block.get("capture", DEFAULT_CAPTURE)
    if not isinstance(capture, str) or capture not in CAPTURE_MODES:
        raise ValueError(
            f"radiod.msk144.capture must be one of {CAPTURE_MODES}; got {capture!r}"
        )
    return capture


def first_mode_error(blocks) -> Optional[str]:
    """The first config error get_mode_params finds across the radiod blocks, or None.  The
    daemon refuses to start on one (EX_CONFIG 78), as it does for the unconfigured sentinel."""
    for block in blocks:
        for mode in MODES:
            try:
                get_mode_params(block, mode)
            except ValueError as e:
                return str(e)
    return None


# Unconfigured-radiod sentinel — sigmond bring-up seeds a fresh recorder
# config with this placeholder in place of the radiod mDNS status name
# (mirrors sigmond.harmonize._RADIOD_STATUS_PLACEHOLDER).  It can never
# resolve, so a daemon started against it would crash-loop forever; the
# daemon fails fast (EX_CONFIG 78) and `validate` flags it instead.
RADIOD_STATUS_PLACEHOLDER = "<configure-via-config-init>"


def is_placeholder_status(status) -> bool:
    """True when a radiod `status` value is still the unconfigured sentinel."""
    return (status or "").strip() == RADIOD_STATUS_PLACEHOLDER


def resolve_radiod_status(radiod_block: dict) -> str:
    """Resolve the radiod mDNS control/status multicast name.

    Reads the canonical ``status`` field per
    RADIOD-IDENTIFICATION.md §3.1.  Phase 6 cutover (this release)
    removed the legacy paths (``RADIOD_<ID>_STATUS`` env override
    and ``radiod_status`` field) — operators with legacy configs
    must run ``sudo smd radiod migrate --yes``.
    """
    status = radiod_block.get("status")
    if not status:
        raise ValueError(
            "[[radiod]] block has no `status` field.  Run "
            "`sudo smd radiod migrate --yes` if this config still "
            "uses the legacy `radiod_status` field, or run "
            "`meteor-scatter config init` for a fresh config."
        )
    return status


def derive_source_key(radiod_block: dict) -> str:
    """Canonical source identifier for a radiod block.

    Returns ``radiod:<status_address>`` — matches
    ``sigmond.sources.SourceKey`` string form and wspr-recorder's
    ``SourceConfig.key`` so a spot's ``rx_source`` tag is comparable
    across clients.
    """
    return f"radiod:{resolve_radiod_status(radiod_block)}"


def ensure_sources(config: dict) -> list[dict]:
    """Normalise ``[[radiod]]`` blocks into a list of source descriptors.

    Each entry has:
      ``key``               — ``radiod:<status_address>`` (matches
                              ``derive_source_key``)
      ``radiod_id``         — the mDNS status name (canonical id per
                              RADIOD-IDENTIFICATION.md §3.1)
      ``status_address``    — same value, kept for callers that read
                              the field by that name
      ``radiod_block``      — the original block (freqs, lifetime, etc.)
    """
    blocks = config.get("radiod", [])
    if isinstance(blocks, dict):
        blocks = [blocks]

    sources: list[dict] = []
    for block in blocks:
        try:
            status = resolve_radiod_status(block)
        except ValueError:
            # Skip blocks missing the `status` field — same shape
            # ``resolve_radiod_block`` would reject; callers should
            # not assume every entry resolves.
            continue
        sources.append({
            "key": f"radiod:{status}",
            "radiod_id": status,
            "status_address": status,
            "radiod_block": block,
        })
    return sources
