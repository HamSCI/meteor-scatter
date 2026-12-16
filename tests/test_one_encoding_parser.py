"""Encoding names go through ka9q.parse_encoding, the one parser.

Private copies disagreed about "s16" and about unknown names, and a client
that guesses wrong reads floats as shorts.
"""
import re
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "src/meteor_scatter"


def test_no_private_table_of_encoding_names():
    copies = [str(p.relative_to(SOURCE)) for p in SOURCE.rglob("*.py")
              if re.search(r"""['"]s16[bl]e['"]\s*:""", p.read_text(), re.I)]
    assert not copies, f"use ka9q.parse_encoding instead: {copies}"
