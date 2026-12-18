"""A configured radiod_lifetime_frames of 0 sends an explicit LIFETIME 0.

ka9q-radio PR #316 gives a dynamic channel created without a LIFETIME
tag a 20 s default.  A configured 0 used to map to ``lifetime=None``,
so ka9q-python sent no tag.  0 must reach ka9q-python as the integer 0
(radiod's "never expires") and must not register a keep-alive.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = str(REPO_ROOT / "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from meteor_scatter.core.receiver_manager import ReceiverManager


def _attach(lifetime_frames: int):
    rx = ReceiverManager(
        config={"paths": {}, "station": {}, "processing": {}},
        radiod_block={"status": "test.local"},
        spool_root=Path("/tmp/ms-test-spool"),
        log_dir=Path("/tmp/ms-test-log"),
        radiod_lifetime_frames=lifetime_frames,
    )
    control = mock.Mock()
    control.ensure_channel.return_value = SimpleNamespace(
        multicast_address="239.1.1.1", port=5004, ssrc=1)
    rx._control = control
    sink = mock.Mock(frequency_hz=50_260_000, preset="usb",
                     sample_rate=12000, encoding=4, capture="audio")
    multi = mock.Mock()
    multi.add_channel.return_value = SimpleNamespace(ssrc=1)
    with mock.patch("ka9q.MultiStream", return_value=multi):
        rx._add_sink_to_multi(sink, {})
    return rx, control, multi


class LifetimeExplicitZeroTests(unittest.TestCase):

    def test_zero_sends_explicit_lifetime_zero(self):
        _, control, multi = _attach(0)
        self.assertEqual(control.ensure_channel.call_args.kwargs["lifetime"], 0)
        self.assertEqual(multi.add_channel.call_args.kwargs["lifetime"], 0)

    def test_zero_registers_no_keepalive(self):
        rx, _, _ = _attach(0)
        self.assertEqual(rx.lifetime_entries, [])

    def test_finite_lifetime_registers_keepalive(self):
        rx, control, multi = _attach(6000)
        self.assertEqual(control.ensure_channel.call_args.kwargs["lifetime"], 6000)
        self.assertEqual(multi.add_channel.call_args.kwargs["lifetime"], 6000)
        self.assertEqual(rx.lifetime_entries, [(multi, 1)])


if __name__ == "__main__":
    unittest.main()
