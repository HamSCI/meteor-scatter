import argparse
import difflib
import io
import tempfile
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from meteor_scatter.msqp_cli import calibrate_scale, cmd_calibrate
import contextlib, os, signal


class _Hung(BaseException):
    """Not an OSError, so no `except OSError` in the code under test can swallow it."""


@contextlib.contextmanager
def _no_hang(seconds=5):
    """Fail the test, instead of hanging the suite, if the body blocks (e.g. opening a FIFO)."""
    def boom(*_):
        raise _Hung("blocked: an open waited on a FIFO")
    old = signal.signal(signal.SIGALRM, boom)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


class CalibrateTests(unittest.TestCase):
    def test_puts_noise_fifty_db_below_full_scale(self):
        scale, cal = calibrate_scale([-82.0, -81.0, -80.0, -95.0, -60.0, -81.5, -80.5, -81.0, -82.0, -80.0])
        self.assertAlmostEqual(cal, -81.0, places=1)        # median, not mean
        self.assertAlmostEqual(scale, 31.0, places=1)       # -50 - (-81)

    def test_refuses_too_few_slots(self):
        with self.assertRaises(ValueError):
            calibrate_scale([-80.0] * 9)


CONFIG = """\
[station]
callsign = "AC0G"
grid = "EM38"

[paths]
spool_dir = "{spool}"

[[radiod]]
status = "rx.local"

[radiod.msk144]
freqs_hz = [28145000, 50260000]
"""


class CmdCalibrateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.spool = self.root / "spool"
        (self.spool / "rx.local").mkdir(parents=True)
        self.cfg = self.root / "ms.toml"
        self.cfg.write_text(CONFIG.format(spool=self.spool))

    def tearDown(self):
        self.tmp.cleanup()

    NOW = 1797206370.0 + 30 * 20         # just after the last slot _noise writes by default

    def _noise(self, freq, floors, end=None):
        """One line per floor, 30 s apart, the last one 30 s before `end` (default NOW)."""
        end = self.NOW if end is None else end
        n = len(floors)
        lines = [f"{int(end - 30 * (n - i))} {f}" for i, f in enumerate(floors)]
        (self.spool / "rx.local" / f"noise-{freq}.txt").write_text("\n".join(lines) + "\n")

    def _run(self, dry_run=False):
        args = argparse.Namespace(instance="AC0G-B4", config=self.cfg, dry_run=dry_run,
                                  log_level=None)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), \
                mock.patch("meteor_scatter.msqp_cli._now", return_value=self.NOW):
            rc = cmd_calibrate(args)
        return rc, out.getvalue(), err.getvalue()

    def test_uses_only_the_last_ten_minutes(self):
        # 100 old slots at -60 dBFS, then a receiver change: 12 recent slots at -81
        lines = [f"{int(self.NOW - 3600 + 30 * i)} -60.0" for i in range(100)]
        lines += [f"{int(self.NOW - 30 * (12 - i))} -81.0" for i in range(12)]
        (self.spool / "rx.local" / "noise-28145000.txt").write_text("\n".join(lines) + "\n")
        rc, out, err = self._run(dry_run=True)
        self.assertEqual(rc, 0, err)
        self.assertIn("10m: noise -81.0 dBFS → scale_db 31.0", out)
        self.assertIn("12 slots", out)
        self.assertIn("UTC", out)

    def test_stale_log_from_a_stopped_daemon_refuses(self):
        self._noise(28145000, [-81.0] * 40, end=self.NOW - 3600)
        rc, out, err = self._run(dry_run=True)
        self.assertEqual(rc, 2)
        self.assertIn("last 10 minutes", out)
        self.assertIn("have 0", out)

    def test_future_lines_are_ignored(self):
        self._noise(28145000, [-81.0] * 12, end=self.NOW + 7200)
        rc, out, _ = self._run(dry_run=True)
        self.assertEqual(rc, 2)

    def test_fifo_noise_log_does_not_hang(self):
        os.mkfifo(self.spool / "rx.local" / "noise-28145000.txt")
        with _no_hang():
            rc, out, _ = self._run(dry_run=True)
        self.assertEqual(rc, 2)

    def test_damaged_bytes_in_the_log_do_not_crash(self):
        self._noise(28145000, [-81.0] * 12)
        p = self.spool / "rx.local" / "noise-28145000.txt"
        p.write_bytes(b"\xff\xfe junk\n" + p.read_bytes())
        rc, out, err = self._run(dry_run=True)
        self.assertEqual(rc, 0, err)

    def test_writes_both_tables_and_skips_a_thin_band(self):
        self._noise(28145000, [-81.0] * 12)
        self._noise(50260000, [-70.0] * 4)          # too few
        rc, out, err = self._run()
        self.assertEqual(rc, 0, err)
        self.assertIn("10m: noise -81.0 dBFS → scale_db 31.0", out)
        self.assertIn("6m: ", out)
        self.assertIn("need 10 slots", out)
        self.assertIn("restart meteor-scatter@AC0G-B4 to apply; this restarts no radiod", out)
        got = tomllib.loads(self.cfg.read_text())
        m = got["radiod"][0]["msk144"]
        self.assertEqual(m["scale_db"], {"28145000": 31.0})
        self.assertEqual(m["noise_cal_dbfs"], {"28145000": -81.0})
        self.assertEqual(m["freqs_hz"], [28145000, 50260000])
        self.assertEqual(got["station"]["callsign"], "AC0G")

    def test_dry_run_writes_nothing(self):
        self._noise(28145000, [-81.0] * 12)
        before = self.cfg.read_text()
        rc, out, _ = self._run(dry_run=True)
        self.assertEqual(rc, 0)
        self.assertIn("scale_db 31.0", out)
        self.assertEqual(self.cfg.read_text(), before)
        self.assertEqual(list(self.root.glob("*.part")), [])

    def test_exit_two_when_no_band_can_be_calibrated(self):
        rc, out, _ = self._run()
        self.assertEqual(rc, 2)
        self.assertNotIn("restart meteor-scatter", out)
        self.assertNotIn("scale_db", self.cfg.read_text())

    def test_keeps_other_bands_existing_values(self):
        self.cfg.write_text(self.cfg.read_text() +
                            '\n[radiod.msk144.scale_db]\n"50260000" = 12.5\n')
        self._noise(28145000, [-81.0] * 12)
        rc, _, err = self._run()
        self.assertEqual(rc, 0, err)
        m = tomllib.loads(self.cfg.read_text())["radiod"][0]["msk144"]
        self.assertEqual(m["scale_db"], {"28145000": 31.0, "50260000": 12.5})


COMMENTED = """\
# AC0G-B4 meteor-scatter: the operator's notes stay put
[station]
callsign = "AC0G"   # licensee
grid = "EM38"

[paths]
# the daemon's spool
spool_dir = "{spool}"

[[radiod]]
status = "rx.local"   # B4's radiod

# 10 m and 6 m
[radiod.msk144]
sample_rate   = 12000
freqs_hz      = [
  28_145_000,   # 10 m
  50_260_000,   # 6 m
]
# Written by calibration, keyed by frequency in Hz as a string:
[radiod.msk144.scale_db]
"28145000" = 20.0   # set by hand on 10-01
"50260000" = 12.5   # 6 m, left alone

[radiod.msk144.noise_cal_dbfs]
# measured 10-01
"28145000" = -70.0

# Meteor Scatter QSO Party archive
#[msqp]
#archive_max_days  = 90
"""


class CalibrateKeepsCommentsTests(unittest.TestCase):
    """calibrate changes the numbers it writes and no other byte of the file."""

    NOW = CmdCalibrateTests.NOW
    _noise = CmdCalibrateTests._noise
    _run = CmdCalibrateTests._run
    tearDown = CmdCalibrateTests.tearDown

    def setUp(self):
        CmdCalibrateTests.setUp(self)
        self.before = COMMENTED.format(spool=self.spool)
        self.cfg.write_text(self.before)

    def test_changes_only_the_values_it_writes(self):
        self._noise(28145000, [-81.0] * 12)
        rc, _, err = self._run()
        self.assertEqual(rc, 0, err)
        want = (self.before
                .replace('"28145000" = 20.0   # set by hand', '"28145000" = 31.0   # set by hand')
                .replace('"28145000" = -70.0', '"28145000" = -81.0'))
        self.assertNotEqual(want, self.before)
        self.assertEqual(self.cfg.read_text(), want)
        self.assertEqual(list(self.root.glob("*.part")), [])

    def test_adds_a_missing_key_and_keeps_every_line(self):
        self._noise(50260000, [-70.0] * 12)
        rc, _, err = self._run()
        self.assertEqual(rc, 0, err)
        after = self.cfg.read_text()
        want = (self.before
                .replace('"50260000" = 12.5   # 6 m', '"50260000" = 20.0   # 6 m')
                .replace('"28145000" = -70.0\n', '"28145000" = -70.0\n"50260000" = -70.0\n'))
        self.assertEqual(after, want)

    def test_adds_missing_tables_without_touching_a_comment(self):
        bare = self.before.split("# Written by calibration")[0] + \
            "\n# Meteor Scatter QSO Party archive\n#[msqp]\n"
        self.cfg.write_text(bare)
        self._noise(28145000, [-81.0] * 12)
        rc, _, err = self._run()
        self.assertEqual(rc, 0, err)
        after = self.cfg.read_text()
        a, b = bare.splitlines(), after.splitlines()
        ops = difflib.SequenceMatcher(a=a, b=b, autojunk=False).get_opcodes()
        self.assertEqual({op for op, *_ in ops}, {"equal", "insert"})     # nothing lost
        added = [ln for op, _i1, _i2, j1, j2 in ops if op == "insert" for ln in b[j1:j2]]
        self.assertEqual([ln for ln in added if ln],
                         ["[radiod.msk144.scale_db]", '"28145000" = 31.0',
                          "[radiod.msk144.noise_cal_dbfs]", '"28145000" = -81.0'])
        m = tomllib.loads(after)["radiod"][0]["msk144"]
        self.assertEqual(m["scale_db"], {"28145000": 31.0})

    def test_inline_table_falls_back_to_the_rewrite_and_says_so(self):
        self.cfg.write_text(CONFIG.format(spool=self.spool)
                            + 'scale_db = { "50260000" = 12.5 }\n')
        self._noise(28145000, [-81.0] * 12)
        rc, _, err = self._run()
        self.assertEqual(rc, 0, err)
        self.assertIn("drops its comments", err)
        m = tomllib.loads(self.cfg.read_text())["radiod"][0]["msk144"]
        self.assertEqual(m["scale_db"], {"28145000": 31.0, "50260000": 12.5})

    def test_keeps_the_file_mode(self):
        os.chmod(self.cfg, 0o640)
        self._noise(28145000, [-81.0] * 12)
        rc, _, err = self._run()
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.cfg.stat().st_mode & 0o777, 0o640)


import json, zipfile
from datetime import date, datetime, timezone
from meteor_scatter.core.archive import Archive, instance_dirname
from meteor_scatter.msqp_cli import build_package, cmd_package, cmd_suspects, cmd_totals, PackageRefused

CFG = {"operator": "Michael Hauan AC0G", "contact_email": "a@b.c", "antenna": "dipole", "comments": ""}


def _fill(archive, tmp):
    for t, clip in ((1797206370.0, 0), (1797206430.0, 4)):     # 12-13 23:59:30, 12-14 00:00:30
        w = tmp / "w.wav"; w.write_bytes(b"\0" * 64)
        iso = datetime.fromtimestamp(t, timezone.utc).isoformat()
        archive.keep(w, 50260000, t, {"slot_start_utc": iso, "dial_freq_hz": 50260000,
            "clipped_samples": clip, "frontend": {"overloaded": False},
            "decodes": [{"snr": -2, "dt": 0.3, "audio_freq_hz": 1500, "message": "CQ X"}]})


class PackageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.a = Archive(self.root / "archive", 90, 2)
        _fill(self.a, self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_builds_zip_alltxt_description_and_metadata(self):
        r = build_package(self.a, CFG, "AC0G/B4", "EM38ww", date(2026, 12, 13), date(2026, 12, 14),
                          self.root / "msqp", "v1")
        self.assertEqual(r.dir.name, "AC0G-B4 EM38WW 20261213-14 Meteor Scatter QSO Party")
        with zipfile.ZipFile(r.zip_path) as z:
            self.assertEqual(sorted(z.namelist()), [
                "6m/20261213/261213_235930.json", "6m/20261213/261213_235930.wav",
                "6m/20261214/261214_000030.json", "6m/20261214/261214_000030.wav",
                "README.txt", "classification.csv"])
        self.assertEqual(len((r.dir / "ALL.TXT").read_text().splitlines()), 2)
        self.assertTrue((r.dir / "description.md").exists())
        # The AGC note an analyst needs so as not to correct a step twice.
        self.assertIn("Do not correct for a step a second time",
                      (r.dir / "README.txt").read_text())
        self.assertIn("title", json.loads((r.dir / "metadata.json").read_text())["metadata"])
        self.assertEqual(r.clipped, [("6m/20261214/261214_000030.wav", 4)])
        self.assertEqual(r.adc_rail, [])

    def test_range_by_start_day(self):
        r = build_package(self.a, CFG, "AC0G", "EM38ww", date(2026, 12, 13), date(2026, 12, 13),
                          self.root / "msqp", "v1")
        self.assertEqual(r.files, 1)

    def test_refuses_reversed_range_and_writes_nothing(self):
        with self.assertRaises(PackageRefused):
            build_package(self.a, CFG, "AC0G", "EM38ww", date(2026, 12, 14), date(2026, 12, 13),
                          self.root / "msqp", "v1")
        self.assertFalse((self.root / "msqp").exists())

    def test_refuses_empty_range_and_writes_nothing(self):
        with self.assertRaisesRegex(PackageRefused, "no recordings"):
            build_package(self.a, CFG, "AC0G", "EM38ww", date(2026, 8, 1), date(2026, 8, 2),
                          self.root / "msqp", "v1")
        self.assertFalse((self.root / "msqp").exists())

    def test_refuses_missing_operator_field_by_name_and_writes_nothing(self):
        with self.assertRaisesRegex(PackageRefused, "contact_email"):
            build_package(self.a, dict(CFG, contact_email=""), "AC0G", "EM38ww",
                          date(2026, 12, 13), date(2026, 12, 14), self.root / "msqp", "v1")
        self.assertFalse((self.root / "msqp").exists())

    def test_rerun_replaces_files_but_keeps_draft_json(self):
        args = (self.a, CFG, "AC0G", "EM38ww", date(2026, 12, 13), date(2026, 12, 14),
                self.root / "msqp", "v1")
        r = build_package(*args)
        (r.dir / "draft.json").write_text('{"id": 7}')
        (r.dir / "ALL.TXT").write_text("stale")
        r2 = build_package(*args)
        self.assertEqual(r2.dir, r.dir)
        self.assertEqual((r.dir / "draft.json").read_text(), '{"id": 7}')
        self.assertEqual(len((r.dir / "ALL.TXT").read_text().splitlines()), 2)
        with zipfile.ZipFile(r2.zip_path) as z:
            self.assertEqual(len(z.namelist()), 6)   # 2 recordings, README.txt, classification.csv


class PackageHardeningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.a = Archive(self.root / "archive", 90, 2)
        _fill(self.a, self.root)
        self.day13 = self.root / "archive" / "6m" / "20261213"
        self.out = self.root / "msqp"

    def tearDown(self):
        self.tmp.cleanup()

    def _build(self, first=date(2026, 12, 13), last=date(2026, 12, 14)):
        return build_package(self.a, CFG, "AC0G", "EM38ww", first, last, self.out, "v1")

    def test_fifo_in_place_of_a_wav_is_skipped_without_hanging(self):
        wav = self.day13 / "261213_235930.wav"
        wav.unlink(); os.mkfifo(wav)
        with _no_hang():
            r = self._build()
        self.assertEqual(r.files, 1)
        self.assertTrue(any("261213_235930.wav" in n and "not a regular file" in n
                            for n in r.skipped))

    def test_fifo_in_place_of_a_sidecar_is_skipped_without_hanging(self):
        side = self.day13 / "261213_235930.json"
        side.unlink(); os.mkfifo(side)
        with _no_hang():
            r = self._build()
        self.assertEqual(r.files, 1)
        self.assertEqual(len(r.skipped), 1)

    def _status_at(self, after_slot_s, stem="261213_235930", slot=1797206370.0):
        """Say when radiod's status reached the recorder, seconds after the slot's label."""
        side = self.day13 / f"{stem}.json"
        d = json.loads(side.read_text())
        d["channel_reported"] = {"received_at": slot + after_slot_s}
        side.write_text(json.dumps(d))

    def test_label_far_from_the_status_time_is_skipped_and_reported(self):
        # AC0G-ND 2026-12-16: radiod restarted, and one slot cut before the
        # recorder followed was labelled 48 h ahead (261218_160645).
        for off in (-174059.8, 174059.8, -121.0, 121.0):
            with self.subTest(off=off):
                self._status_at(off)
                r = self._build()
                self.assertEqual(r.files, 1)
                self.assertEqual(len(r.skipped), 1)
                self.assertIn("261213_235930.wav", r.skipped[0])
                self.assertIn("time label", r.skipped[0])
                self.assertEqual(len((r.dir / "ALL.TXT").read_text().splitlines()), 1)
                with zipfile.ZipFile(r.zip_path) as z:
                    self.assertFalse([n for n in z.namelist() if "261213_235930" in n])

    def test_label_near_the_status_time_is_kept(self):
        # The range six stations showed over 14,000 recordings: -12.4 to +37.8 s.
        for off in (-12.4, 0.0, 37.8):
            with self.subTest(off=off):
                self._status_at(off)
                self.assertEqual(self._build().files, 2)

    def test_recording_without_a_status_time_is_kept(self):
        side = self.day13 / "261213_235930.json"
        d = json.loads(side.read_text())
        for reported in (None, {}, {"received_at": None}):
            with self.subTest(reported=reported):
                side.write_text(json.dumps({**d, "channel_reported": reported}))
                self.assertEqual(self._build().files, 2)

    def test_corrupt_sidecar_skipped_and_reported(self):
        (self.day13 / "261213_235930.json").write_text("{not json")
        r = self._build()
        self.assertEqual(r.files, 1)
        self.assertEqual(len(r.skipped), 1)
        self.assertIn("261213_235930.wav", r.skipped[0])

    def test_sidecar_missing_a_key_skipped(self):
        side = self.day13 / "261213_235930.json"
        d = json.loads(side.read_text()); del d["decodes"]; side.write_text(json.dumps(d))
        r = self._build()
        self.assertEqual(r.files, 1)
        self.assertIn("decodes", r.skipped[0])

    def test_missing_sidecar_skipped(self):
        (self.day13 / "261213_235930.json").unlink()
        r = self._build()
        self.assertEqual(r.files, 1)
        self.assertIn("missing", r.skipped[0])

    def test_symlinked_wav_outside_archive_skipped_and_never_zipped(self):
        secret = self.root / "secret.bin"
        secret.write_bytes(b"TOPSECRET" * 10)
        wav = self.day13 / "261213_235930.wav"
        wav.unlink(); wav.symlink_to(secret)
        r = self._build()
        self.assertEqual(r.files, 1)
        self.assertRegex(r.skipped[0], "symlink|outside")
        with zipfile.ZipFile(r.zip_path) as z:
            self.assertTrue(all(b"TOPSECRET" not in z.read(n) for n in z.namelist()))

    def test_all_invalid_refuses_and_writes_nothing(self):
        for j in self.root.glob("archive/6m/*/*.json"):
            j.write_text("[]")
        with self.assertRaises(PackageRefused):
            self._build()
        self.assertFalse(self.out.exists())

    def test_good_zip_survives_a_failed_rerun(self):
        r = self._build()
        good = r.zip_path.read_bytes()
        from unittest import mock
        with mock.patch.object(zipfile.ZipFile, "open", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self._build()
        self.assertEqual(r.zip_path.read_bytes(), good)
        self.assertEqual([p.name for p in r.dir.iterdir() if p.name.startswith(".")], [])

    def test_swap_between_passes_never_zips_the_outside_file(self):
        from unittest import mock
        from meteor_scatter import msqp_cli
        secret = self.root / "secret.bin"
        secret.write_bytes(b"TOPSECRET" * 10)
        wav = self.day13 / "261213_235930.wav"
        real, seen = msqp_cli._open_regular, []

        def swapping(path, *a, **kw):
            if Path(path).name == wav.name:
                seen.append(1)
                if len(seen) == 2:                  # the zip pass
                    wav.unlink(); wav.symlink_to(secret)
            return real(path, *a, **kw)
        with mock.patch.object(msqp_cli, "_open_regular", swapping):
            with self.assertRaises(PackageRefused):
                self._build()
        for z in self.out.rglob("*.zip"):
            self.fail("a zip was left behind")
        self.assertEqual([p for p in self.out.rglob("*") if p.is_file()], [])

    def test_day_directory_swapped_at_open_never_reaches_the_zip(self):
        import os
        from unittest import mock
        from meteor_scatter import msqp_cli
        outside = self.root / "outside"; outside.mkdir()
        (outside / "261213_235930.wav").write_bytes(b"TOPSECRET" * 10)
        moved = self.root / "day13-moved"
        real = msqp_cli._open_regular

        def swapping(name, *a, **kw):
            # the attacker shows a symlinked day while the wav opens, the real day otherwise
            want_link = Path(name).name == "261213_235930.wav"
            is_link = self.day13.is_symlink()
            if want_link and not is_link:
                os.rename(self.day13, moved); self.day13.symlink_to(outside)
            elif not want_link and is_link:
                self.day13.unlink(); os.rename(moved, self.day13)
            return real(name, *a, **kw)
        with mock.patch.object(msqp_cli, "_open_regular", swapping):
            try:
                r = self._build()
            except PackageRefused:
                return
        with zipfile.ZipFile(r.zip_path) as z:
            self.assertTrue(all(b"TOPSECRET" not in z.read(n) for n in z.namelist()))

    def test_wav_replaced_by_another_regular_file_between_passes_refused(self):
        import os
        from unittest import mock
        from meteor_scatter import msqp_cli
        wav = self.day13 / "261213_235930.wav"
        real, seen = msqp_cli._open_regular, []

        def swapping(name, *a, **kw):
            if Path(name).name == wav.name:
                seen.append(1)
                if len(seen) == 2:                  # the zip pass
                    other = self.day13 / "new.tmp"
                    other.write_bytes(b"IMPOSTOR" * 10)
                    os.rename(other, wav)           # new inode, still a regular file
            return real(name, *a, **kw)
        with mock.patch.object(msqp_cli, "_open_regular", swapping):
            with self.assertRaisesRegex(PackageRefused, "changed during packaging"):
                self._build()
        self.assertEqual([p for p in self.out.rglob("*") if p.is_file()], [])

    def test_every_line_separator_in_a_message_is_skipped(self):
        side = self.day13 / "261213_235930.json"
        base = json.loads(side.read_text())
        for ch in "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029":
            d = json.loads(json.dumps(base)); d["decodes"][0]["message"] = f"CQ{ch}X"
            side.write_text(json.dumps(d))
            r = self._build()
            self.assertEqual(r.files, 1, repr(ch))
            self.assertIn("line break", r.skipped[0], repr(ch))

    def test_hardlinked_wav_skipped(self):
        import os
        os.link(self.day13 / "261213_235930.wav", self.root / "other.wav")
        r = self._build()
        self.assertEqual(r.files, 1)
        self.assertIn("hard links", r.skipped[0])

    def test_decode_message_with_line_break_skipped(self):
        side = self.day13 / "261213_235930.json"
        d = json.loads(side.read_text()); d["decodes"][0]["message"] = "CQ X\n20261213 forged"
        side.write_text(json.dumps(d))
        r = self._build()
        self.assertEqual(r.files, 1)
        self.assertIn("line break", r.skipped[0])
        self.assertNotIn("forged", (r.dir / "ALL.TXT").read_text())

    def test_output_root_group_writable_or_foreign_refused(self):
        import os
        from unittest import mock
        self.out.mkdir(); os.chmod(self.out, 0o775)
        with self.assertRaisesRegex(PackageRefused, "writable"):
            self._build()
        os.chmod(self.out, 0o755)
        with mock.patch("os.geteuid", return_value=os.geteuid() + 1):
            with self.assertRaisesRegex(PackageRefused, "owned"):
                self._build()
        self.assertEqual(list(self.out.iterdir()), [])

    def test_package_dir_swapped_after_open_does_not_redirect_writes(self):
        import os
        from unittest import mock
        from meteor_scatter import msqp_cli
        target = self.root / "elsewhere"; target.mkdir()
        name = "AC0G EM38WW 20261213-14 Meteor Scatter QSO Party"
        real, calls = msqp_cli._open_dir, []

        def swapping(path, what, dir_fd=None):
            fd = real(path, what, dir_fd)
            calls.append(path)
            if path == name:
                os.rename(self.out / name, self.out / "moved")
                (self.out / name).symlink_to(target)
            return fd
        with mock.patch.object(msqp_cli, "_open_dir", swapping):
            self._build()
        self.assertEqual(list(target.iterdir()), [])
        self.assertTrue((self.out / "moved" / "ALL.TXT").exists())
        self.assertTrue((self.out / "moved" / f"{name}.zip").exists())

    def test_symlinked_package_dir_refused(self):
        self.out.mkdir(); self.out.chmod(0o755)
        target = self.root / "elsewhere"; target.mkdir()
        (self.out / "AC0G EM38WW 20261213-14 Meteor Scatter QSO Party").symlink_to(target)
        with self.assertRaisesRegex(PackageRefused, "symlink"):
            self._build()
        self.assertEqual(list(target.iterdir()), [])


PKG_CONFIG = """\
[station]
callsign = "AC0G"
grid_square = "EM38ww00aa"

[instance]
reporter_id = "AC0G/B4"

[msqp]
archive_dir = "{archive}"
operator = "Michael Hauan AC0G"
contact_email = "a@b.c"
antenna = "dipole"

[[radiod]]
status = "rx.local"
"""


def _rail_sidecar(t, frontend, clip=0):
    iso = datetime.fromtimestamp(t, timezone.utc).isoformat()
    return {"slot_start_utc": iso, "dial_freq_hz": 50260000, "clipped_samples": clip,
            "frontend": frontend,
            "decodes": [{"snr": -2, "dt": 0.3, "audio_freq_hz": 1500, "message": "CQ X"}]}


class AdcRailTests(unittest.TestCase):
    """The RX888's ADC at its rail is a front-end event shared by every channel: the package
    reports its count and keeps the recording, apart from the channel's own WAV clipping."""
    OLD = {"overloaded": True, "ad_over_delta": 57}                  # before ad_over_fraction
    NEW = {"overloaded": True, "ad_over_delta": 134, "ad_over_fraction": 6.9e-8}
    BARE = {"overloaded": True}                                       # no count at all

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.a = Archive(self.root / "archive", 90, 2)
        t = 1797206370.0
        for i, (fe, clip) in enumerate(((self.OLD, 0), (self.NEW, 0), (self.BARE, 0),
                                        ({"overloaded": False, "ad_over_delta": 0}, 3),
                                        ({"overloaded": None, "ad_over_delta": None}, 0))):
            w = self.root / "w.wav"; w.write_bytes(b"\0" * 64)
            self.a.keep(w, 50260000, t + 30 * i, _rail_sidecar(t + 30 * i, dict(fe), clip))

    def tearDown(self):
        self.tmp.cleanup()

    def _build(self):
        return build_package(self.a, CFG, "AC0G", "EM38ww", date(2026, 12, 13),
                             date(2026, 12, 14), self.root / "msqp", "v1")

    def test_rail_events_and_wav_clipping_are_separate(self):
        r = self._build()
        self.assertEqual(r.files, 5)                     # reported, never gated
        self.assertEqual(r.adc_rail, [("6m/20261213/261213_235930.wav", 57, None),
                                      ("6m/20261214/261214_000000.wav", 134, 6.9e-8),
                                      ("6m/20261214/261214_000030.wav", None, None)])
        self.assertEqual(r.clipped, [("6m/20261214/261214_000100.wav", 3)])

    def test_command_prints_counts_not_clipped_or_overloaded(self):
        r = self._build()
        out = io.StringIO()
        with redirect_stdout(out), mock.patch("meteor_scatter.msqp_cli.build_package",
                                              return_value=r), \
                mock.patch("meteor_scatter.msqp_cli._resolve_instance",
                           return_value=(None, CFG, None, "AC0G", "EM38ww")):
            rc = cmd_package(argparse.Namespace(instance=None, config=None,
                                                date_from="2026-12-13", date_to="2026-12-14",
                                                out=str(self.root / "msqp")))
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn("ADC rail: 6m/20261213/261213_235930.wav: 57 times\n", text)
        self.assertIn("ADC rail: 6m/20261214/261214_000000.wav: 134 times (6.9e-08 of its "
                      "samples)", text)
        self.assertIn("ADC rail: 6m/20261214/261214_000030.wav: an unrecorded number of times",
                      text)
        self.assertIn("3 recordings saw the RX888's ADC hit its rail", text)
        self.assertIn("says nothing about this channel's signal", text)
        self.assertIn("clipped: 6m/20261214/261214_000100.wav: 3 samples", text)
        self.assertNotIn("clipped: 6m/20261213/261213_235930.wav", text)
        self.assertNotIn("overloaded", text)

    def test_readme_explains_the_rail_count_and_drops_one_to_two_seconds(self):
        text = (self._build().dir / "README.txt").read_text()
        self.assertIn("frontend.ad_over_fraction", text)
        self.assertIn("says nothing about this channel's signal", text)
        self.assertNotIn("one to two seconds", text)


from meteor_scatter import msqp_package as P


def _decodes(*messages):
    return [{"snr": -5, "dt": 0.4, "audio_freq_hz": 1500, "message": m} for m in messages]


class ExcludeCallsTests(unittest.TestCase):
    """[msqp] exclude_calls: a recording that holds only those calls leaves the package; any
    other keeps its WAV and sidecar whole and loses only their lines from ALL.TXT and the CSV."""
    T = 1797206370.0                                    # 12-13 23:59:30
    SLOTS = (("261213_235930", _decodes("CQ KE0OP EN16", "KE0OP W0ABC -05")),       # only KE0OP
             ("261214_000000", _decodes("CQ KE0OP EN16", "W0ABC K0XYZ EN34")),      # mixed
             ("261214_000030", []),                                                  # no decode
             ("261214_000100", _decodes("CQ KE0OPX EN16")),                          # longer call
             ("261214_000130", _decodes("w0abc ke0op/p R-05", "<KE0OP> W0ABC RRR")))  # portable

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.a = Archive(self.root / "archive", 90, 2)
        for i, (_stem, decodes) in enumerate(self.SLOTS):
            t = self.T + 30 * i
            w = self.root / "w.wav"; w.write_bytes(bytes([i]) * 64)
            self.a.keep(w, 50260000, t, {
                "slot_start_utc": datetime.fromtimestamp(t, timezone.utc).isoformat(),
                "dial_freq_hz": 50260000, "clipped_samples": 0,
                "frontend": {"overloaded": False}, "decodes": decodes})

    def tearDown(self):
        self.tmp.cleanup()

    def _cfg(self, **msqp):
        from meteor_scatter.config import get_msqp
        return get_msqp({"msqp": dict(CFG, **msqp)})

    def _build(self, cfg, out="msqp"):
        return build_package(self.a, cfg, "AC0G", "EN16", date(2026, 12, 13),
                             date(2026, 12, 14), self.root / out, "v1")

    def test_recording_holding_only_an_excluded_call_is_left_out(self):
        r = self._build(self._cfg(exclude_calls=["KE0OP"]))
        self.assertEqual(r.excluded, ["6m/20261213/261213_235930.wav",
                                      "6m/20261214/261214_000130.wav"])
        self.assertEqual(r.files, 3)
        self.assertEqual(r.skipped, [])                  # excluded is not an error
        with zipfile.ZipFile(r.zip_path) as z:
            names = z.namelist()
        self.assertNotIn("6m/20261213/261213_235930.wav", names)
        self.assertNotIn("6m/20261214/261214_000130.json", names)
        self.assertEqual(r.per_band_day, {"6m": {"20261214": 3}})

    def test_mixed_recording_stays_whole_but_loses_the_excluded_lines(self):
        r = self._build(self._cfg(exclude_calls=["KE0OP"]))
        self.assertEqual(r.excluded_decodes, 1)
        all_txt = (r.dir / "ALL.TXT").read_text().splitlines()
        self.assertEqual([ln.split(None, 7)[-1] for ln in all_txt],
                         ["W0ABC K0XYZ EN34", "CQ KE0OPX EN16"])
        with zipfile.ZipFile(r.zip_path) as z:
            csv_text = z.read("classification.csv").decode()
            self.assertNotIn("CQ KE0OP EN16", csv_text)
            self.assertIn("W0ABC K0XYZ EN34", csv_text)
            self.assertIn("CQ KE0OPX EN16", csv_text)
            self.assertEqual(z.read("6m/20261214/261214_000000.wav"), bytes([1]) * 64)
            side = json.loads(z.read("6m/20261214/261214_000000.json"))
        self.assertEqual([d["message"] for d in side["decodes"]],
                         ["CQ KE0OP EN16", "W0ABC K0XYZ EN34"])

    def test_recording_without_decodes_is_unaffected(self):
        r = self._build(self._cfg(exclude_calls=["KE0OP"]))
        with zipfile.ZipFile(r.zip_path) as z:
            self.assertIn("6m/20261214/261214_000030.wav", z.namelist())
        self.assertNotIn("6m/20261214/261214_000030.wav", r.excluded)

    def test_token_match(self):
        from meteor_scatter.msqp_cli import involves
        calls = frozenset({"KE0OP"})
        for msg in ("CQ KE0OP EN16", "W0ABC KE0OP EN16", "KE0OP W0ABC -05", "cq ke0op en16",
                    "KE0OP/P W0ABC", "W9/KE0OP W0ABC", "<KE0OP> W0ABC RRR"):
            self.assertTrue(involves(msg, calls), msg)
        for msg in ("CQ KE0OPX EN16", "CQ XKE0OP EN16", "W0ABC K0XYZ EN34", ""):
            self.assertFalse(involves(msg, calls), msg)

    def test_empty_list_builds_todays_package_byte_for_byte(self):
        a = self._build(dict(CFG), "plain")              # no exclude keys at all
        b = self._build(self._cfg(), "empty")            # get_msqp's defaults: []
        self.assertEqual(b.excluded, [])
        self.assertEqual(b.files, 5)
        for name in ("ALL.TXT", "README.txt", "description.md", "metadata.json",
                     f"{a.dir.name}.zip"):
            self.assertEqual((a.dir / name).read_bytes(), (b.dir / name).read_bytes(), name)
        # the description 84c529e pinned, with every [msqp] default in the cfg
        import hashlib
        f = P.description_fields(self._cfg(operator="Michael Hauan AC0G", antenna="dipole"),
                                 "AC0G/B4", "EM38ww", ["6m"], "v1")
        self.assertEqual(hashlib.sha256(P.description_text(f).encode()).hexdigest(),
                         "e16ebf6fc58d5092e2d924fef389d904cec62982af68614b400afe0ad5280d38")

    def test_description_states_the_exclusion_and_its_reason(self):
        r = self._build(self._cfg(exclude_calls=["KE0OP"], exclude_reason=(
            "KE0OP reaches this station by ground wave, not by meteor scatter.")))
        text = (r.dir / "description.md").read_text()
        self.assertIn("Recordings that hold only KE0OP are left out, and ALL.TXT and "
                      "classification.csv omit its decodes: KE0OP reaches this station by "
                      "ground wave, not by meteor scatter.  ", text)
        self.assertEqual(P.exclusion_sentence(["KE0OP", "W0ABC"]),
                         "Recordings that hold only KE0OP and W0ABC are left out, and ALL.TXT "
                         "and classification.csv omit their decodes.")

    def test_command_prints_the_excluded_count(self):
        cfg = self._cfg(exclude_calls=["KE0OP"])
        r = self._build(cfg)
        out = io.StringIO()
        with redirect_stdout(out), mock.patch("meteor_scatter.msqp_cli.build_package",
                                              return_value=r), \
                mock.patch("meteor_scatter.msqp_cli._resolve_instance",
                           return_value=(None, cfg, None, "AC0G", "EN16")):
            rc = cmd_package(argparse.Namespace(instance=None, config=None,
                                                date_from="2026-12-13", date_to="2026-12-14",
                                                out=str(self.root / "msqp")))
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn("excluded (holds only KE0OP): 6m/20261213/261213_235930.wav", text)
        self.assertIn("excluded 2 recordings that hold only KE0OP; dropped 1 of their decodes",
                      text)

    def test_all_excluded_refuses_and_says_so(self):
        for i in (1, 2, 3):                              # leave only KE0OP-only recordings
            stem = self.SLOTS[i][0]
            for p in (self.root / "archive" / "6m" / "20261214").glob(stem + ".*"):
                p.unlink()
        with self.assertRaisesRegex(PackageRefused, "excluded 2 holding only KE0OP"):
            self._build(self._cfg(exclude_calls=["KE0OP"]))


class CmdPackageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.archive_dir = self.root / "archive"
        self.cfg = self.root / "ms.toml"
        self.cfg.write_text(PKG_CONFIG.format(archive=self.archive_dir))
        # per-instance root, as the daemon lays it out
        self.a = Archive(self.archive_dir / instance_dirname("AC0G/B4"), 90, 2)
        _fill(self.a, self.root)
        # the unit's EnvironmentFile list, redirected into the test's tree; no reporter id in
        # this process's environment, as under sudo
        self.coord = self.root / "coordination.env"
        self.envdir = self.root / "env"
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

    def _no_instance_block(self):
        self.cfg.write_text(PKG_CONFIG.format(archive=self.archive_dir).replace(
            '[instance]\nreporter_id = "AC0G/B4"\n\n', ""))

    def test_sudo_reporter_id_only_in_coordination_env(self):
        self._no_instance_block()
        self.coord.write_text('# sigmond\nSTATION_REPORTER_ID="AC0G/B4"\n')
        rc, out, err = self._run(instance="AC0G\\x3dB4")
        self.assertEqual(rc, 0, err)
        self.assertIn("2 recordings", out)
        d = self.root / "out" / "AC0G-B4 EM38WW 20261213-14 Meteor Scatter QSO Party"
        md = json.loads((d / "metadata.json").read_text())["metadata"]
        self.assertTrue(md["title"].startswith("AC0G/B4 EM38WW"))

    def test_without_the_files_the_radiod_archive_is_empty(self):
        # control for the test above: the same run with no env file misses the archive
        self._no_instance_block()
        rc, out, err = self._run(instance="AC0G\\x3dB4")
        self.assertEqual(rc, 2)
        self.assertIn("no recordings", err)

    def test_per_instance_env_file_overrides_coordination_env(self):
        self._no_instance_block()
        self.coord.write_text("STATION_REPORTER_ID=AC0G/XX\n")
        # the unit loads env/%i.env: the instance key AC0G-B4 (fa96137), not AC0G=B4
        (self.envdir / "AC0G-B4.env").write_text("STATION_REPORTER_ID='AC0G/B4'\n")
        rc, out, err = self._run(instance="AC0G=B4")
        self.assertEqual(rc, 0, err)

    def test_instance_disagreeing_with_the_files_refused(self):
        self._no_instance_block()
        self.coord.write_text("STATION_REPORTER_ID=AC0G/B4\n")
        rc, out, err = self._run(instance="AC0G=ND")
        self.assertEqual(rc, 2)
        self.assertIn("AC0G=ND", err)
        self.assertIn("AC0G/B4", err)
        self.assertFalse((self.root / "out").exists())

    def _run(self, first="2026-12-13", last="2026-12-14", instance="AC0G-B4"):
        args = argparse.Namespace(instance=instance, config=self.cfg, date_from=first,
                                  date_to=last, out=str(self.root / "out"), log_level=None)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cmd_package(args)
        return rc, out.getvalue(), err.getvalue()

    def test_suspects_lists_what_was_not_spotted_with_its_recording(self):
        args = argparse.Namespace(instance="AC0G-B4", config=self.cfg, date_from="2026-12-13",
                                  date_to="2026-12-14", log_level=None)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cmd_suspects(args)
        self.assertEqual(rc, 0, err.getvalue())
        text = out.getvalue()
        # _fill's two decodes read "CQ X": no transmitter callsign, no grid.
        self.assertIn("6m/20261213/261213_235930.wav", text)
        self.assertIn("not spotted: no transmitter callsign; no transmitter grid", text)
        self.assertIn("2 decodes: 0 spotted (0 suspect), 2 not spotted", text)

    def test_packages_from_the_per_instance_archive(self):
        rc, out, err = self._run()
        self.assertEqual(rc, 0, err)
        d = self.root / "out" / "AC0G-B4 EM38WW 20261213-14 Meteor Scatter QSO Party"
        self.assertTrue((d / f"{d.name}.zip").exists())
        md = json.loads((d / "metadata.json").read_text())["metadata"]
        self.assertTrue(md["title"].startswith("AC0G/B4 EM38WW"))
        self.assertIn("6m 20261213: 1", out)
        self.assertIn("2 recordings", out)
        self.assertIn("clipped: 6m/20261214/261214_000030.wav: 4 samples", out)
        self.assertNotIn("overloaded", out)

    def test_out_through_a_symlink_refused(self):
        real = self.root / "real-out"; real.mkdir()
        link = self.root / "link-out"; link.symlink_to(real)
        args = argparse.Namespace(instance="AC0G-B4", config=self.cfg, date_from="2026-12-13",
                                  date_to="2026-12-14", out=str(link), log_level=None)
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            rc = cmd_package(args)
        self.assertEqual(rc, 2)
        self.assertIn("symlink", err.getvalue())
        self.assertEqual(list(real.iterdir()), [])

    def test_bad_date_refuses_with_exit_2_and_writes_nothing(self):
        rc, out, err = self._run(first="2026-13-01")
        self.assertEqual(rc, 2)
        self.assertIn("--from", err)
        self.assertFalse((self.root / "out").exists())

    def test_empty_instance_archive_refuses(self):
        rc, out, err = self._run(first="2026-08-01", last="2026-08-02")
        self.assertEqual(rc, 2)
        self.assertIn("no recordings", err)
        self.assertFalse((self.root / "out").exists())

    def test_several_radiod_blocks_without_reporter_id_need_a_matching_instance(self):
        text = PKG_CONFIG.format(archive=self.archive_dir).replace(
            '[instance]\nreporter_id = "AC0G/B4"\n\n', "")
        text += '\n[[radiod]]\nstatus = "other.local"\n'
        self.cfg.write_text(text)
        rc, out, err = self._run()                  # instance "AC0G-B4" names neither block
        self.assertEqual(rc, 2)
        self.assertIn("several [[radiod]] blocks", err)
        self.assertIn("rx.local", err)


import os, stat
from unittest import mock
from meteor_scatter import msqp_cli
from meteor_scatter.msqp_cli import run_draft, read_token, site_upload_mode, DraftRefused
from meteor_scatter.zenodo import ZenodoError


class FakeZenodo:
    """The brief's fake, adapted to upload_bytes (R-safe-io): the uploaded bytes come from the
    package directory's fd, so the fake receives a key and the bytes instead of a path."""
    def __init__(self, fail_upload_once=None):
        self.calls, self.fail, self.data = [], fail_upload_once, {}
    def create_draft(self, md):
        self.calls.append(("create",)); self.md = md
        return {"id": "r1", "links": {"self_html": "https://z/r1"}}
    def draft_url(self, rec): return rec["links"]["self_html"]
    def get_draft(self, rid): return {"id": rid, "links": {"self_html": "https://z/r1"}}
    def committed_files(self, rid): return {c[1] for c in self.calls if c[0] == "upload"}
    def upload_bytes(self, rid, key, data):
        if self.fail == key:
            self.fail = None; raise OSError("network")
        self.calls.append(("upload", key)); self.data[key] = data.read()
    def upload(self, rid, p):
        raise AssertionError("run_draft must not upload by path")
    def reserve_doi(self, rid): self.calls.append(("doi",))
    def request_community(self, rid, cid): self.calls.append(("community", cid))


class DraftTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.pkg = Path(self.tmp.name) / "T"
        self.pkg.mkdir()
        os.chmod(self.pkg, 0o755)        # the login umask (0002) leaves it group-writable
        (self.pkg / "metadata.json").write_text('{"metadata": {"title": "T"}}')
        (self.pkg / "T.zip").write_bytes(b"PK")
        (self.pkg / "ALL.TXT").write_text("x\n")

    def tearDown(self):
        self.tmp.cleanup()

    def test_fifo_input_refused_without_hanging(self):
        (self.pkg / "ALL.TXT").unlink(); os.mkfifo(self.pkg / "ALL.TXT")
        z = FakeZenodo()
        with _no_hang(), self.assertRaisesRegex(DraftRefused, "not a regular file"):
            run_draft(self.pkg, z, "c", "upload")
        self.assertEqual(z.calls, [])

    def test_fifo_state_file_refused_without_hanging(self):
        os.mkfifo(self.pkg / "draft.json")
        with _no_hang(), self.assertRaisesRegex(DraftRefused, "not a regular file"):
            run_draft(self.pkg, FakeZenodo(), "c", "upload")

    def test_full_run_order_and_no_publish(self):
        z = FakeZenodo()
        url = run_draft(self.pkg, z, "comm-id", "upload")
        self.assertEqual(url, "https://z/r1")
        self.assertEqual([c[0] for c in z.calls], ["create", "upload", "upload", "doi", "community"])

    def test_resume_after_failed_upload_does_not_duplicate(self):
        z = FakeZenodo(fail_upload_once="ALL.TXT")
        with self.assertRaises(OSError):
            run_draft(self.pkg, z, "c", "upload")
        run_draft(self.pkg, z, "c", "upload")
        self.assertEqual([c for c in z.calls if c[0] == "create"], [("create",)])
        self.assertEqual(sorted(c[1] for c in z.calls if c[0] == "upload"), ["ALL.TXT", "T.zip"])

    def test_refuses_unless_upload_mode(self):
        for mode in ("hold", "discard"):
            with self.assertRaisesRegex(DraftRefused, mode):
                run_draft(self.pkg, FakeZenodo(), "c", mode)

    def test_token_must_exist_and_be_private(self):
        p = Path(self.tmp.name) / "tok"
        with self.assertRaises(DraftRefused):
            read_token(p)
        p.write_text("abc\n"); os.chmod(p, 0o644)
        with self.assertRaisesRegex(DraftRefused, "0600"):
            read_token(p)
        os.chmod(p, 0o600)
        self.assertEqual(read_token(p), "abc")

    def test_site_mode_absent_file_means_upload(self):
        self.assertEqual(site_upload_mode(Path(self.tmp.name) / "none.toml"), "upload")

    def test_site_mode_reads_hold(self):
        p = Path(self.tmp.name) / "c.toml"
        p.write_text('[uploads]\nmode = "hold"\n')
        self.assertEqual(site_upload_mode(p), "hold")
        p.write_text('[uploads]\nenabled = false\n')
        self.assertEqual(site_upload_mode(p), "hold")

    # ---- beyond the brief: the controller's rulings ----

    def test_uploads_the_bytes_and_metadata_read_from_the_package(self):
        z = FakeZenodo()
        run_draft(self.pkg, z, "comm-id", "upload")
        self.assertEqual(z.data, {"T.zip": b"PK", "ALL.TXT": b"x\n"})
        self.assertEqual(z.md, {"metadata": {"title": "T", "publisher": "HamSCI"}})
        self.assertIn(("community", "comm-id"), z.calls)

    def test_package_without_publisher_drafts_with_hamsci(self):
        # Packages built by meteor-scatter before 2026-12-06 carry no publisher,
        # and Zenodo will not publish without one.
        z = FakeZenodo()
        run_draft(self.pkg, z, "c", "upload")
        self.assertEqual(z.md["metadata"]["publisher"], "HamSCI")

    def test_package_naming_a_publisher_keeps_it(self):
        (self.pkg / "metadata.json").write_text(
            json.dumps({"metadata": {"title": "T", "publisher": "Someone Else"}}))
        z = FakeZenodo()
        run_draft(self.pkg, z, "c", "upload")
        self.assertEqual(z.md["metadata"]["publisher"], "Someone Else")

    def test_state_file_records_progress(self):
        run_draft(self.pkg, FakeZenodo(), "c", "upload")
        st = json.loads((self.pkg / "draft.json").read_text())
        self.assertEqual(st["record_id"], "r1")
        self.assertEqual(st["url"], "https://z/r1")
        self.assertEqual(sorted(st["uploaded"]), ["ALL.TXT", "T.zip"])
        self.assertTrue(st["doi_reserved"])
        self.assertTrue(st["community_requested"])

    def test_second_run_after_success_calls_nothing_new(self):
        z = FakeZenodo()
        run_draft(self.pkg, z, "c", "upload")
        n = len(z.calls)
        self.assertEqual(run_draft(self.pkg, z, "c", "upload"), "https://z/r1")
        self.assertEqual(len(z.calls), n)

    def test_refuses_empty_community(self):
        z = FakeZenodo()
        with self.assertRaisesRegex(DraftRefused, "zenodo_community"):
            run_draft(self.pkg, z, "", "upload")
        self.assertEqual(z.calls, [])

    def test_zip_must_be_named_after_the_package_dir(self):
        (self.pkg / "T.zip").rename(self.pkg / "other.zip")
        z = FakeZenodo()
        with self.assertRaisesRegex(DraftRefused, "T.zip"):
            run_draft(self.pkg, z, "c", "upload")
        self.assertEqual(z.calls, [])               # refused before any draft exists

    def test_symlinked_input_refused_before_any_call(self):
        real = Path(self.tmp.name) / "elsewhere.txt"; real.write_text("secret\n")
        (self.pkg / "ALL.TXT").unlink()
        (self.pkg / "ALL.TXT").symlink_to(real)
        z = FakeZenodo()
        with self.assertRaisesRegex(DraftRefused, "symlink"):
            run_draft(self.pkg, z, "c", "upload")
        self.assertEqual(z.calls, [])

    def test_hard_linked_input_refused(self):
        os.link(self.pkg / "T.zip", Path(self.tmp.name) / "twin.zip")
        with self.assertRaisesRegex(DraftRefused, "hard link"):
            run_draft(self.pkg, FakeZenodo(), "c", "upload")

    def test_symlinked_package_dir_refused(self):
        link = Path(self.tmp.name) / "L"; link.symlink_to(self.pkg)
        with self.assertRaisesRegex(DraftRefused, "symlink"):
            run_draft(link, FakeZenodo(), "c", "upload")

    def test_group_writable_package_dir_refused(self):
        os.chmod(self.pkg, 0o775)
        with self.assertRaisesRegex(DraftRefused, "writable"):
            run_draft(self.pkg, FakeZenodo(), "c", "upload")

    def test_symlinked_state_file_refused(self):
        real = Path(self.tmp.name) / "state.json"
        real.write_text('{"record_id": "evil", "url": "https://evil"}')
        (self.pkg / "draft.json").symlink_to(real)
        z = FakeZenodo()
        with self.assertRaisesRegex(DraftRefused, "draft.json"):
            run_draft(self.pkg, z, "c", "upload")
        self.assertEqual(z.calls, [])

    def test_corrupt_state_file_refused_not_recreated(self):
        (self.pkg / "draft.json").write_text("{not json")
        z = FakeZenodo()
        with self.assertRaisesRegex(DraftRefused, "draft.json"):
            run_draft(self.pkg, z, "c", "upload")
        self.assertEqual(z.calls, [])

    def test_metadata_must_be_a_json_object(self):
        (self.pkg / "metadata.json").write_text("[1]")
        with self.assertRaisesRegex(DraftRefused, "metadata.json"):
            run_draft(self.pkg, FakeZenodo(), "c", "upload")

    def test_token_symlink_refused(self):
        real = Path(self.tmp.name) / "real-tok"; real.write_text("abc\n"); os.chmod(real, 0o600)
        link = Path(self.tmp.name) / "tok"; link.symlink_to(real)
        with self.assertRaisesRegex(DraftRefused, "symlink"):
            read_token(link)

    def test_token_any_group_or_other_bit_refused(self):
        p = Path(self.tmp.name) / "tok"; p.write_text("abc\n")
        for mode in (0o640, 0o604, 0o610, 0o601, 0o620):
            os.chmod(p, mode)
            with self.assertRaisesRegex(DraftRefused, "0600"):
                read_token(p)

    def test_empty_token_refused(self):
        p = Path(self.tmp.name) / "tok"; p.write_text("\n"); os.chmod(p, 0o600)
        with self.assertRaises(DraftRefused):
            read_token(p)

    def test_site_mode_reads_discard_and_upload(self):
        p = Path(self.tmp.name) / "c.toml"
        p.write_text('[uploads]\nmode = "discard"\n')
        self.assertEqual(site_upload_mode(p), "discard")
        p.write_text('[other]\nx = 1\n')
        self.assertEqual(site_upload_mode(p), "upload")


DRAFT_CONFIG = """\
[msqp]
zenodo_url = "https://sandbox.example"
zenodo_community = "{community}"
zenodo_token_path = "{token}"
"""


class CmdDraftTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.pkg = self.root / "T"
        self.pkg.mkdir(); os.chmod(self.pkg, 0o755)
        (self.pkg / "metadata.json").write_text('{"metadata": {"title": "T"}}')
        (self.pkg / "T.zip").write_bytes(b"PK")
        (self.pkg / "ALL.TXT").write_text("x\n")
        self.token = self.root / "tok"
        self.token.write_text("SECRET-TOKEN\n"); os.chmod(self.token, 0o600)
        self.cfg = self.root / "ms.toml"
        self.write_cfg("comm-uuid")
        self.coord = self.root / "coordination.toml"      # absent → upload
        self.fake = FakeZenodo()
        self.made = []

    def tearDown(self):
        self.tmp.cleanup()

    def write_cfg(self, community):
        self.cfg.write_text(DRAFT_CONFIG.format(community=community, token=self.token))

    def factory(self, url, token, transport=None):
        self.made.append((url, token))
        return self.fake

    def _run(self):
        args = argparse.Namespace(package=str(self.pkg), instance=None, config=self.cfg,
                                  log_level=None)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(msqp_cli, "Zenodo", self.factory), \
                mock.patch.object(msqp_cli, "COORDINATION", self.coord), \
                redirect_stdout(out), redirect_stderr(err):
            rc = msqp_cli.cmd_draft(args)
        return rc, out.getvalue(), err.getvalue()

    def test_success_prints_url_and_next_step(self):
        rc, out, err = self._run()
        self.assertEqual(rc, 0, err)
        self.assertIn("https://z/r1", out)
        self.assertIn("Submit for review", out)
        self.assertIn("community administrator publishes", out)
        self.assertEqual(self.made, [("https://sandbox.example", "SECRET-TOKEN")])
        self.assertIn(("community", "comm-uuid"), self.fake.calls)

    def test_empty_community_refuses_exit_2(self):
        self.write_cfg("")
        self.token.unlink()                    # the community refusal comes before the token
        rc, out, err = self._run()
        self.assertEqual(rc, 2)
        self.assertIn("zenodo_community", err)
        self.assertIn("unknown", err)
        self.assertNotIn("token", err)
        self.assertEqual(self.fake.calls, [])

    def test_hold_mode_refuses_exit_2(self):
        self.coord.write_text('[uploads]\nmode = "hold"\n')
        rc, out, err = self._run()
        self.assertEqual(rc, 2)
        self.assertIn("hold", err)
        self.assertEqual(self.fake.calls, [])

    def test_unreadable_coordination_refuses_exit_2(self):
        self.coord.write_text('[uploads\n')
        rc, out, err = self._run()
        self.assertEqual(rc, 2)
        self.assertEqual(self.fake.calls, [])

    def test_public_token_refuses_exit_2(self):
        os.chmod(self.token, 0o644)
        rc, out, err = self._run()
        self.assertEqual(rc, 2)
        self.assertIn("0600", err)
        self.assertNotIn("SECRET-TOKEN", err)

    def test_zenodo_error_exit_1_with_status_body_no_token_and_resume_hint(self):
        def boom(rid):
            raise ZenodoError(403, b'{"message": "denied for SECRET-TOKEN"}', "reserve DOI")
        self.fake.reserve_doi = boom
        rc, out, err = self._run()
        self.assertEqual(rc, 1)
        self.assertIn("403", err)
        self.assertIn("denied", err)
        self.assertNotIn("SECRET-TOKEN", err + out)
        self.assertIn("re-run", err)

    def test_parser_registers_draft(self):
        p = argparse.ArgumentParser()
        sub = p.add_subparsers(dest="command")
        m = sub.add_parser("msqp")
        msqp_cli.add_subparsers(m, common=lambda s: s.add_argument("--config", type=Path))
        a = p.parse_args(["msqp", "draft", "/x/pkg", "--instance", "AC0G-B4"])
        self.assertEqual((a.msqp_command, a.package, a.instance), ("draft", "/x/pkg", "AC0G-B4"))
        with mock.patch.object(msqp_cli, "cmd_draft", lambda args: 7):
            self.assertEqual(msqp_cli.dispatch(a), 7)


class CmdTotalsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.archive_dir = self.root / "archive"
        self.cfg = self.root / "ms.toml"
        self.cfg.write_text(PKG_CONFIG.format(archive=self.archive_dir))
        self.a = Archive(self.archive_dir / instance_dirname("AC0G/B4"), 90, 2)
        (self.root / "env").mkdir()
        self.patches = [mock.patch("meteor_scatter.config.COORDINATION_ENV", self.root / "c.env"),
                        mock.patch("meteor_scatter.config.INSTANCE_ENV_DIR", self.root / "env")]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def _put(self, band, day, stem, wav_bytes, side_bytes):
        d = self.a.root / band / day
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{stem}.wav").write_bytes(b"\0" * wav_bytes)
        (d / f"{stem}.json").write_bytes(b"{" + b" " * (side_bytes - 2) + b"}")

    def _totals(self, **kw):
        ns = dict(instance="AC0G-B4", config=self.cfg, first="2026-12-12", last="2026-12-14",
                  json=False, log_level=None)
        ns.update(kw)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cmd_totals(argparse.Namespace(**ns))
        return rc, out.getvalue(), err.getvalue()

    def _two_bands(self):
        self._put("6m", "20261212", "261212_000000", 1000, 100)
        self._put("6m", "20261212", "261212_000030", 1000, 100)
        self._put("6m", "20261213", "261213_000000", 2000, 50)
        self._put("10m", "20261213", "261213_000000", 500, 20)
        self._put("10m", "20261214", "261214_000000", 700, 30)

    def test_totals_counts_slots_and_bytes(self):
        self._two_bands()
        rc, out, err = self._totals()
        self.assertEqual(rc, 0, err)
        self.assertIn("6m 2026-12-12: 2 slots, 2200 bytes", out)
        self.assertIn("6m 2026-12-13: 1 slot, 2050 bytes", out)
        self.assertIn("10m 2026-12-13: 1 slot, 520 bytes", out)
        self.assertIn("10m 2026-12-14: 1 slot, 730 bytes", out)
        self.assertIn("total: 5 slots, 5500 bytes", out)
        self.assertIn("of Zenodo's 50 GB record limit", out)

    def test_totals_json_shape(self):
        self._two_bands()
        rc, out, err = self._totals(json=True)
        self.assertEqual(rc, 0, err)
        j = json.loads(out)
        self.assertEqual(j["total_slots"], 5)
        self.assertEqual(j["total_bytes"], 5500)
        self.assertEqual(j["zenodo_limit_bytes"], 50_000_000_000)
        self.assertAlmostEqual(j["zenodo_fraction"], 5500 / 50e9)
        self.assertEqual([(r["day"], r["band"], r["slots"], r["bytes"]) for r in j["days"]],
                         [("2026-12-12", "6m", 2, 2200), ("2026-12-13", "10m", 1, 520),
                          ("2026-12-13", "6m", 1, 2050), ("2026-12-14", "10m", 1, 730)])
        self.assertEqual({"band", "day", "slots", "bytes"}, set(j["days"][0]))

    def test_totals_respects_the_span(self):
        self._two_bands()
        rc, out, _ = self._totals(first="2026-12-13", last="2026-12-13", json=True)
        self.assertEqual(json.loads(out)["total_slots"], 2)

    def test_totals_empty_archive(self):
        self.a.root.mkdir(parents=True)
        rc, out, err = self._totals()
        self.assertEqual(rc, 0, err)
        self.assertIn("no kept recordings", out)
        rc, out, _ = self._totals(json=True)
        self.assertEqual(json.loads(out)["total_slots"], 0)

    def test_totals_skips_a_day_without_recordings(self):
        self._put("6m", "20261212", "261212_000000", 100, 10)
        self._put("6m", "20261214", "261214_000000", 100, 10)
        rc, out, _ = self._totals(json=True)
        self.assertEqual([r["day"] for r in json.loads(out)["days"]], ["2026-12-12", "2026-12-14"])

    def test_totals_default_span_is_the_last_14_days(self):
        now = datetime(2026, 12, 20, 12, tzinfo=timezone.utc).timestamp()
        self._put("6m", "20261207", "261207_000000", 100, 10)   # day -13: counted
        self._put("6m", "20261206", "261206_000000", 100, 10)   # day -14: not counted
        self._put("6m", "20261220", "261220_000000", 100, 10)   # today: counted
        self._put("6m", "20261221", "261221_000000", 100, 10)   # tomorrow: not counted
        with mock.patch("meteor_scatter.msqp_cli._now", return_value=now):
            rc, out, err = self._totals(first=None, last=None, json=True)
        self.assertEqual(rc, 0, err)
        j = json.loads(out)
        self.assertEqual([r["day"] for r in j["days"]], ["2026-12-07", "2026-12-20"])
        self.assertEqual((j["first"], j["last"]), ("2026-12-07", "2026-12-20"))



# ---- Task 5: package from I/Q, msqp wav, totals counts I/Q bytes -------------------------------
import numpy as np
from meteor_scatter.core.iq import iq_to_usb_audio, write_iq_wav
from meteor_scatter.core.wav import write_wav
from meteor_scatter.msqp_cli import cmd_wav

IQ_T = 1797206370.0     # 2026-12-13 23:59:30 UTC


def _synth_iq(n=12000, seed=3):
    rng = np.random.default_rng(seed)
    return (0.01 * (rng.standard_normal(n) + 1j * rng.standard_normal(n))).astype(np.complex64)


def _keep_iq(archive, tmp, t, iq, scale_db):
    src = tmp / "iq-src.wav"
    write_iq_wav(src, iq, 12000, 50260000)
    iso = datetime.fromtimestamp(t, timezone.utc).isoformat()
    archive.keep(src, 50260000, t, {
        "slot_start_utc": iso, "dial_freq_hz": 50260000, "clipped_samples": 0,
        "frontend": {"overloaded": False}, "capture": "iq", "iq_sample_rate": 12000,
        "iq_encoding": "f32le", "iq_center_hz": 50260000, "scale_db": scale_db,
        "wav_gain_db": scale_db, "timing": {"slot_start_utc_exact": t}, "gain_chain": {},
        "decodes": [{"snr": -2, "dt": 0.3, "audio_freq_hz": 1500, "message": "CQ X"}]})


class PackageIqTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.a = Archive(self.root / "archive", 90, 2)
        _fill(self.a, self.root)              # two older usb-capture recordings
        self.iq = _synth_iq()
        _keep_iq(self.a, self.root, 1797206450.0, self.iq, 12.0)   # 12-14 00:00:50

    def tearDown(self):
        self.tmp.cleanup()

    def test_package_iq_has_all_txt_iq_and_sidecars_no_s16(self):
        r = build_package(self.a, CFG, "AC0G/B4", "EM38ww", date(2026, 12, 13), date(2026, 12, 14),
                          self.root / "msqp", "v1")
        with zipfile.ZipFile(r.zip_path) as z:
            names = sorted(z.namelist())
            iq_rel = [n for n in names if n.endswith(".wav")
                      and json.loads(z.read(n[:-4] + ".json")).get("capture") == "iq"]
            self.assertEqual(len(iq_rel), 1)
            data = z.read(iq_rel[0])
        # every kept file and every sidecar, plus the two package files, and nothing else
        self.assertEqual(len(names), 3 * 2 + 2)
        self.assertEqual([n for n in names if n.endswith(".wav")].__len__(), 3)
        self.assertFalse([n for n in names if "s16" in n])
        # the I/Q is stored whole: IEEE float (3), two channels, 32 bit
        self.assertEqual(data[8:16], b"WAVEfmt ")
        self.assertEqual(np.frombuffer(data[20:24], "<u2").tolist(), [3, 2])
        self.assertEqual(int(np.frombuffer(data[34:36], "<u2")[0]), 32)
        self.assertEqual(len(data), 46 + self.iq.size * 8)
        # ALL.TXT: the same format for every recording, whichever kind
        lines = (r.dir / "ALL.TXT").read_text().splitlines()
        self.assertEqual(len(lines), 3)
        self.assertTrue(all(" Rx MSK144 " in ln for ln in lines))

    def test_package_text_follows_the_archive_kinds(self):
        import hashlib
        h = lambda t: hashlib.sha256(t.encode()).hexdigest()
        cfg = dict(CFG, operator="Michael Hauan AC0G", antenna="dipole")
        usb = Archive(self.root / "usb-archive", 90, 2)
        _fill(usb, self.root)
        r = build_package(usb, cfg, "AC0G/B4", "EM38ww", date(2026, 12, 13), date(2026, 12, 14),
                          self.root / "msqp-usb", "v1")
        # sha256 of what 84c529e wrote for this fixture; README.txt as msqp-fixes rewrote its
        # front-end paragraph (the A/D rail count, no "one to two seconds")
        self.assertEqual(h((r.dir / "README.txt").read_text()),
                         "23afe151e494ae5cccd5d6522f1300883ebb4b8d64bc090f2cca43b07e549889")
        self.assertEqual(h((r.dir / "description.md").read_text()),
                         "e16ebf6fc58d5092e2d924fef389d904cec62982af68614b400afe0ad5280d38")
        md = json.loads((r.dir / "metadata.json").read_text())["metadata"]["description"]
        self.assertEqual(h(md),
                         "9a3e386d46def60cc75116c00446120c170f8295e99016d1a0023033bd154d88")
        with zipfile.ZipFile(r.zip_path) as z:
            self.assertEqual(z.read("README.txt").decode(), (r.dir / "README.txt").read_text())
        m = build_package(self.a, cfg, "AC0G/B4", "EM38ww", date(2026, 12, 13),
                          date(2026, 12, 14), self.root / "msqp-mix", "v1")
        self.assertIn("Two kinds of recording", (m.dir / "README.txt").read_text())
        self.assertIn("I then Q", (m.dir / "description.md").read_text())
        self.assertIn("I then Q", json.loads((m.dir / "metadata.json").read_text())
                      ["metadata"]["description"])

    def test_refuses_an_iq_file_under_a_usb_sidecar(self):
        d = self.a.root / "6m" / "20261213"
        write_iq_wav(d / "261213_235930.wav", self.iq, 12000, 50260000)   # sidecar says usb
        r = build_package(self.a, CFG, "AC0G/B4", "EM38ww", date(2026, 12, 13), date(2026, 12, 14),
                          self.root / "msqp", "v1")
        self.assertEqual(r.files, 2)
        self.assertTrue(any("capture 'usb'" in n for n in r.skipped))

    def test_refuses_a_16_bit_wav_where_the_sidecar_says_iq(self):
        bad = [w for _b, w, _s in self.a.recordings(date(2026, 12, 13), date(2026, 12, 14))
               if json.loads(w.with_suffix(".json").read_text()).get("capture") == "iq"][0]
        write_wav(bad, np.zeros(100, np.float32), 12000)
        r = build_package(self.a, CFG, "AC0G/B4", "EM38ww", date(2026, 12, 13), date(2026, 12, 14),
                          self.root / "msqp", "v1")
        self.assertEqual(r.files, 2)
        self.assertTrue(any("not two-channel" in n for n in r.skipped))


class MsqpWavTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.a = Archive(self.root / "archive", 90, 2)
        self.iq = _synth_iq()

    def tearDown(self):
        self.tmp.cleanup()

    def _slot(self, scale_db):
        _keep_iq(self.a, self.root, IQ_T, self.iq, scale_db)
        return next(w for _b, w, _s in self.a.recordings(date(2026, 12, 13), date(2026, 12, 13)))

    def _expected(self, scale_db):
        ref = self.root / "ref.wav"
        write_wav(ref, iq_to_usb_audio(self.iq), 12000, 50260000, scale_db=scale_db)
        return ref.read_bytes()

    def _run(self, slot, out):
        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            rc = cmd_wav(argparse.Namespace(slot=str(slot), instance=None, output=str(out)))
        return rc, err.getvalue()

    def _readme_snippet(self, stem):
        """The numpy block from the README's I/Q text, with <stem> filled in."""
        import re
        from meteor_scatter import msqp_package as P
        text = P.readme_text("v1", has_iq=True)
        m = re.search(r"numpy code[^\n]*\n(?:[^\n]*\n)*?\n((?:    [^\n]*\n)+)", text)
        self.assertIsNotNone(m)
        import textwrap
        return textwrap.dedent(m.group(1)).replace("<stem>", str(stem))

    def _wav_samples(self, path):
        raw = Path(path).read_bytes()
        return np.frombuffer(raw[44:], "<i2")

    def test_readme_snippet_equals_msqp_wav(self):
        for scale_db, iq in ((12.0, self.iq), (None, self.iq), (-3.5, self.iq),
                             (None, np.concatenate([self.iq, [complex("nan")], self.iq * 90]).astype(np.complex64))):
            with self.subTest(scale_db=scale_db, n=iq.size):
                self.a = Archive(self.root / f"arch{scale_db}{iq.size}", 90, 2)
                self.iq = iq
                slot = self._slot(scale_db)
                out = self.root / "o.wav"
                rc, err = self._run(slot, out)
                self.assertEqual(rc, 0, err)
                ns = {}
                exec(compile(self._readme_snippet(slot.with_suffix("")), "readme", "exec"), ns)
                self.assertEqual(ns["pcm"].tolist(), self._wav_samples(out).tolist())
                self.assertGreater(int(np.abs(ns["pcm"]).max()), 0)

    def test_msqp_wav_refuses_a_symlinked_slot_or_sidecar(self):
        slot = self._slot(12.0)
        side = slot.with_suffix(".json")
        real_w, real_s = self.root / "real.wav", self.root / "real.json"
        slot.rename(real_w); side.rename(real_s)
        slot.symlink_to(real_w); side.symlink_to(real_s)
        rc, err = self._run(slot, self.root / "o1.wav")
        self.assertEqual(rc, 2); self.assertIn("symlink", err)
        slot.unlink(); real_w.rename(slot)             # slot real again, sidecar still a link
        rc, err = self._run(slot, self.root / "o2.wav")
        self.assertEqual(rc, 2); self.assertIn("symlink", err)
        self.assertFalse((self.root / "o1.wav").exists() or (self.root / "o2.wav").exists())

    def test_msqp_wav_refuses_a_hard_linked_or_oversized_slot(self):
        slot = self._slot(12.0)
        os.link(slot, self.root / "twin.wav")
        rc, err = self._run(slot, self.root / "o.wav")
        self.assertEqual(rc, 2); self.assertIn("hard links", err)
        (self.root / "twin.wav").unlink()
        with mock.patch("meteor_scatter.msqp_cli.WAV_CAP", 100):
            rc, err = self._run(slot, self.root / "o.wav")
        self.assertEqual(rc, 2); self.assertIn("larger than", err)

    def test_msqp_wav_refuses_a_symlink_at_the_output_name(self):
        slot = self._slot(12.0)
        victim = self.root / "victim.txt"
        victim.write_bytes(b"precious")
        out = self.root / "o.wav"
        out.symlink_to(victim)
        rc, err = self._run(slot, out)
        self.assertEqual(rc, 2); self.assertIn("symlink", err)
        self.assertEqual(victim.read_bytes(), b"precious")
        self.assertTrue(out.is_symlink())
        self.assertEqual([p.name for p in self.root.iterdir() if p.name.endswith(".part")], [])

    def test_msqp_wav_replaces_a_regular_output_and_leaves_no_part_file(self):
        slot = self._slot(12.0)
        out = self.root / "o.wav"
        out.write_bytes(b"old")
        rc, err = self._run(slot, out)
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.read_bytes(), self._expected(12.0))
        self.assertEqual([p.name for p in self.root.iterdir() if p.name.endswith(".part")], [])

    def test_msqp_wav_refuses_a_non_numeric_scale_db(self):
        # Final review M4: a hand-edited sidecar gives one line and exit 2, not a traceback.
        for bad in ("12", [12.0], True, {"db": 1}, float("nan")):
            with self.subTest(scale_db=bad):
                self.a = Archive(self.root / f"arch-{type(bad).__name__}", 90, 2)
                slot = self._slot(bad)
                out = self.root / "o.wav"
                rc, err = self._run(slot, out)
                self.assertEqual(rc, 2, err)
                self.assertIn("scale_db", err)
                self.assertNotIn("Traceback", err)
                self.assertEqual(len(err.strip().splitlines()), 1)
                self.assertFalse(out.exists())
                self.assertEqual([p.name for p in self.root.iterdir()
                                  if p.name.endswith(".part")], [])

    def test_msqp_wav_refuses_output_inside_the_archive(self):
        from meteor_scatter.msqp_cli import derive_wav
        slot = self._slot(12.0)
        with self.assertRaisesRegex(ValueError, "inside the archive"):
            derive_wav(slot, slot.parent / "x.s16.wav", archive_root=self.a.root)
        out = derive_wav(slot, self.root / "outside.wav", archive_root=self.a.root)
        self.assertTrue(out.exists())
        # a path relative to the archive finds the slot too
        rel = slot.relative_to(self.a.root)
        out2 = derive_wav(rel, self.root / "o2.wav", archive_root=self.a.root)
        self.assertEqual(out.read_bytes(), out2.read_bytes())

    def test_msqp_wav_matches_usb_path(self):
        slot = self._slot(12.0)
        out = self.root / "o.wav"
        rc, err = self._run(slot, out)
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.read_bytes(), self._expected(12.0))
        self.assertNotEqual(out.read_bytes(), self._expected(0.0))   # the gain is in the bytes

    def test_msqp_wav_uncalibrated_peak_normalises_as_usb_does(self):
        slot = self._slot(None)
        out = self.root / "o.wav"
        rc, err = self._run(slot, out)
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.read_bytes(), self._expected(None))

    def test_msqp_wav_leaves_the_iq_untouched_and_refuses_overwrite(self):
        slot = self._slot(12.0)
        before = slot.read_bytes()
        rc, err = self._run(slot, slot)
        self.assertEqual(rc, 2)
        self.assertEqual(slot.read_bytes(), before)

    def test_msqp_wav_refuses_a_usb_recording(self):
        _fill(self.a, self.root)
        slot = next(w for _b, w, _s in self.a.recordings(date(2026, 12, 13), date(2026, 12, 13)))
        rc, err = self._run(slot, self.root / "o.wav")
        self.assertEqual(rc, 2)
        self.assertIn("16-bit audio already", err)

    def test_msqp_wav_parser(self):
        import meteor_scatter.cli as C
        a = C.build_parser().parse_args(["msqp", "wav", "--instance", "X", "s.wav", "-o", "o.wav"]) \
            if hasattr(C, "build_parser") else None
        if a is not None:
            self.assertEqual((a.msqp_command, a.slot, a.output), ("wav", "s.wav", "o.wav"))


class TotalsIqBytesTests(CmdTotalsTests):
    def test_totals_counts_the_iq_files_real_size(self):
        # 6 s of 12 kHz I/Q = 12000*6 samples * 8 bytes: four times a 16-bit mono WAV of the same slot.
        iq = _synth_iq(72000)
        d = self.a.root / "6m" / "20261213"
        d.mkdir(parents=True)
        write_iq_wav(d / "261213_000000.wav", iq, 12000, 50260000)
        (d / "261213_000000.json").write_bytes(b"{" + b" " * 98 + b"}")
        wav = self.root / "s16.wav"
        write_wav(wav, iq_to_usb_audio(iq), 12000)
        iq_size = (d / "261213_000000.wav").stat().st_size
        self.assertEqual(iq_size, 46 + 72000 * 8)
        self.assertGreater(iq_size, 3.9 * wav.stat().st_size)
        rc, out, err = self._totals(json=True)
        self.assertEqual(rc, 0, err)
        j = json.loads(out)
        self.assertEqual(j["total_bytes"], iq_size + 100)
        self.assertAlmostEqual(j["zenodo_fraction"], (iq_size + 100) / 50e9)
