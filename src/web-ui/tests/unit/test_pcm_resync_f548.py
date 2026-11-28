"""F-548: PCM relay frame re-sync, and channel count from the deployment.

On the Pi the web UI read the pcm-bridge stream as 2 channels
(PI4AUDIO_PCM_CHANNELS unset) while pcm-bridge sent 8. Every frame size
was wrong, and the relay re-synced one byte at a time with a log.warning
per byte: that pinned uvicorn at ~90% CPU and the UI showed "connection
lost" (worker-5 WU1, 2026-11-28). Now the relay jumps to the next
plausible v2 header in one step and logs ONCE per lost-sync episode.

Run:
    cd src/web-ui
    python -m pytest tests/unit/test_pcm_resync_f548.py -v
"""

import logging
import threading
import time
from unittest.mock import patch

from tests.unit.test_pcm_mode2 import _build_pcm_frame, _free_port, _start_fake_pcm_bridge

HEARTBEAT = bytes([2]) + bytes(23)


class TestNextV2Header:
    def _f(self, buf, start=1):
        from app.main import _next_v2_header
        return _next_v2_header(bytearray(buf), start)

    def test_finds_header_after_garbage(self):
        frame = _build_pcm_frame(256, 8, fill_value=0.5)
        assert self._f(b"\x11" * 37 + frame) == 37

    def test_heartbeat_is_a_valid_header(self):
        assert self._f(b"\x00" * 5 + HEARTBEAT) == 5

    def test_implausible_frame_count_is_skipped(self):
        bad = bytes([2, 0, 0, 0]) + (9000).to_bytes(4, "little")
        good = _build_pcm_frame(16, 2)
        assert self._f(b"\x01" + bad + good) == 1 + len(bad)

    def test_no_header_keeps_only_a_possible_prefix(self):
        buf = b"\x07" * 100
        assert self._f(buf) == len(buf) - 3


class _FakeWS:
    """Collects what the relay forwards (stands in for the browser WebSocket)."""
    def __init__(self):
        self.sent = []

    async def send_bytes(self, b):
        self.sent.append(b)


def _relay(frames, channels, caplog):
    """Run the production relay coroutine against a fake pcm-bridge that sends the frames and closes.
    The relay returns when the TCP stream ends. Returns (forwarded messages, lost-sync warnings, seconds)."""
    import asyncio
    import app.main as m
    port = _free_port()
    ready = threading.Event()
    _start_fake_pcm_bridge("127.0.0.1", port, frames, ready)
    ready.wait(timeout=5)
    ws = _FakeWS()
    t0 = time.monotonic()
    with caplog.at_level(logging.INFO, logger="app.main"), patch("app.main.PCM_CHANNELS", channels):
        asyncio.run(asyncio.wait_for(m._pcm_tcp_relay(ws, "127.0.0.1", port, "monitor"), timeout=30))
    lost = [r for r in caplog.records if "lost frame sync" in r.getMessage()]
    return ws.sent, lost, time.monotonic() - t0


class TestRelayResync:
    def test_garbage_then_frames_one_warning(self, caplog):
        frame = _build_pcm_frame(256, 8, fill_value=0.5)
        got, lost, _ = _relay([b"\x11" * 4000, frame, HEARTBEAT, frame], 8, caplog)
        assert got[0] == frame and got[1] == HEARTBEAT and got[2] == frame
        assert len(lost) == 1, [r.getMessage() for r in lost]
        assert any("frame sync regained" in r.getMessage() and "4000 bytes" in r.getMessage()
                   for r in caplog.records)

    def test_8ch_stream_read_as_2ch_is_bounded(self, caplog):
        """The WU1 case: 8-channel frames, relay configured for 2. The old relay logged one warning
        per skipped byte (~6000 per frame); now at most one per frame, and it finishes promptly."""
        frames = [_build_pcm_frame(256, 8, fill_value=0.5) for _ in range(50)]
        _, lost, secs = _relay(frames, 2, caplog)
        assert 1 <= len(lost) <= len(frames), len(lost)
        assert secs < 10, secs

    def test_matching_channels_no_warning(self, caplog):
        frames = [_build_pcm_frame(256, 8, fill_value=0.5) for _ in range(20)]
        got, lost, _ = _relay(frames, 8, caplog)
        assert got == frames
        assert lost == []
