"""A radiod that ran for hours restarts and the recorder keeps running.

KJ6MKI 2026-12-16: the new radiod counts samples from zero, so its first
clock pair put the recorder's old anchor sample 4 h 13 m ahead (the old
radiod's uptime).  The slot grid jumped with it, and two cycles still in the
ring, 218 spots, were stamped 4 h 13 m in the future.
"""
import time
import unittest
from types import SimpleNamespace

import numpy as np
from ka9q.discovery import ChannelInfo

from tests.test_stream_anchoring import SR, _NoAuthority, _cleanup_sink, _make_sink

HALF = SR // 2


def _gps_ns(utc):
    return int((utc - 315964800 + 18) * 1e9)


class RestartOfAnOldRadiod(unittest.TestCase):

    def _running(self, uptime_s):
        """A sink fed up to now by a radiod that has run for uptime_s."""
        sink = _make_sink(authority_reader=_NoAuthority())
        self.addCleanup(_cleanup_sink, sink)
        now = time.time()
        first = int((uptime_s - 50) * SR)
        ci = ChannelInfo(ssrc=1, preset="usb", sample_rate=SR, frequency=28.145e6, snr=0.0,
                         multicast_address="239.1.2.3", port=5004)
        ci.update_anchor(_gps_ns(now), int(uptime_s * SR))
        sink.set_channel_info(ci)
        forked = []
        sink._slot_worker._fork_decoder = lambda wav, start: forked.append(start)
        for i in range(100):
            self._feed(sink, first + i * HALF)
        self.assertAlmostEqual(sink.anchor.utc, now - 50, delta=0.1)
        sink._slot_worker._tick()
        self.assertTrue(forked, "the old radiod's slots decode")
        return sink, ci, forked

    def _feed(self, sink, rtp, **kw):
        sink.on_samples(np.ones(HALF, dtype=np.float32), SimpleNamespace(
            last_rtp_timestamp=rtp + HALF, delivered_rtp_start=rtp, batch_gaps=[], **kw))

    def _restart(self, uptime_s):
        sink, ci, forked = self._running(uptime_s)
        del forked[:]
        now = time.time()
        ci.update_anchor(_gps_ns(now), 2400)      # the new radiod, 0.2 s old
        for _ in range(4):
            sink._slot_worker._tick()
        late = [s for s in forked if s + 15 > time.time() + 5]
        self.assertEqual(late, [], "a cycle later than now was decoded")
        self._feed(sink, 2400, epoch_start=True, epoch_reason="rtp_backward")
        self.assertAlmostEqual(sink.anchor.utc, now, delta=0.5)

    def test_hours_old(self):
        self._restart(4 * 3600 + 13 * 60)

    def test_under_a_minute_old(self):
        # The step is short, so the first slots after it are still in the ring.
        self._restart(52)


if __name__ == "__main__":
    unittest.main()
