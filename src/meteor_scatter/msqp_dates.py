"""When a Meteor Scatter QSO Party runs, and so when decoded recordings are kept.

The organisers announce each party (hamsci.org).  Add its first and last UTC day here when they
do; a station can add one sooner with [msqp] parties.  Spots never depend on this file.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Iterable, Optional

ARCHIVE_WHEN = ("party", "always", "never")

# (first UTC day, last UTC day), both included.
KNOWN_PARTIES: tuple[tuple[date, date], ...] = (
    (date(2026, 12, 13), date(2026, 12, 15)),   # Geminids
    (date(2027, 1, 3), date(2027, 1, 5)),       # Quadrantids
)

MAX_PARTY_DAYS = 31      # a longer range is a typing error, and would fill the archive


def parse_party(text: str) -> tuple[date, date]:
    """"2027-01-03/2027-01-05" as (first day, last day).  ValueError when it is not that."""
    if not isinstance(text, str) or text.count("/") != 1:
        raise ValueError(f'a party reads "2027-01-03/2027-01-05"; got {text!r}')
    try:
        first, last = (datetime.strptime(p.strip(), "%Y-%m-%d").date() for p in text.split("/"))
    except ValueError:
        raise ValueError(f'a party reads "2027-01-03/2027-01-05"; got {text!r}') from None
    if last < first:
        raise ValueError(f"a party ends before it starts: {text!r}")
    if last - first >= timedelta(days=MAX_PARTY_DAYS):
        raise ValueError(f"a party runs longer than {MAX_PARTY_DAYS} days: {text!r}")
    return first, last


class PartySchedule:
    """Says whether a slot's recording is wanted.  Decides by the slot's own start time, so a
    slot decoded just after midnight still belongs to the day it was recorded."""

    def __init__(self, when: str = "party", extra: Iterable[str] = ()):
        if when not in ARCHIVE_WHEN:
            raise ValueError(f"archive_when must be one of {ARCHIVE_WHEN}; got {when!r}")
        self.when = when
        self.parties = sorted(set(KNOWN_PARTIES) | {parse_party(t) for t in extra})

    def in_party(self, utc: float) -> bool:
        day = datetime.fromtimestamp(utc, timezone.utc).date()
        return any(first <= day <= last for first, last in self.parties)

    def wanted(self, slot_start_utc: float) -> bool:
        if self.when == "party":
            return self.in_party(slot_start_utc)
        return self.when == "always"

    def next_party(self, utc: float) -> Optional[str]:
        """The party running at utc, else the next one; None when no later date is known."""
        day = datetime.fromtimestamp(utc, timezone.utc).date()
        for first, last in self.parties:
            if day <= last:
                return f"{first}/{last}"
        return None

    def describe(self, utc: float) -> str:
        if self.when == "always":
            return "keeping every decoded recording"
        if self.when == "never":
            return "keeping no recordings"
        nxt = self.next_party(utc)
        if nxt is None:
            return "keeping recordings during an MSQP only; no later party date known"
        return (f"keeping recordings during an MSQP only; party {nxt} UTC "
                f"{'is on now' if self.in_party(utc) else 'comes next'}")
