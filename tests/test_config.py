"""Tests for meteor_scatter.config helpers.

Covers the Phase A plumbing for multi-source meteor-scatter:
  * ``derive_source_key`` — canonical ``radiod:<status_address>`` form
    matching wspr-recorder's ``SourceConfig.key`` and
    ``sigmond.sources.SourceKey``.
  * ``ensure_sources`` — synthesise the per-source descriptor list
    from ``[[radiod]]`` blocks.  Used by future multi-rx daemon
    bootstrap; today each daemon still serves one radiod.
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from meteor_scatter.config import (
    DEFAULT_CONFIG_PATH,
    PER_INSTANCE_CONFIG_DIR,
    MSK144_CADENCE_SEC,
    derive_source_key,
    ensure_sources,
    extract_reporter_id,
    get_mode_params,
    get_msqp,
    get_noise_cal_dbfs,
    get_scale_db,
    resolve_config_path,
    resolve_radiod_status,
)


class TestModeParams(unittest.TestCase):
    """tr_period_sec (jt9 -p + slot cadence) is config-driven, default 30 s
    to match a stock WSJT-X MSK144 install."""

    def test_tr_period_defaults_to_the_wsjtx_guides_15(self):
        params = get_mode_params({"msk144": {"freqs_hz": [28145000]}}, "msk144")
        self.assertEqual(params["tr_period_sec"], 15.0)
        self.assertEqual(MSK144_CADENCE_SEC, 15.0)

    def test_tr_period_override(self):
        block = {"msk144": {"freqs_hz": [144360000], "tr_period_sec": 15}}
        self.assertEqual(get_mode_params(block, "msk144")["tr_period_sec"], 15.0)


class TestCapture(unittest.TestCase):
    """[radiod.msk144] capture = "usb" | "iq"; "usb" is today's path."""

    def test_capture_default_usb(self):
        params = get_mode_params({"msk144": {"freqs_hz": [28145000]}}, "msk144")
        self.assertEqual(params["capture"], "usb")
        self.assertEqual(params["preset"], "usb")

    def test_capture_iq(self):
        block = {"msk144": {"freqs_hz": [28145000], "capture": "iq"}}
        self.assertEqual(get_mode_params(block, "msk144")["capture"], "iq")

    def test_capture_is_validated(self):
        for bad in ("IQ", "lsb", "", 1, None, True):
            block = {"msk144": {"freqs_hz": [28145000], "capture": bad}}
            with self.assertRaises(ValueError, msg=repr(bad)):
                get_mode_params(block, "msk144")


class TestDeriveSourceKey(unittest.TestCase):

    def test_from_status_field(self):
        block = {"status": "bee1-status.local"}
        self.assertEqual(derive_source_key(block), "radiod:bee1-status.local")

    def test_missing_status_raises(self):
        block = {}  # post-cutover: no `status` = invalid block
        with self.assertRaises(ValueError):
            derive_source_key(block)


class TestEnsureSources(unittest.TestCase):

    def test_single_radiod_dict_form(self):
        """TOML's ``[radiod]`` (single dict) is accepted alongside
        ``[[radiod]]`` (list of dicts)."""
        config = {
            "radiod": {"status": "rx888.local"},
        }
        sources = ensure_sources(config)
        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0]["key"], "radiod:rx888.local")
        self.assertEqual(sources[0]["radiod_id"], "rx888.local")
        self.assertEqual(sources[0]["status_address"], "rx888.local")
        # The original block is preserved so per-source freq lookups
        # (get_freqs, get_mode_params) keep working unchanged.
        self.assertIs(sources[0]["radiod_block"], config["radiod"])

    def test_multiple_radiod_blocks(self):
        config = {
            "radiod": [
                {"status": "local-status.local"},
                {"status": "bee1-status.local"},
                {"status": "bee2-status.local"},
            ],
        }
        sources = ensure_sources(config)
        keys = [s["key"] for s in sources]
        self.assertEqual(keys, [
            "radiod:local-status.local",
            "radiod:bee1-status.local",
            "radiod:bee2-status.local",
        ])

    def test_unresolvable_block_skipped_not_raised(self):
        """A block missing the `status` field is silently skipped —
        callers should rely on ``resolve_radiod_block`` to surface
        that as a hard error when the block is actually selected."""
        config = {
            "radiod": [
                {"status": "good.local"},
                {},                          # no status
            ],
        }
        sources = ensure_sources(config)
        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0]["radiod_id"], "good.local")

    def test_empty_config(self):
        self.assertEqual(ensure_sources({}), [])
        self.assertEqual(ensure_sources({"radiod": []}), [])


class TestResolveRadiodStatusContract(unittest.TestCase):
    """derive_source_key must call resolve_radiod_status so the
    canonical `status` field is the single source of truth.  Anchored
    here in case someone "optimises" derive_source_key to read the
    field directly later."""

    def test_status_matches_resolver(self):
        block = {"status": "anchored.local"}
        self.assertEqual(
            derive_source_key(block),
            f"radiod:{resolve_radiod_status(block)}",
        )


class TestResolveConfigPath(unittest.TestCase):
    """Per-instance config resolution per sigmond MULTI-INSTANCE-ARCHITECTURE.md §4."""

    def setUp(self):
        self._old_env = os.environ.get("METEOR_SCATTER_CONFIG")
        os.environ.pop("METEOR_SCATTER_CONFIG", None)

    def tearDown(self):
        if self._old_env is None:
            os.environ.pop("METEOR_SCATTER_CONFIG", None)
        else:
            os.environ["METEOR_SCATTER_CONFIG"] = self._old_env

    def test_explicit_path_wins(self):
        explicit = Path("/tmp/some-config.toml")
        result = resolve_config_path(instance="AC0G-B1", explicit_path=explicit)
        self.assertEqual(result, explicit)

    def test_env_var_wins_over_instance(self):
        os.environ["METEOR_SCATTER_CONFIG"] = "/tmp/from-env.toml"
        result = resolve_config_path(instance="AC0G-B1")
        self.assertEqual(result, Path("/tmp/from-env.toml"))

    def test_per_instance_when_file_exists(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            instance_file = Path(tmp) / "AC0G-B1.toml"
            instance_file.write_text("[instance]\nreporter_id = 'AC0G-B1'\n")
            # Monkey-patch PER_INSTANCE_CONFIG_DIR for the test
            from meteor_scatter import config as cfg_mod
            old = cfg_mod.PER_INSTANCE_CONFIG_DIR
            cfg_mod.PER_INSTANCE_CONFIG_DIR = Path(tmp)
            try:
                result = resolve_config_path(instance="AC0G-B1")
                self.assertEqual(result, instance_file)
            finally:
                cfg_mod.PER_INSTANCE_CONFIG_DIR = old

    def test_deprecation_warning_when_instance_file_missing(self):
        import warnings
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            result = resolve_config_path(instance="NEVER-EXISTS-XYZ")
        self.assertEqual(result, DEFAULT_CONFIG_PATH)
        self.assertTrue(
            any(issubclass(w.category, DeprecationWarning) for w in caught),
            f"expected DeprecationWarning, got {[w.category for w in caught]}",
        )

    def test_silent_fallback_when_no_instance(self):
        import warnings
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            result = resolve_config_path()
        self.assertEqual(result, DEFAULT_CONFIG_PATH)
        self.assertFalse(
            any(issubclass(w.category, DeprecationWarning) for w in caught),
            "no instance arg = pre-instance world; should not warn",
        )


class TestExtractReporterId(unittest.TestCase):

    def test_present(self):
        self.assertEqual(
            extract_reporter_id({"instance": {"reporter_id": "AC0G-B1"}}),
            "AC0G-B1",
        )

    def test_missing_block(self):
        self.assertIsNone(extract_reporter_id({"paths": {}}))

    def test_block_without_key(self):
        self.assertIsNone(extract_reporter_id({"instance": {"antenna": "loop"}}))

    def test_empty_string(self):
        self.assertIsNone(extract_reporter_id({"instance": {"reporter_id": ""}}))

    def test_non_string(self):
        self.assertIsNone(extract_reporter_id({"instance": {"reporter_id": 42}}))


class MsqpConfigTests(unittest.TestCase):
    def test_defaults(self):
        m = get_msqp({})
        self.assertEqual((m["archive_max_days"], m["archive_max_gb"]), (90, 2.0))
        self.assertEqual(m["operator"], "")
        self.assertEqual(m["zenodo_url"], "https://zenodo.org")

    def test_zenodo_token_path_default(self):
        self.assertEqual(get_msqp({})["zenodo_token_path"],
                         "/etc/meteor-scatter/zenodo-token")
        with self.assertRaises(ValueError):
            get_msqp({"msqp": {"zenodo_token_path": ""}})

    def test_rejects_wrong_string_types(self):
        for key in ("operator", "contact_email", "antenna", "comments",
                    "zenodo_url", "zenodo_community", "zenodo_token_path"):
            with self.assertRaises(ValueError, msg=key):
                get_msqp({"msqp": {key: 5}})
        with self.assertRaises(ValueError):
            get_msqp({"msqp": {"archive_dir": ""}})
        with self.assertRaises(ValueError):
            get_msqp({"msqp": {"archive_dir": 3}})

    def test_rejects_negative_cap(self):
        with self.assertRaises(ValueError):
            get_msqp({"msqp": {"archive_max_days": -1}})

    def test_exclude_calls_default_empty_and_normalised(self):
        self.assertEqual(get_msqp({})["exclude_calls"], [])
        self.assertEqual(get_msqp({})["exclude_reason"], "")
        m = get_msqp({"msqp": {"exclude_calls": [" ke0op", "KE0OP", "W9/KE0OP"]}})
        self.assertEqual(m["exclude_calls"], ["KE0OP", "W9/KE0OP"])

    def test_exclude_calls_rejects_what_is_not_a_list_of_callsigns(self):
        for bad in ("KE0OP", ["KE0 OP"], [""], [5], ["EXCLUDE"], ["12345"], ["KE0OP;"]):
            with self.assertRaises(ValueError, msg=repr(bad)):
                get_msqp({"msqp": {"exclude_calls": bad}})
        with self.assertRaises(ValueError):
            get_msqp({"msqp": {"exclude_reason": ["ground wave"]}})

    def test_scale_lookup_by_frequency(self):
        blk = {"msk144": {"freqs_hz": [28145000, 50260000],
                          "scale_db": {"28145000": 31.5},
                          "noise_cal_dbfs": {"28145000": -81.5}}}
        self.assertEqual(get_scale_db(blk, 28145000), 31.5)
        self.assertIsNone(get_scale_db(blk, 50260000))
        self.assertEqual(get_noise_cal_dbfs(blk, 28145000), -81.5)


class KeepWavRetirementTests(unittest.TestCase):
    def _load(self, body):
        import tempfile
        from meteor_scatter.config import load_config
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "c.toml"
            p.write_text(body)
            return load_config(p)

    def test_warns_once_and_keeps_key(self):
        with self.assertLogs("meteor_scatter.config", level="WARNING") as cm:
            cfg = self._load("[paths]\nkeep_wav = true\n")
        self.assertEqual(len(cm.output), 1)
        self.assertIn("paths.keep_wav retired", cm.output[0])
        self.assertTrue(cfg["paths"]["keep_wav"])

    def test_no_warning_without_key(self):
        with self.assertNoLogs("meteor_scatter.config", level="WARNING"):
            cfg = self._load("[paths]\n")
        self.assertNotIn("keep_wav", cfg["paths"])


class TestIqSampleRate(unittest.TestCase):
    def test_iq_needs_12000(self):
        from meteor_scatter.config import first_mode_error
        block = {"msk144": {"freqs_hz": [28145000], "capture": "iq", "sample_rate": 48000}}
        with self.assertRaises(ValueError) as cm:
            get_mode_params(block, "msk144")
        self.assertIn("12000", str(cm.exception))
        self.assertIn("48000", str(cm.exception))
        self.assertIn("sample_rate", first_mode_error([block]))

    def test_iq_at_12000_and_usb_at_anything_pass(self):
        from meteor_scatter.config import first_mode_error
        ok = {"msk144": {"freqs_hz": [28145000], "capture": "iq", "sample_rate": 12000}}
        usb = {"msk144": {"freqs_hz": [28145000], "sample_rate": 48000}}
        self.assertEqual(get_mode_params(ok, "msk144")["sample_rate"], 12000)
        self.assertIsNone(first_mode_error([ok, usb]))

    def test_first_mode_error_names_a_bad_capture(self):
        from meteor_scatter.config import first_mode_error
        self.assertIn("capture", first_mode_error([{"msk144": {"capture": "lsb"}}]))


class DaemonRefusesBadModeConfigTests(unittest.TestCase):
    """cli._handle_daemon exits EX_CONFIG 78 (no systemd restart loop) on a config the daemon
    cannot run with, before it builds a recorder."""

    def _run(self, msk144_toml):
        import argparse
        import tempfile
        from unittest import mock
        from meteor_scatter import cli
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "c.toml"
            cfg.write_text('[[radiod]]\nstatus = "rx.local"\n[radiod.msk144]\n'
                           'freqs_hz = [50260000]\n' + msk144_toml)
            args = argparse.Namespace(instance=None, config=str(cfg), radiod_id=None)
            with mock.patch("meteor_scatter.core.recorder.MeteorScatterRecorder") as rec, \
                    mock.patch.object(cli, "_install_sighup_handler"):
                try:
                    cli._handle_daemon(args)
                    code = None
                except SystemExit as e:
                    code = e.code
            return code, rec

    def test_iq_at_the_wrong_rate_exits_78_with_a_clear_message(self):
        with self.assertLogs("meteor_scatter.daemon", "ERROR") as cm:
            code, rec = self._run('capture = "iq"\nsample_rate = 48000\n')
        self.assertEqual(code, 78)
        rec.assert_not_called()
        msg = cm.output[0]
        self.assertIn("sample_rate", msg)
        self.assertIn("12000", msg)
        self.assertIn("EX_CONFIG 78", msg)

    def test_bad_capture_exits_78(self):
        with self.assertLogs("meteor_scatter.daemon", "ERROR"):
            code, rec = self._run('capture = "lsb"\n')
        self.assertEqual(code, 78)
        rec.assert_not_called()

    def test_good_iq_config_starts_the_recorder(self):
        code, rec = self._run('capture = "iq"\nsample_rate = 12000\n')
        self.assertIsNone(code)
        rec.assert_called_once()


if __name__ == "__main__":
    unittest.main()


class UnitEnvironmentTests(unittest.TestCase):
    """STATION_REPORTER_ID from the files the systemd unit loads, when the variable is absent
    (sudo's env_reset drops it).  The daemon and `msqp package` share this rule."""

    def setUp(self):
        import tempfile
        from unittest import mock
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.coord = root / "coordination.env"
        self.envdir = root / "env"
        self.envdir.mkdir()
        self.patches = [mock.patch("meteor_scatter.config.COORDINATION_ENV", self.coord),
                        mock.patch("meteor_scatter.config.INSTANCE_ENV_DIR", self.envdir),
                        mock.patch.dict(os.environ, {}, clear=False)]
        for p in self.patches:
            p.start()
        os.environ.pop("STATION_REPORTER_ID", None)

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def test_parse_like_systemd(self):
        from meteor_scatter.config import parse_env_file
        self.coord.write_text('# comment\n; also a comment\n\nSTATION_REPORTER_ID="AC0G/B4"\n'
                              "OTHER='x y'\nnot a pair\n  SPACED = v \n")
        self.assertEqual(parse_env_file(self.coord),
                         {"STATION_REPORTER_ID": "AC0G/B4", "OTHER": "x y", "SPACED": "v"})

    def test_unit_files_in_unit_order(self):
        from meteor_scatter.config import unit_environment_files
        # The unit is named by the instance key (AC0G-B4): %i is AC0G-B4 and
        # systemd's %I turns its dash into a slash (rob, 2026-11-11).
        self.assertEqual(unit_environment_files("AC0G\\x3dB4"),
                         [self.coord, self.envdir / "AC0G-B4.env",
                          self.envdir / "AC0G" / "B4.env"])
        self.assertEqual(unit_environment_files("AC0G/B4"),
                         unit_environment_files("AC0G=B4"))
        # %I turns a dash into a slash, as systemd does
        self.assertEqual(unit_environment_files("bee1-rx888")[1:],
                         [self.envdir / "bee1-rx888.env", self.envdir / "bee1" / "rx888.env"])

    def test_variable_absent_files_present(self):
        from meteor_scatter.config import resolve_reporter_id
        self.coord.write_text('STATION_REPORTER_ID="AC0G/B4"\n')
        self.assertEqual(resolve_reporter_id({}, instance="AC0G=B4"),
                         ("AC0G/B4", str(self.coord)))

    def test_later_file_overrides(self):
        from meteor_scatter.config import resolve_reporter_id
        self.coord.write_text("STATION_REPORTER_ID=AC0G/B4\n")
        (self.envdir / "AC0G-ND.env").write_text("STATION_REPORTER_ID=AC0G/ND\n")
        rid, src = resolve_reporter_id({}, instance="AC0G=ND")
        self.assertEqual(rid, "AC0G/ND")
        self.assertTrue(src.endswith("AC0G-ND.env"))

    def test_variable_in_the_environment_wins_and_files_are_not_read(self):
        from meteor_scatter.config import resolve_reporter_id
        self.coord.write_text("STATION_REPORTER_ID=AC0G/B4\n")
        os.environ["STATION_REPORTER_ID"] = "AC0G/XX"
        self.assertEqual(resolve_reporter_id({}, instance="AC0G=B4"),
                         ("AC0G/XX", "environment"))

    def test_empty_variable_in_the_environment_reads_as_none(self):
        from meteor_scatter.config import resolve_reporter_id
        self.coord.write_text("STATION_REPORTER_ID=AC0G/B4\n")
        os.environ["STATION_REPORTER_ID"] = ""
        self.assertEqual(resolve_reporter_id({}, instance="AC0G=B4"), (None, None))

    def test_config_instance_block_wins(self):
        from meteor_scatter.config import resolve_reporter_id
        self.coord.write_text("STATION_REPORTER_ID=AC0G/B4\n")
        self.assertEqual(resolve_reporter_id({"instance": {"reporter_id": "AC0G/Q"}},
                                             instance="AC0G=B4"), ("AC0G/Q", "config"))

    def test_nothing_anywhere(self):
        from meteor_scatter.config import resolve_reporter_id
        self.assertEqual(resolve_reporter_id({}, instance="AC0G=B4"), (None, None))


class VariantTests(unittest.TestCase):
    """[instance] variant = "f32": its own spool, log and archive; I/Q capture."""

    def _load(self, body):
        import tempfile
        from meteor_scatter.config import load_config
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "c.toml"
            p.write_text(body)
            return load_config(p)

    BASE = ('[instance]\nreporter_id = "AC0G/ND"\n{v}\n'
            '[paths]\nspool_dir = "/var/lib/meteor-scatter"\n'
            'log_dir = "/var/log/meteor-scatter"\n'
            '[[radiod]]\nstatus = "nd-status.local"\n'
            '[radiod.msk144]\nfreqs_hz = [28145000]\nencoding = "s16be"\n')

    def test_f32_moves_paths_and_captures_iq(self):
        from meteor_scatter.config import get_msqp
        cfg = self._load(self.BASE.format(v='variant = "F32"'))
        self.assertEqual(cfg["paths"]["spool_dir"], "/var/lib/meteor-scatter/f32")
        self.assertEqual(cfg["paths"]["log_dir"], "/var/log/meteor-scatter/f32")
        msqp = get_msqp(cfg)
        self.assertEqual(msqp["archive_dir"], "/var/lib/meteor-scatter/archive-f32")
        self.assertEqual(msqp["archive_max_gb"], 20.0)
        self.assertEqual(msqp["archive_dtype"], "complex64")
        self.assertEqual(get_mode_params(cfg["radiod"][0], "msk144")["capture"], "iq")

    def test_hand_made_f32_paths_stay(self):
        # ND's and B2's F32 configs (11-29) predate variants and name f32 paths.
        body = self.BASE.format(v='variant = "f32"').replace(
            '"/var/lib/meteor-scatter"', '"/var/lib/meteor-scatter/f32"') + (
            '[msqp]\narchive_dir = "/var/lib/meteor-scatter/archive-f32"\n'
            'archive_max_gb = 30\n')
        cfg = self._load(body)
        self.assertEqual(cfg["paths"]["spool_dir"], "/var/lib/meteor-scatter/f32")
        self.assertEqual(cfg["msqp"]["archive_dir"], "/var/lib/meteor-scatter/archive-f32")
        self.assertEqual(cfg["msqp"]["archive_max_gb"], 30)

    def test_no_variant_changes_nothing(self):
        cfg = self._load(self.BASE.format(v=""))
        self.assertEqual(cfg["paths"]["spool_dir"], "/var/lib/meteor-scatter")
        self.assertNotIn("capture", cfg["radiod"][0]["msk144"])
        self.assertNotIn("msqp", cfg)

    def test_unknown_variant_refused(self):
        with self.assertRaises(ValueError) as cm:
            self._load(self.BASE.format(v='variant = "f64"'))
        self.assertIn("instance.variant", str(cm.exception))
