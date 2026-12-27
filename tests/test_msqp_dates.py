"""Recordings are kept during a Meteor Scatter QSO Party only; spots never depend on it."""
import json
from datetime import datetime, timezone

import pytest

from meteor_scatter.config import get_msqp
from meteor_scatter.core.msqp import MsqpRuntime
from meteor_scatter.core.wav import WavStats
from meteor_scatter.msqp_dates import PartySchedule, parse_party


def utc(text):
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp()


@pytest.mark.parametrize("when,wanted", [
    ("2027-01-02T23:59:45", False), ("2027-01-03T00:00:00", True),
    ("2027-01-05T23:59:45", True), ("2027-01-06T00:00:00", False),
    ("2026-12-13T00:00:00", True), ("2026-12-27T17:00:00", False)])
def test_party_days_are_inclusive_utc_days(when, wanted):
    assert PartySchedule().wanted(utc(when)) is wanted


def test_always_and_never_ignore_the_dates():
    party, quiet = utc("2027-01-04T12:00:00"), utc("2027-03-01T12:00:00")
    assert [PartySchedule("always").wanted(t) for t in (party, quiet)] == [True, True]
    assert [PartySchedule("never").wanted(t) for t in (party, quiet)] == [False, False]


def test_a_station_adds_a_party_beside_the_known_ones():
    s = PartySchedule("party", ["2027-05-05/2027-05-07"])
    assert s.wanted(utc("2027-05-07T23:59:45")) and s.wanted(utc("2027-01-03T00:00:00"))
    assert s.next_party(utc("2027-02-01T00:00:00")) == "2027-05-05/2027-05-07"


def test_next_party_names_the_one_running_then_none():
    s = PartySchedule()
    assert s.next_party(utc("2026-12-27T00:00:00")) == "2027-01-03/2027-01-05"
    assert s.next_party(utc("2027-01-05T23:00:00")) == "2027-01-03/2027-01-05"
    assert "is on now" in s.describe(utc("2027-01-05T23:00:00"))
    assert "comes next" in s.describe(utc("2026-12-27T00:00:00"))
    assert s.next_party(utc("2027-01-06T00:00:00")) is None
    assert "no later party date known" in s.describe(utc("2027-01-06T00:00:00"))


@pytest.mark.parametrize("bad", ["2027-01-03", "2027-01-05/2027-01-03", "Jan 3/Jan 5", 5,
                                 "2027-01-03/2028-01-05", "2027-01-01/2027-02-01"])
def test_a_bad_range_is_refused(bad):
    with pytest.raises(ValueError):
        parse_party(bad)
    with pytest.raises(ValueError, match="msqp.parties"):
        get_msqp({"msqp": {"parties": [bad]}})


def test_config_defaults_and_refusals():
    m = get_msqp({})
    assert (m["archive_when"], m["parties"]) == ("party", [])
    with pytest.raises(ValueError, match="archive_when"):
        get_msqp({"msqp": {"archive_when": "sometimes"}})
    with pytest.raises(ValueError, match="msqp.parties"):
        get_msqp({"msqp": {"parties": "2027-01-03/2027-01-05"}})


def _decode(tmp_path, slot, **msqp):
    cfg = get_msqp({"msqp": {"archive_dir": str(tmp_path / "a"), **msqp}})
    rt = MsqpRuntime(cfg, "t", "AC0G", spool_root=tmp_path)
    ch = rt.channel(50260000, reporter_id="AC0G", scale_db=None, noise_cal_dbfs=None)
    wav = tmp_path / "x.wav"
    wav.write_bytes(b"\0" * 64)
    ch.on_slot(slot, WavStats(0.0, 0, -80.0))
    kept = ch.on_decoded(wav, slot, 12000, WavStats(0.0, 0, -80.0), [{"message": "x"}])
    return rt, ch, wav, kept


def test_outside_a_party_nothing_is_kept_and_nothing_failed(tmp_path):
    rt, ch, wav, kept = _decode(tmp_path, utc("2027-02-01T00:00:00"))
    assert kept is False and wav.exists()                    # the SlotWorker deletes it
    assert list((tmp_path / "a").rglob("*.wav")) == []
    assert (ch.archived, ch.archive_failures) == (0, 0)
    assert (tmp_path / "noise-50260000.txt").exists()        # the noise watch runs all year


def test_in_a_party_or_when_always_the_recording_is_kept(tmp_path):
    for i, (slot, opts) in enumerate([("2027-01-03T00:00:00", {}),
                                      ("2027-02-01T00:00:00", {"archive_when": "always"}),
                                      ("2027-02-01T00:00:00",
                                       {"parties": ["2027-02-01/2027-02-01"]})]):
        d = tmp_path / str(i)
        d.mkdir()
        _, ch, _, kept = _decode(d, utc(slot), **opts)
        assert kept is True and ch.archived == 1


def test_state_says_whether_recordings_are_kept(tmp_path, monkeypatch):
    rt, *_ = _decode(tmp_path, utc("2027-01-03T00:00:00"))
    for now, keeping, nxt in [("2027-01-02T12:00:00", False, "2027-01-03/2027-01-05"),
                              ("2027-01-03T12:00:00", True, "2027-01-03/2027-01-05"),
                              ("2027-01-06T12:00:00", False, None)]:
        monkeypatch.setattr("meteor_scatter.core.msqp.time.time", lambda: utc(now))
        rt.write_state(tmp_path / "s.json")
        st = json.loads((tmp_path / "s.json").read_text())
        assert (st["archive_when"], st["keeping_recordings"], st["next_party"]) == (
            "party", keeping, nxt)
