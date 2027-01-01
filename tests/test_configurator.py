"""Tests for `meteor-scatter config init|edit` (CONTRACT-v0.5 §14)."""

from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = str(REPO_ROOT / "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from meteor_scatter import configurator


def _ns(**kwargs):
    base = dict(non_interactive=True, reconfig=False,
                config=None, radiod_id=None)
    base.update(kwargs)
    return SimpleNamespace(**base)


class FieldSubstitutionTests(unittest.TestCase):
    """Line-oriented [station] / [[radiod]] field replacement."""

    def test_station_field_replace(self):
        body = (
            '[station]\n'
            'callsign    = "OLD"\n'
            'grid_square = "AA00aa"\n'
            '\n'
            '[paths]\n'
            'callsign    = "PATHS_NOT_TOUCHED"\n'  # different section
        )
        out = configurator._replace_station_field(body, 'callsign', 'AC0G')
        self.assertIn('callsign    = "AC0G"', out)
        self.assertIn('callsign    = "PATHS_NOT_TOUCHED"', out)

    def test_radiod_field_replace_first_block_only(self):
        body = (
            '[[radiod]]\n'
            'id            = "old1"\n'
            'radiod_status = "old1.local"\n'
            '\n'
            '[radiod.msk144]\n'
            'sample_rate = 12000\n'
            '\n'
            '[[radiod]]\n'
            'id            = "old2"\n'
            'radiod_status = "old2.local"\n'
        )
        out = configurator._replace_radiod_field(body, 0, 'id', 'NEW1')
        self.assertIn('id            = "NEW1"', out)
        self.assertIn('id            = "old2"', out)

    def test_radiod_field_replace_second_block(self):
        body = (
            '[[radiod]]\n'
            'id            = "first"\n'
            '\n'
            '[[radiod]]\n'
            'id            = "second"\n'
        )
        out = configurator._replace_radiod_field(body, 1, 'id', 'NEW')
        self.assertIn('id            = "first"', out)
        self.assertIn('id            = "NEW"', out)
        self.assertNotIn('id            = "second"', out)

    def test_radiod_subtable_does_not_terminate_block(self):
        body = (
            '[[radiod]]\n'
            'id            = "x"\n'
            '\n'
            '[radiod.msk144]\n'
            'sample_rate = 12000\n'
            '\n'
            'radiod_status = "x.local"\n'  # Still in the [[radiod]] block scope.
        )
        # The radiod_status under [radiod.msk144] is also a candidate, but our
        # implementation considers anything before the next [[radiod]] or
        # other top-level section as part of the block — that's fine for
        # the simple template shape we ship.
        out = configurator._replace_radiod_field(body, 0, 'radiod_status',
                                                 'NEW.local')
        self.assertIn('radiod_status = "NEW.local"', out)


class ReporterDefaultTests(unittest.TestCase):
    """CONTRACT-v0.5 §14.6: reporter naming convention for meteor-scatter."""

    def _clear(self):
        for k in ('SIGMOND_RADIOD_COUNT', 'SIGMOND_RADIOD_INDEX'):
            os.environ.pop(k, None)

    def test_single_radiod_uses_bare_call(self):
        with mock.patch.dict(os.environ, {'SIGMOND_RADIOD_COUNT': '1'},
                             clear=False):
            self.assertEqual(
                configurator._default_reporter_callsign('AC0G'), 'AC0G')

    def test_count_unset_treated_as_single(self):
        self._clear()
        self.assertEqual(
            configurator._default_reporter_callsign('AC0G'), 'AC0G')

    def test_multi_radiod_appends_slash_b_index(self):
        with mock.patch.dict(os.environ, {
            'SIGMOND_RADIOD_COUNT': '3',
            'SIGMOND_RADIOD_INDEX': '2',
        }, clear=False):
            self.assertEqual(
                configurator._default_reporter_callsign('AC0G'), 'AC0G/B2')

    def test_multi_radiod_falls_back_to_b1_when_no_index(self):
        with mock.patch.dict(os.environ, {'SIGMOND_RADIOD_COUNT': '2'},
                             clear=False):
            os.environ.pop('SIGMOND_RADIOD_INDEX', None)
            self.assertEqual(
                configurator._default_reporter_callsign('AC0G'), 'AC0G/B1')

    def test_single_radiod_uses_the_reporter_id(self):
        # Found in psk-recorder at K9TRV-2, 2026-12-31: config init wrote
        # K9TRV, the station's call.
        for rid, want in (('K9TRV-2', 'K9TRV-2'), ('AC0G=B4', 'AC0G/B4'),
                          ('', 'K9TRV')):
            with mock.patch.dict(os.environ, {
                    'SIGMOND_RADIOD_COUNT': '1', 'STATION_REPORTER_ID': rid}):
                self.assertEqual(
                    configurator._default_reporter_callsign('K9TRV'), want)

    def test_multi_radiod_keeps_the_index_form(self):
        with mock.patch.dict(os.environ, {
                'SIGMOND_RADIOD_COUNT': '2', 'SIGMOND_RADIOD_INDEX': '2',
                'STATION_REPORTER_ID': 'AC0G-9'}):
            self.assertEqual(
                configurator._default_reporter_callsign('AC0G'), 'AC0G/B2')

    def test_init_writes_the_reporter_id(self):
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / 'cfg.toml'
            with mock.patch.dict(os.environ, {
                    'STATION_CALL': 'K9TRV', 'STATION_REPORTER_ID': 'K9TRV-2',
                    'STATION_GRID': 'EN82bi', 'SIGMOND_RADIOD_COUNT': '1',
                    'SIGMOND_RADIOD_STATUS': 'r-status.local'}):
                self.assertEqual(configurator.cmd_config_init(
                    _ns(config=target, non_interactive=True)), 0)
            self.assertIn('callsign    = "K9TRV-2"', target.read_text())

    def test_empty_call_yields_empty(self):
        self.assertEqual(configurator._default_reporter_callsign(''), '')


class InitCommandTests(unittest.TestCase):
    def test_writes_template_with_env_defaults_single_radiod(self):
        # Single radiod → bare callsign in [station].callsign.
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / 'cfg.toml'
            args = _ns(config=target, non_interactive=True)
            with mock.patch.dict(os.environ, {
                'STATION_CALL':           'AC0G',
                'STATION_GRID':           'EM38',
                'SIGMOND_INSTANCE':       'bee1-rx888',
                'SIGMOND_RADIOD_STATUS':  'bee1-status.local',
                'SIGMOND_RADIOD_COUNT':   '1',
            }, clear=False):
                os.environ.pop('SIGMOND_RADIOD_INDEX', None)
                rc = configurator.cmd_config_init(args)

            self.assertEqual(rc, 0)
            text = target.read_text()
            self.assertIn('callsign    = "AC0G"', text)
            self.assertIn('grid_square = "EM38"', text)
            # RADIOD-IDENTIFICATION.md §3.1: template's canonical field
            # is `status` (the multicast mDNS name).  The legacy `id`
            # line is a commented example only.
            self.assertIn('status = "bee1-status.local"', text)
            self.assertNotIn('status = "<configure-via-config-init>"', text)

    def test_writes_template_with_env_defaults_multi_radiod(self):
        # COUNT > 1 → callsign defaults to AC0G/B<index>.
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / 'cfg.toml'
            args = _ns(config=target, non_interactive=True)
            with mock.patch.dict(os.environ, {
                'STATION_CALL':           'AC0G',
                'STATION_GRID':           'EM38',
                'SIGMOND_INSTANCE':       'radiod-1',
                'SIGMOND_RADIOD_STATUS':  'r1-status.local',
                'SIGMOND_RADIOD_COUNT':   '3',
                'SIGMOND_RADIOD_INDEX':   '2',
            }, clear=False):
                rc = configurator.cmd_config_init(args)
            self.assertEqual(rc, 0)
            text = target.read_text()
            self.assertIn('callsign    = "AC0G/B2"', text)

    def test_refuses_to_overwrite_without_reconfig(self):
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / 'cfg.toml'
            target.write_text('[station]\ncallsign = "EXISTING"\n')
            args = _ns(config=target, non_interactive=True)
            rc = configurator.cmd_config_init(args)

            self.assertEqual(rc, 1)
            self.assertEqual(target.read_text(),
                             '[station]\ncallsign = "EXISTING"\n')

    def test_reconfig_overwrites(self):
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / 'cfg.toml'
            target.write_text('[station]\ncallsign = "OLD"\n')
            args = _ns(config=target, non_interactive=True, reconfig=True)
            with mock.patch.dict(os.environ,
                                 {'STATION_CALL': 'AC0G'}, clear=False):
                rc = configurator.cmd_config_init(args)
            self.assertEqual(rc, 0)
            self.assertIn('callsign    = "AC0G"', target.read_text())

    def test_uses_safe_defaults_when_env_unset(self):
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / 'cfg.toml'
            args = _ns(config=target, non_interactive=True)
            cleared = {k: '' for k in (
                'STATION_CALL', 'STATION_GRID',
                'SIGMOND_INSTANCE', 'SIGMOND_RADIOD_STATUS',
            )}
            with mock.patch.dict(os.environ, cleared, clear=False):
                # mock.patch.dict with empty strings still leaves keys present;
                # delete them so the configurator's `os.environ.get` returns ''.
                for k in cleared:
                    os.environ.pop(k, None)
                rc = configurator.cmd_config_init(args)
            self.assertEqual(rc, 0)
            text = target.read_text()
            # Template values get used as the safe fallback.  Phase 6:
            # the canonical `status` field is the only radiod
            # identifier — `id` no longer appears in the template.
            self.assertIn('callsign    = "YOURCALL"', text)
            self.assertIn('status = "my-rx888-status.local"', text)


class EditCommandTests(unittest.TestCase):
    def _initial_config(self) -> str:
        return (
            '[station]\n'
            'callsign    = "OLDCALL"\n'
            'grid_square = "AA00aa"\n'
            '\n'
            '[[radiod]]\n'
            'id            = "old-id"\n'
            'radiod_status = "old.local"\n'
            '\n'
            '[radiod.msk144]\n'
            'sample_rate = 12000\n'
        )

    def test_non_interactive_displays_only(self):
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / 'cfg.toml'
            initial = self._initial_config()
            target.write_text(initial)
            args = _ns(config=target, non_interactive=True)
            rc = configurator.cmd_config_edit(args)
            self.assertEqual(rc, 0)
            # File untouched.
            self.assertEqual(target.read_text(), initial)

    def test_errors_when_target_absent(self):
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / 'absent.toml'
            args = _ns(config=target, non_interactive=True)
            rc = configurator.cmd_config_edit(args)
            self.assertEqual(rc, 1)

    def test_radiod_id_arg_focuses_correct_block(self):
        body = (
            '[station]\ncallsign = "X"\ngrid_square = "Y"\n'
            '\n[[radiod]]\nid            = "first"\n'
            'radiod_status = "f.local"\n'
            '\n[[radiod]]\nid            = "second"\n'
            'radiod_status = "s.local"\n'
        )
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / 'cfg.toml'
            target.write_text(body)
            args = _ns(config=target, non_interactive=True,
                       radiod_id='second')
            # Just confirm dispatch finds the right block (returns 0).
            rc = configurator.cmd_config_edit(args)
            self.assertEqual(rc, 0)


class DiscoveryFlowTests(unittest.TestCase):
    """RADIOD-IDENTIFICATION.md §4 — ka9q-python discovery-driven init."""

    def test_single_radiod_used_when_env_empty(self):
        """Non-interactive: env empty but exactly one radiod discoverable
        → use its `hostname` (mDNS multicast name)."""
        _clear_env('SIGMOND_RADIOD_STATUS')
        with mock.patch.object(
                configurator, '_discover_radiods',
                return_value=[{
                    "name": "radiod@bee1",
                    "hostname": "bee1-status.local",
                    "address": "239.205.73.40",
                    "port": 5006,
                }]):
            with mock.patch.dict(os.environ, {'SIGMOND_INSTANCE': 'bee1-rx888'},
                                 clear=False):
                args = _ns(non_interactive=True)
                values = configurator._collect_init_values(args)
        self.assertEqual(values['radiod_status'], 'bee1-status.local')

    def test_zero_radiods_falls_back_to_placeholder(self):
        """Non-interactive + env empty + no discovery → placeholder shape."""
        _clear_env('SIGMOND_RADIOD_STATUS')
        with mock.patch.object(configurator, '_discover_radiods',
                               return_value=[]):
            with mock.patch.dict(os.environ, {'SIGMOND_INSTANCE': 'rx2'},
                                 clear=False):
                args = _ns(non_interactive=True)
                values = configurator._collect_init_values(args)
        self.assertEqual(values['radiod_status'], 'rx2-status.local')

    def test_env_wins_over_discovery(self):
        """Non-interactive + SIGMOND_RADIOD_STATUS set → env wins even
        if discovery returns a different value."""
        with mock.patch.object(
                configurator, '_discover_radiods',
                return_value=[{
                    "name": "other",
                    "hostname": "other.local",
                    "address": "239.0.0.1",
                    "port": 5006,
                }]):
            with mock.patch.dict(os.environ, {
                'SIGMOND_RADIOD_STATUS': 'operator-set.local',
                'SIGMOND_INSTANCE':      'bee1-rx888',
            }, clear=False):
                args = _ns(non_interactive=True)
                values = configurator._collect_init_values(args)
        self.assertEqual(values['radiod_status'], 'operator-set.local')

    def test_derive_label_from_status_strips_suffixes(self):
        from meteor_scatter.configurator import _derive_label_from_status
        self.assertEqual(_derive_label_from_status('bee1-status.local'), 'bee1')
        self.assertEqual(_derive_label_from_status('rx888.local'), 'rx888')
        self.assertEqual(_derive_label_from_status('plain-name'), 'plain-name')
        self.assertEqual(_derive_label_from_status(''), 'default')


class PlaceholderInstanceTests(unittest.TestCase):
    """The template placeholder must never become a systemd unit.

    On a greenfield AC0G-B4 (2026-09-23) `config init` ran before any
    radiod was configured, defaulted radiod_id to "my-rx888", and ENABLED
    meteor-scatter@my-rx888.service — nine minutes before the real
    meteor-scatter@AC0G=B4.  It sat dead at every boot and passed
    sigmond/install.sh's `real()` filter, because systemd reported it
    genuinely "enabled".
    """

    def test_placeholder_id_is_never_enabled(self):
        from meteor_scatter import configurator
        calls = []
        with mock.patch.object(configurator.shutil, 'which',
                               return_value='/bin/systemctl'), \
             mock.patch.object(configurator.subprocess, 'run',
                               side_effect=lambda *a, **k: calls.append(a)):
            configurator._enable_instance('my-rx888')
        self.assertEqual(calls, [], "systemctl was invoked for the placeholder")

    def test_a_real_radiod_id_still_enables(self):
        from meteor_scatter import configurator
        calls = []

        class _R:
            returncode = 0
            stdout = stderr = ''

        def _run(*a, **k):
            calls.append(a[0])
            return _R()

        with mock.patch.object(configurator.shutil, 'which',
                               return_value='/bin/systemctl'), \
             mock.patch.object(configurator.subprocess, 'run', _run):
            configurator._enable_instance('AC0G=B4')
        self.assertEqual(len(calls), 1, "a real id must still be enabled")
        self.assertIn('meteor-scatter@AC0G=B4.service', calls[0])

    def test_empty_id_still_short_circuits(self):
        from meteor_scatter import configurator
        calls = []
        with mock.patch.object(configurator.shutil, 'which',
                               return_value='/bin/systemctl'), \
             mock.patch.object(configurator.subprocess, 'run',
                               side_effect=lambda *a, **k: calls.append(a)):
            configurator._enable_instance('')
        self.assertEqual(calls, [])


def _clear_env(*names):
    """Helper: remove env vars (no-op if absent)."""
    for n in names:
        os.environ.pop(n, None)


if __name__ == '__main__':
    unittest.main()


class StrayInstanceTests(unittest.TestCase):
    """HamSCI/meteor-scatter#4 — KE8UQV, 2026-10-04.

    He typed 192.168.0.1 at the radiod prompt; config init enabled
    meteor-scatter@192.168.0.1.service.  Re-running init with 127.0.0.1
    enabled a second instance and left the first enabled and failing, with
    no way back short of systemctl by hand.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.wants = root / "systemd" / "multi-user.target.wants"
        self.wants.mkdir(parents=True)
        self.etc = root / "etc-meteor-scatter"
        (self.etc / "env").mkdir(parents=True)
        p = mock.patch.object(configurator, "SYSTEMD_ETC", str(root / "systemd"))
        p.start(); self.addCleanup(p.stop)

    def _enable(self, inst):
        (self.wants / f"meteor-scatter@{inst}.service").symlink_to("/dev/null")

    # -- the unicast prompt ------------------------------------------------

    def test_unicast_addresses_are_recognised(self):
        self.assertTrue(configurator._is_unicast_ip("192.168.0.1"))
        self.assertTrue(configurator._is_unicast_ip("127.0.0.1"))
        self.assertFalse(configurator._is_unicast_ip("239.1.2.3"))      # multicast
        self.assertFalse(configurator._is_unicast_ip("bee1-status.local"))
        self.assertFalse(configurator._is_unicast_ip(""))

    def test_a_unicast_status_is_questioned_and_replaced_on_no(self):
        answers = iter(["n", "bee1-status.local"])
        with mock.patch.object(configurator, "_prompt", lambda *a, **k: next(answers)):
            got = configurator._confirm_unless_unicast("192.168.0.1")
        self.assertEqual(got, "bee1-status.local")

    def test_a_unicast_status_is_kept_on_an_explicit_yes(self):
        with mock.patch.object(configurator, "_prompt", lambda *a, **k: "y"):
            self.assertEqual(configurator._confirm_unless_unicast("127.0.0.1"), "127.0.0.1")

    def test_an_mdns_status_is_never_questioned(self):
        with mock.patch.object(configurator, "_prompt",
                               side_effect=AssertionError("must not prompt")):
            self.assertEqual(configurator._confirm_unless_unicast("bee1-status.local"),
                             "bee1-status.local")

    # -- retiring the orphan -------------------------------------------------

    def test_only_the_orphan_is_stale(self):
        self._enable("192.168.0.1")          # Robert's stray
        self._enable("127.0.0.1")            # what init just enabled
        self._enable("AC0G\\x3dB4")          # a sigmond per-instance config; the
                                             # link carries systemd's spelling
        (self.etc / "AC0G=B4.toml").write_text("")
        self._enable("bee2")                 # a per-instance env file
        (self.etc / "env" / "bee2.env").write_text("")
        self.assertEqual(configurator._stale_instances("127.0.0.1", self.etc),
                         ["192.168.0.1"])

    def test_a_moved_instance_with_a_key_named_config_is_not_stale(self):
        self._enable("AC0G-B4")
        (self.etc / "AC0G-B4.toml").write_text("")
        self.assertEqual(configurator._stale_instances("127.0.0.1", self.etc), [])

    def test_a_live_instance_is_never_stale_under_any_spelling(self):
        # M2: on AC0G-B4 the link reads meteor-scatter@AC0G\\x3dB4.service and
        # the config AC0G=B4.toml; init offered to disable the live instance.
        self._enable("AC0G\\x3dB4")
        (self.etc / "env" / "AC0G=B4.env").write_text("")
        self.assertEqual(configurator._stale_instances("127.0.0.1", self.etc), [])

    def test_a_stale_reporter_instance_is_named_for_a_person(self):
        # M3: prompts show AC0G/B5; systemctl gets AC0G\\x3dB5.
        self._enable("AC0G\\x3dB5")
        with mock.patch.object(configurator.shutil, "which", return_value="/bin/systemctl"), \
             mock.patch.object(configurator.subprocess, "run",
                               side_effect=AssertionError("must not touch systemd")), \
             mock.patch.object(configurator, "_info") as info:
            configurator._retire_stale_instances("127.0.0.1", self.etc, interactive=False)
        said = " ".join(str(c.args[0]) for c in info.call_args_list)
        self.assertIn("meteor-scatter@AC0G/B5 is enabled", said)
        self.assertIn("sudo systemctl disable --now 'meteor-scatter@AC0G\\x3dB5.service'", said)

    def test_interactive_disable_sends_the_unit_systemd_named(self):
        self._enable("AC0G\\x3dB5")
        calls = []

        class _R:
            returncode = 0
            stdout = stderr = ""

        with mock.patch.object(configurator.shutil, "which", return_value="/bin/systemctl"), \
             mock.patch.object(configurator.subprocess, "run",
                               side_effect=lambda argv, **k: calls.append(argv) or _R()), \
             mock.patch.object(configurator, "_prompt", lambda *a, **k: "y"), \
             mock.patch.object(configurator, "_ok"):
            configurator._retire_stale_instances("127.0.0.1", self.etc, interactive=True)
        self.assertIn(["/bin/systemctl", "disable", "--now",
                       "meteor-scatter@AC0G\\x3dB5.service"], calls)

    def test_env_file_path_takes_any_spelling(self):
        # M4
        for typed in ("AC0G\\x3dB4", "AC0G/B4", "AC0G=B4", "ac0g/b4"):
            with self.subTest(typed=typed):
                # The instance key (rob, 2026-11-11).
                self.assertEqual(configurator._env_file_path(typed),
                                 configurator._ENV_DIR / "AC0G-B4.env")
        self.assertEqual(configurator._env_file_path("bee1-status.local"),
                         configurator._ENV_DIR / "bee1-status.local.env")

    def test_env_file_path_falls_back_to_a_legacy_file_with_a_hint(self):
        env_dir = self.etc / "env"
        (env_dir / "my-rx888.env").write_text("")
        err = io.StringIO()
        with mock.patch.object(configurator, "_ENV_DIR", env_dir), \
             contextlib.redirect_stderr(err):
            got = configurator._env_file_path("my-rx888")
        self.assertEqual(got, env_dir / "my-rx888.env")
        self.assertIn("legacy instance name my-rx888; run: smd admin instance migrate",
                      err.getvalue())
        with mock.patch.object(configurator, "_ENV_DIR", env_dir):
            self.assertEqual(configurator._env_file_path("my-rx999"),
                             env_dir / "MY-RX999.env")

    def test_interactive_init_disables_the_orphan_on_yes(self):
        self._enable("192.168.0.1")
        calls = []

        class _R:
            returncode = 0
            stdout = stderr = ""

        with mock.patch.object(configurator.shutil, "which", return_value="/bin/systemctl"), \
             mock.patch.object(configurator.subprocess, "run",
                               side_effect=lambda argv, **k: calls.append(argv) or _R()), \
             mock.patch.object(configurator, "_prompt", lambda *a, **k: "y"):
            configurator._retire_stale_instances("127.0.0.1", self.etc, interactive=True)
        self.assertIn(["/bin/systemctl", "disable", "--now",
                       "meteor-scatter@192.168.0.1.service"], calls)
        self.assertIn(["/bin/systemctl", "reset-failed",
                       "meteor-scatter@192.168.0.1.service"], calls)

    def test_unattended_init_only_names_the_orphan(self):
        self._enable("192.168.0.1")
        with mock.patch.object(configurator.shutil, "which", return_value="/bin/systemctl"), \
             mock.patch.object(configurator.subprocess, "run",
                               side_effect=AssertionError("must not touch systemd")), \
             mock.patch.object(configurator, "_info") as info:
            configurator._retire_stale_instances("127.0.0.1", self.etc, interactive=False)
        said = " ".join(str(c.args[0]) for c in info.call_args_list)
        self.assertIn("meteor-scatter@192.168.0.1.service", said)
        self.assertIn("disable --now", said)

    def test_config_init_retires_after_enabling(self):
        """The wiring: init hands its new radiod id and the config dir over."""
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / "cfg.toml"
            with mock.patch.dict(os.environ, {"SIGMOND_INSTANCE": "127.0.0.1",
                                              "SIGMOND_RADIOD_STATUS": "127.0.0.1"}), \
                 mock.patch.object(configurator, "_enable_instance"), \
                 mock.patch.object(configurator, "_retire_stale_instances") as retire:
                self.assertEqual(configurator.cmd_config_init(_ns(config=target)), 0)
        retire.assert_called_once_with("127.0.0.1", target.parent, interactive=False)

    def test_interactive_collection_questions_a_unicast_status(self):
        """The wiring: what the operator picks passes through the check."""
        with mock.patch.object(configurator, "_discover_radiods", return_value=[]), \
             mock.patch.object(configurator, "_pick_radiod_status_from_discovery",
                               return_value="192.168.0.1"), \
             mock.patch.object(configurator, "_confirm_unless_unicast",
                               return_value="bee1-status.local") as confirm, \
             mock.patch.object(configurator, "_prompt", lambda label, default, **k: default or "X"):
            vals = configurator._collect_init_values(_ns(non_interactive=False))
        confirm.assert_called_once_with("192.168.0.1")
        self.assertEqual(vals["radiod_status"], "bee1-status.local")
        self.assertEqual(vals["radiod_id"], "bee1")
