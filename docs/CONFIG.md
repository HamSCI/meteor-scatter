# Configuration reference

> **Audience:** operator/contributor
> **Status:** current
> **Verified against:** meteor-scatter 7a34b06 on 2026-10-06 — delivery-mode text checked against deploy.toml and core/recorder.py
> **Canonical for:** every meteor-scatter TOML key and environment variable

Config file: `/etc/meteor-scatter/<instance>.toml` (preferred) or the
legacy shared `/etc/meteor-scatter/meteor-scatter-config.toml`; override
with `--config` or `METEOR_SCATTER_CONFIG`. TOML format.

A starter template lives at
[config/meteor-scatter-config.toml.template](../config/meteor-scatter-config.toml.template).
Don't hand-copy it — `meteor-scatter config init` (or
`smd config init meteor-scatter`) renders it with the station identity
already filled in.

Every default below is read from `src/meteor_scatter/config.py`
(`DEFAULTS`, `MSK144_CADENCE_SEC`, `DEFAULT_SAMPLE_RATE`,
`DEFAULT_PRESET`, `DEFAULT_ENCODING`) or from the `.get(key, default)`
call site named in the row.

## `[station]`

| Key | Default | Meaning |
|---|---|---|
| `callsign` | *(none — warn)* | Your callsign; the PSKReporter reporter identity. `validate` warns when empty, and the uploader refuses to start without it. |
| `grid_square` | *(none — warn)* | Maidenhead locator, 6–10 characters. Same warn/refuse behaviour as `callsign`. |
| `antenna` | `""` | Free-form antenna text passed to PSKReporter alongside each spot (`recorder._start_uploaders`). Not in the template; add it if you want it published. |
| `psws_station_id` | *(unset)* | Optional PSWS station ID. meteor-scatter does not need it. |
| `psws_instrument_id` | *(unset)* | Optional PSWS instrument ID. |

## `[paths]`

| Key | Default | Meaning |
|---|---|---|
| `spool_dir` | `/var/lib/meteor-scatter` | Spool root. Slots land in `<spool_dir>/<radiod_id>/msk144/`. |
| `log_dir` | `/var/log/meteor-scatter` | Spot-log dir. One append-only file per radiod: `<radiod_id>-msk144.log`. |
| `keep_wav` | *(retired)* | Retired. A config that still sets it loads, with a warning. The daemon now keeps each recording that decoded something in the MSQP archive (`[msqp] archive_dir`) and deletes the rest. |
| `decoder_kind` | `"jt9"` | Which decoder backend `SlotWorker` uses. `VALID_DECODER_KINDS = ("jt9",)` — jt9 is the only accepted value. |
| `decoder_jt9` | `""` | Explicit path to a jt9 binary. Empty (the default) means "resolve `jt9` from PATH", where sigmond's from-source WSJT-X 3.0.2 build installs it as `/usr/local/bin/jt9`. |
| `decoder` | `""` | Legacy alias for `decoder_jt9`, consulted only when `decoder_jt9` is absent. Prefer `decoder_jt9`. |
| `pskreporter_tcp` | `true` | Historical knob. The `PskReporterTcp` transport is TCP-only, so setting it `false` logs "ignored" and changes nothing. |

An explicit decoder override that resolves to neither an existing file
nor a `which`-able name is a `validate` **warning** (not a failure) — the
recorder still records slots, it just cannot decode them.

**A second instance on the same radiod needs its own directories.** The
F32 side-by-side proof runs one `capture = "usb"` instance and one
`capture = "iq"` instance on one radiod. Give the second instance its own
`spool_dir`, `log_dir` and `[msqp] archive_dir`. Spool file names come
from the slot time and the frequency, and the log name comes from the
radiod id. Two instances that share these paths therefore write spool
files under the same names and append to the same
`<radiod_id>-msk144.log`. The archive also collides when both instances
share a reporter id. `compare-capture.py` then has no separate old and
new logs to compare. Nothing checks for this at startup.

## `[msqp]` (optional)

Settings for the MSQP capture: the archive of decoded recordings and the Zenodo draft.
The daemon reads the archive keys.  `msqp package` and `msqp draft` read the operator and
Zenodo keys.  See the MSQP section of OPERATIONS.md.

A bad value in this block costs the archive, never the decodes.  The daemon logs the error and
runs on without an archive.  `validate` warns about it, and `config apply` refuses the change.
`msqp package` and `msqp draft` refuse to run until you fix it.

| Key | Default | Meaning |
|---|---|---|
| `archive_dir` | `/var/lib/meteor-scatter/archive` | Archive root. Each instance writes under `<archive_dir>/<instance>/<band>/<YYYYMMDD>/`, where `<instance>` is the reporter id made safe for a path. Keep it on the spool's filesystem so keeping a recording is a rename. The unit's `ProtectSystem=strict` lets the daemon write only under its `ReadWritePaths`, which include `/var/lib/meteor-scatter`. Put the archive anywhere else and the daemon cannot write there: archiving stops with one warning. A systemd drop-in that adds the directory to `ReadWritePaths` lifts that. |
| `archive_when` | `"party"` | When to keep a decoded slot's recording. `"party"` keeps it only during a Meteor Scatter QSO Party. `"always"` keeps every one, `"never"` keeps none. Spots go out all year whatever this says. |
| `parties` | `[]` | Party dates this release does not carry, such as `["2027-01-03/2027-01-05"]`: first and last UTC day, both included, at most 31 days. They add to the dates in `src/meteor_scatter/msqp_dates.py`. |
| `archive_max_days` | `90` | How many days the archive keeps, today included. With 90 it keeps today and the 89 days before it; the hourly prune deletes older days. A positive integer. |
| `archive_max_gb` | `2.0` | Delete the oldest days until the instance's archive fits. A positive number. The age cap and the size cap both apply. |
| `operator` | `""` | Operator names and calls for the Zenodo record. `msqp package` refuses while empty. |
| `contact_email` | `""` | Contact address for the record. `msqp package` refuses while empty. |
| `antenna` | `""` | Antenna description for the record. `msqp package` refuses while empty. |
| `comments` | `""` | Optional free text added to the record's description. |
| `exclude_calls` | `[]` | Callsigns `msqp package` leaves out, such as a neighbour heard by ground wave. A recording whose decodes all name one of them stays out of the package; any other recording stays whole, and only those calls' decodes leave `ALL.TXT` and `classification.csv`. A recording with no decodes stays. A decode names a call when a whole word of its message matches, case aside: `KE0OP/P` matches KE0OP, `KE0OPX` does not. A list of callsigns. |
| `exclude_reason` | `""` | Optional reason for `exclude_calls`, added to the description's sentence that names them. |
| `zenodo_url` | `https://zenodo.org` | Zenodo server. Use `https://sandbox.zenodo.org` with a sandbox token to practise. |
| `zenodo_community` | `1479b1c5-2a33-4f9e-9f09-fffcc9f4fe0b` | The MSQP community's Zenodo identifier (zenodo.org/communities/hamsci). A sandbox practice run needs a sandbox community's id here instead. `msqp draft` refuses while empty. |
| `zenodo_token_path` | `/etc/meteor-scatter/zenodo-token` | File holding the Zenodo token. It must be a regular file, mode 0600, with no symlink in the way. |

## `[processing]`

Not present in the template; defaulted by `config.load_config()`.

| Key | Default | Meaning |
|---|---|---|
| `radiod_lifetime_frames` | `6000` | radiod `LIFETIME` tag, in radiod main-loop frames (~50 Hz at the default 20 ms blocktime, so 6000 ≈ 2 min). Channels self-destruct after this many frames without a keep-alive; the recorder refreshes every `frames / 4` seconds while running, so a crashed daemon leaves no residual channels on radiod. `0` = infinite (no `LIFETIME` tag, no keep-alive). Must be a non-negative int, else `load_config` raises. |

## `[timing]` (optional)

| Key | Default | Meaning |
|---|---|---|
| `chain_delay_ns` | `0` | Contract §8 standalone fallback: nanoseconds of SDR + radiod + multicast latency. Almost always overridden by `RADIOD_<ID>_CHAIN_DELAY_NS` from `/etc/sigmond/coordination.env`. Surfaced in inventory as `chain_delay_ns_applied`; MSK144 spot times are T/R-slot-quantized, so this is a contract hook, not a correction meteor-scatter applies. |

## `[instance]` (optional, per-instance configs)

| Key | Default | Meaning |
|---|---|---|
| `reporter_id` | *(none)* | The per-instance reporter identity written onto every spot row (contract §19). Resolution order: `[instance].reporter_id` → `STATION_REPORTER_ID` from coordination.env → the radiod hostname, with a loud warning, because that fallback misattributes uploads all the way to PSKReporter. The unit hands the daemon `STATION_REPORTER_ID` from `/etc/sigmond/coordination.env` and then `/etc/meteor-scatter/env/<instance>.env`; the later file wins. sudo drops the variable, so a command run under sudo (`msqp package`) reads it from those same files. |
| `variant` | *(none)* | Makes this a side-by-side instance of the station's own: same radiod, same reporter id. The one variant today, `"f32"`, captures F32 I/Q (`capture = "iq"` on every `[radiod.msk144]`), appends `/f32` to `spool_dir` and `log_dir` and `-f32` to `msqp.archive_dir` (each unless it already ends that way), and defaults `msqp.archive_max_gb` to 20. A variant never delivers: it starts no sender, whatever `METEOR_SCATTER_DELIVERY_MODE` says, and writes its sink rows `local = 1`, which no upload reads. Otherwise every spot would arrive twice under one reporter id. `smd admin instance add meteor-scatter <id> --variant f32` writes it. |

## `[[radiod]]` (one or more)

| Key | Default | Meaning |
|---|---|---|
| `status` | **required** | The radiod control/status **mDNS multicast name**, e.g. `sigma-rx888mk2-status.local` — never an IP (RADIOD-IDENTIFICATION.md §3.1). The template ships the sentinel `<configure-via-config-init>`, which `validate` fails on and the daemon refuses to start against (exit 78). |

The legacy `id` and `radiod_status` fields were removed at the Phase 6
cutover. A config that still has them fails with a pointer to
`sudo smd radiod migrate --yes`.

### `[radiod.msk144]`

The only mode block — `config.MODES = ("msk144",)`.

| Key | Default | Meaning |
|---|---|---|
| `freqs_hz` | `[]` (warn) | Dial frequencies to monitor. Template ships 10 m (`28_145_000`) and 6 m (`50_260_000`), the conventional WSJT-X MSK144 monitoring channels. Empty → `validate` warns and the instance provisions no channels. |
| `sample_rate` | `12000` | WSJT-X protocol requirement. |
| `preset` | `"usb"` | radiod preset. Its filter (low +50, high +3k → ~2950 Hz passband) is the full SSB audio width a real WSJT-X station receives on. **Do not narrow it:** MSK144 is ~2.4–2.5 kHz wide (2000 baud MSK) centred on 1500 Hz, and a tighter filter clips the sidebands and kills decodes. |
| `encoding` | `"s16be"` | Wire encoding requested from radiod. |
| `capture` | `"usb"` | `"usb"` asks radiod for one 12 kHz USB audio channel per frequency, as before. `"iq"` asks for one F32 I/Q channel per frequency (radiod's `iq` preset at 12 kHz complex, AGC off, gain 0 dB, filter edges +50 Hz to +3000 Hz re the dial frequency: the `usb` preset's passband) and ignores `preset`. meteor-scatter makes the USB audio from the I/Q (its real part), writes it for jt9, and on a decode keeps the slot's I/Q, not the audio. The kept file is `<band>/<day>/<stem>.wav`, two-channel 32-bit float (I, then Q), at radiod's scale with no gain, 1.44 MB per 15 s slot; the sidecar says `"capture": "iq"` and adds `iq_sample_rate`, `iq_encoding` (`f32le`), `iq_center_hz`, `iq_filter_hz` (`[50, 3000]`). A slot holding NaN or inf logs one warning; jt9 sees them as 0, the I/Q file keeps them, and the sidecar gives `nonfinite_samples` and `iq_contains_nonfinite`. With `capture = "iq"`, `sample_rate` must be 12000: any other rate fails `validate`, and the daemon refuses to start (EX_CONFIG 78) with a message naming the key. The I/Q is written as `<stem>.iq.wav.part` and renamed on success, so a failed write keeps no I/Q and the decode goes on with no archive entry; a crash leaves nothing a reader can mistake for a recording, and the daemon sweeps `*.wav`, `*.iq.wav` and `*.part` older than two slot periods from the spool at startup. Every kept sidecar, in both capture modes, carries a `timing` block (`slot_start_utc_exact`, `first_sample_rtp`, `first_sample_offset`, `anchor_rtp`, `label_anchor_utc`, `batch_rtp_basis`, `sample_rate`, `anchor` = `{utc, source, rtp_referenced, offset_ns}` (the original pin), `timing_authority_applied` built from the anchor that labelled the slot, and `notes`). All of it comes from one snapshot taken when the slot is harvested, with the clock locked. `utc(sample i) = label_anchor_utc + (first_sample_offset + i) / sample_rate` reproduces the slot's label to one sample; `label_anchor_utc - anchor.utc` is the slide since the stream was pinned; `slot_start_utc_exact` is the requested boundary and lies within half a sample of sample 0's UTC. Those labels hold to a sample only when `batch_rtp_basis` is `"delivered_rtp_start"` (ka9q-python reports each batch's first-sample RTP). `"last_packet_minus_n"` means an older ka9q-python gave only the last packet's header: every label then runs one packet early (each sample lies one packet, about 20 ms for a 20 ms frame, later than the formula says), more under loss. `"mixed"` means the basis changed while the anchor held. The kept sidecar also carries a `gain_chain` note that lists, in order, the keys holding each gain stage (`frontend`, `channel_requested`/`channel_reported`, `scale_db`, `wav_gain_db`); the stored I/Q carries no gain of its own. Any other `capture` value fails config validation. jt9 gets F32 audio only with `capture = "iq"` and only when it is UberSDR's port (its `-h` lists `--msk-shmsg`); otherwise it gets 16-bit audio. With `capture = "usb"` the audio, and the kept WAV, stay 16-bit whatever jt9 is installed: installing the port leaves a usb instance unchanged. |
| `tr_period_sec` | `15` (`MSK144_CADENCE_SEC = 15.0`) | The MSK144 T/R sequence length in seconds. This is simultaneously the recorded slot length, the decode cadence, and `jt9 -p`. It **must match the T/R period the stations you monitor use** — a mismatch still decodes (MSK144 frames are self-contained) but the same TX shows up in adjacent slots with a wandering `dt`. MSK144's nominal period is 15 s, and the Meteor Scatter QSO Party records 15 s per slot; 30 s suits only a station monitoring a 30 s schedule. |

Two optional sub-tables hold the per-band scale for MSQP recordings. Each is keyed by the
frequency in Hz written as a string, one key for each entry of `freqs_hz`.
`meteor-scatter msqp calibrate` writes both.

| Table | Meaning |
|---|---|
| `[radiod.msk144.scale_db]` | The fixed gain in dB the WAV writer applies to that band. A band with no entry keeps the old per-slot peak normalisation, and its sidecars read `"scale": "uncalibrated"`. |
| `[radiod.msk144.noise_cal_dbfs]` | The band's noise floor at calibration, in dB relative to radiod's float full scale (1.0). The daemon measures it on the float samples, before the writer applies `scale_db`, so the floor inside the WAV sits at this value plus `scale_db`. The noise watch compares the running floor against it. A band with no entry has no watch. |

```toml
[radiod.msk144.scale_db]
"28145000" = 12.4
"50260000" = 9.8

[radiod.msk144.noise_cal_dbfs]
"28145000" = -62.4
"50260000" = -59.8
```

Note that the sink's cycle *bucketing* grid is a fixed
`MSK144_CYCLE_SEC = 15.0` in `core/cycle_batcher.py`, independent of
`tr_period_sec` — a spot's time is floored to a 15 s boundary to compute
`cycle_start_iso`.

## Resolution rules

### Which config file is loaded

`config.resolve_config_path()`, most to least specific:

1. `--config <path>` — always wins.
2. `$METEOR_SCATTER_CONFIG`.
3. `/etc/meteor-scatter/<instance>.toml` when `--instance` was passed
   and the file exists (the per-instance v0.8 world).
4. `/etc/meteor-scatter/meteor-scatter-config.toml` — legacy shared, with
   a one-line `DeprecationWarning` when an instance *was* given but its
   per-instance file does not exist (the host has not been through
   `sudo smd instance migrate`).
5. The same legacy path silently when no instance was given.

`inventory --json` and `validate --json` both report the absolute path
they loaded (`config_path`), so there is never a guess about which file
is live.

### Which `[[radiod]]` block is used

`config.resolve_radiod_block()` matches `--radiod-id` against each
block's `status` field. With no `--radiod-id`, the config must contain
exactly one `[[radiod]]` block or the call raises. The systemd unit
passes `--radiod-id %i` alongside `--instance %i`.

### `chain_delay_ns` precedence

`RADIOD_<ID>_CHAIN_DELAY_NS` in the environment (sigmond writes it into
`/etc/sigmond/coordination.env`, uppercased with `-` and `.` → `_`) wins
over `[timing].chain_delay_ns`.

## Environment variables honored

Read from `/etc/sigmond/coordination.env` and
`/etc/meteor-scatter/env/<instance>.env` by the unit's `EnvironmentFile=`
lines (the `%i` form is the working one — `%I` unescapes dashes into
slashes).

| Variable | Default | Effect |
|---|---|---|
| `METEOR_SCATTER_CONFIG` | — | Config path override (below `--config`). |
| `METEOR_SCATTER_DELIVERY_MODE` | `direct` | `direct` runs the in-process PSKReporter uploader; `deposit` leaves rows in the sink flagged `forward_to_pskreporter=True` for the wsprdaemon server's forwarder; `off`/`none`/`disabled` start no sender and flag rows `False`, so the host's hs-uploader daemon posts them through `psk-pskreporter`; a host without the daemon publishes nothing. sigmond seeds `off` from `deploy.toml [contract.instance_env]`. |
| `METEOR_SCATTER_DIRECT_DEDUP` | `0` | Opt in to the cross-rx dedup CTE in the direct pipeline. Off by default because the CTE trips `disk I/O error` when `sink.db` is shared with wspr-recorder. |
| `METEOR_SCATTER_LOG_LEVEL` | — | Log level; beaten only by `--log-level`. Re-read on `SIGHUP`. |
| `CLIENT_LOG_LEVEL` | — | Suite-wide fallback for the above (contract §11). |
| `METEOR_SCATTER_CYCLE_DEADLINE_SEC` | `10.0` | Wall-clock window after the first spot lands in a cycle batch before it flushes. |
| `METEOR_SCATTER_CHANNEL_VERIFY_TIMEOUT_S` | `10` | Per-channel radiod verify budget. |
| `METEOR_SCATTER_CHANNEL_VERIFY_RETRIES` | `1` | Retries per channel (1.5 s backoff). |
| `METEOR_SCATTER_CHANNEL_VERIFY_BUDGET_S` | `120` | Whole-provisioning deadline; channels still unverified after it are skipped with a warning. |
| `METEOR_SCATTER_SETTLE_MAX_OFFSET_US` | `100` | chrony settle gate: ceiling on \|Last offset\|. |
| `METEOR_SCATTER_SETTLE_REQUIRED_CYCLES` | `3` | Consecutive settled polls required. |
| `METEOR_SCATTER_SETTLE_POLL_SEC` | `5.0` | Settle-gate poll interval. |
| `METEOR_SCATTER_SETTLE_TIMEOUT_SEC` | `60.0` | Cap on the settle wait; timing out logs loudly and proceeds degraded. |
| `SIGMOND_SQLITE_PATH` | `/var/lib/sigmond/sink.db` | Sink location. Its presence is also what selects `SqliteSource` over the `.spots.txt` file fallback. |
| `STATION_REPORTER_ID` | — | Site-wide reporter id; the fallback below `[instance].reporter_id`. |
| `STATION_CALL` / `STATION_GRID` | — | Wizard pre-fills only (contract §14.3). |
| `SIGMOND_INSTANCE` / `SIGMOND_RADIOD_STATUS` / `SIGMOND_RADIOD_COUNT` / `SIGMOND_RADIOD_INDEX` | — | §14.3 env bag consumed by `config init --non-interactive`. |
| `RADIOD_<ID>_CHAIN_DELAY_NS` | — | Per-radiod chain delay (contract §8). |
| `METEOR_SCATTER_HELP_TOML` / `METEOR_SCATTER_CLI` | — | Wizard plumbing: override the help sidecar and the CLI binary the wizard shells out to. |

⚠ **`meteor-scatter env apply` manages no keys in this build.**
`configurator._ENV_WRITABLE_KEYS` is the empty set, so every payload key
is rejected with "unknown / unmanaged keys". `env show` works. Set
`METEOR_SCATTER_DELIVERY_MODE` and friends by editing
`/etc/meteor-scatter/env/<instance>.env` directly — which is also what
sigmond does when it seeds the instance.

## Validating your config

```bash
meteor-scatter validate --json | jq
```

`ok` is false when any issue has `severity: "fail"`.

**Fails:** no `[[radiod]]` blocks; a block with no `status`; a `status`
still set to the `<configure-via-config-init>` placeholder; an SSRC
collision — two entries sharing `(freq, preset, sample_rate, encoding)`,
which ka9q-python would silently collapse to one channel.

**Warns:** empty `station.callsign`; empty `station.grid_square`; no
MSK144 frequencies configured; an unresolvable decoder override.
