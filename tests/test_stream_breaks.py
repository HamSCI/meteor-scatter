"""A stream break re-anchors the slot clock on the delivery that opens it.

ka9q-python's stream-break contract (3.31) marks a delivery that does not
continue the last one as a new epoch (``epoch_start``, ``epoch_reason``); on
3.30 the same break shows only as a STREAM_INTERRUPTION gap in
``batch_gaps``.  meteor-scatter ignored both.  After a backward RTP jump with
no drop, SlotClock kept its high-water ahead, so nothing was harvested until
the new stream passed the old one -- up to 24.8 h at 12 kHz -- while the
recovery ladder, reading ``delivered``, saw health (client audit 2026-11-29,
2.4 item 4).
"""

import unittest
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import List, Optional
from unittest import mock

import numpy as np

from tests.test_stream_anchoring import (
    SR, _FakeChannelInfo, _NoAuthority, _cleanup_sink, _make_sink)


@dataclass
class _Q:
    last_rtp_timestamp: int = 0
    total_samples_delivered: int = 0
    first_rtp_timestamp: int = 0
    delivered_rtp_start: Optional[int] = None
    batch_gaps: List[object] = field(default_factory=list)
    epoch: int = 1
    epoch_reason: str = "start"
    epoch_start: bool = False


def _gap(source):
    return SimpleNamespace(source=SimpleNamespace(value=source), duration_samples=0)


class TestStreamBreaks(unittest.TestCase):

    def setUp(self):
        self.sink = _make_sink(authority_reader=_NoAuthority())
        self.sink.set_channel_info(_FakeChannelInfo())
        self.addCleanup(_cleanup_sink, self.sink)
        self.n = SR // 2

    def _feed(self, q):
        with mock.patch("ka9q.rtp_to_utc", return_value=1_700_000_500.0), \
             mock.patch("hamsci_dsp.timing.time.time", return_value=1_700_000_500.0):
            self.sink.on_samples(np.zeros(self.n, dtype=np.float32), q)

    def _anchor_at(self, first):
        self._feed(_Q(last_rtp_timestamp=first + self.n, delivered_rtp_start=first,
                      epoch_start=True))
        self.assertEqual(self.sink._anchor_rtp, first)

    def test_a_backward_epoch_reanchors_on_its_first_delivery(self):
        # mutation check: drop the break test, and the old anchor stays
        self._anchor_at(5_000_000)
        back = 4_000_000
        self._feed(_Q(last_rtp_timestamp=back + self.n, delivered_rtp_start=back,
                      epoch=2, epoch_reason="rtp_backward", epoch_start=True))
        self.assertEqual(self.sink._anchor_rtp, back)
        self.assertEqual(self.sink.stream_breaks, 1)

    def test_a_stream_interruption_gap_reanchors_on_ka9q_python_3_30(self):
        self._anchor_at(5_000_000)
        back = 4_000_000
        q = SimpleNamespace(last_rtp_timestamp=back + self.n,
                            total_samples_delivered=0, first_rtp_timestamp=0,
                            batch_gaps=[_gap("stream_interruption")])
        self._feed(q)
        self.assertEqual(self.sink._anchor_rtp, back)

    def test_a_filled_loss_keeps_the_anchor(self):
        self._anchor_at(5_000_000)
        nxt = 5_000_000 + self.n
        self._feed(_Q(last_rtp_timestamp=nxt + self.n, delivered_rtp_start=nxt,
                      batch_gaps=[_gap("network_loss")]))
        self.assertEqual(self.sink._anchor_rtp, 5_000_000)
        self.assertEqual(self.sink.stream_breaks, 0)

    def test_labels_come_from_the_first_delivered_sample(self):
        # last_rtp_timestamp runs ahead while the resequencer holds packets;
        # delivered_rtp_start names the batch's first sample.
        first = 5_000_000
        with mock.patch.object(self.sink._ring, "push") as push:
            self._feed(_Q(last_rtp_timestamp=first + self.n + 960,
                          delivered_rtp_start=first, epoch_start=True))
            self._feed(_Q(last_rtp_timestamp=first + 2 * self.n + 960,
                          delivered_rtp_start=first + self.n))
        self.assertEqual(self.sink._anchor_rtp, first)
        self.assertEqual(push.call_args_list[1][0][1], self.n)

    def test_without_delivered_rtp_start_the_last_packet_labels(self):
        first = 5_000_000
        self._feed(_Q(last_rtp_timestamp=first + self.n))
        self.assertEqual(self.sink._anchor_rtp, first)


if __name__ == "__main__":
    unittest.main()
