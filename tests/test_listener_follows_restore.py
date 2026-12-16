"""After a radiod restart the status listener must refresh the ChannelInfo the
sink now holds, not the one it held before."""
from __future__ import annotations

import sys
import threading
import types
import unittest
from pathlib import Path
from unittest import mock
from unittest.mock import MagicMock

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from meteor_scatter.core.receiver_manager import ReceiverManager


class ListenerFollowsRestoreTests(unittest.TestCase):

    def _restored_callback(self, listener):
        rx = ReceiverManager(config={"paths": {}, "station": {}, "processing": {}},
                             radiod_block={"status": "rx.local"},
                             spool_root=Path("/tmp/t-spool"), log_dir=Path("/tmp/t-log"),
                             radiod_lifetime_frames=0)
        rx._control = MagicMock()
        rx._control.ensure_channel.return_value = MagicMock(multicast_address="239.1.2.3",
                                                            port=5004)
        rx._status_listener = listener
        sink = MagicMock(frequency_hz=14_074_000, preset="usb", sample_rate=12000, encoding=4)
        ka9q = types.ModuleType("ka9q")
        ka9q.MultiStream = MagicMock(name="MultiStream")
        add = ka9q.MultiStream.return_value.add_channel
        add.return_value = MagicMock(ssrc=42)
        with mock.patch.dict(sys.modules, {"ka9q": ka9q}):
            rx._add_sink_to_multi(sink, {})
        return sink, add.call_args.kwargs["on_stream_restored"]

    def test_the_listener_refreshes_the_channel_the_sink_got_back(self):
        from ka9q.discovery import ChannelInfo
        from ka9q.status_listener import StatusListener, StatusListenerStats
        listener = StatusListener.__new__(StatusListener)
        listener._channels, listener._callbacks = {}, {}
        listener._wildcard_callbacks, listener._lock = [], threading.RLock()
        listener.stats = StatusListenerStats()
        sink, restored = self._restored_callback(listener)
        new = ChannelInfo(ssrc=42, preset="usb", sample_rate=12000, frequency=14.074e6,
                          snr=0.0, multicast_address="239.1.2.3", port=5004,
                          gps_time=10**18, rtp_timesnap=100)
        restored(new)
        sink.on_stream_restored.assert_called_once_with(new)
        listener._apply_update(42, {"ssrc": 42}, 10**18 + 10**9, 12100)
        self.assertEqual(new.get_anchor(), (10**18 + 10**9, 12100))

    def test_a_listener_fault_never_blocks_recovery(self):
        listener = MagicMock()
        sink, restored = self._restored_callback(listener)
        listener.register_channel.side_effect = RuntimeError("boom")
        new = MagicMock(ssrc=43)
        restored(new)
        sink.on_stream_restored.assert_called_once_with(new)

    def test_without_a_listener_the_sink_still_hears(self):
        sink, restored = self._restored_callback(None)
        restored(None)
        sink.on_stream_restored.assert_called_once_with(None)


if __name__ == "__main__":
    unittest.main()
