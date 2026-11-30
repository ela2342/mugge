"""F-634: count the WebSocket frames the PAGE receives, per path.

A canvas test that only checks pixels passes on grid lines and background
with ZERO data frames (QE empty-capture audit 5a385b5b, item 5). These
helpers count the frames on the page's own sockets (Playwright's
websocket / framereceived events, no production code involved) so a canvas
test can FAIL unless data arrives and keeps arriving.

Use: ``from fixtures.ws_frames import install``; ``frames = install(page)`` BEFORE ``page.goto(...)``; then
``wait_increasing(page, frames, "/ws/pcm")``.
"""

import time

import pytest

# How long a stream may take to start, and the window in which it must
# deliver more frames (it must keep arriving, not just once).
START_TIMEOUT_S = 15.0
INCREASE_WINDOW_S = 3.0


class FrameCounts:
    """Frames received per WebSocket URL path (text and binary)."""

    def __init__(self):
        self.by_path = {}
        self.binary_by_path = {}

    def count(self, path: str, binary_only: bool = False) -> int:
        """Frames on exactly ``path`` (the query string ignored): "/ws/pcm"
        does not count "/ws/pcm/monitor" (the SPL socket)."""
        table = self.binary_by_path if binary_only else self.by_path
        return sum(n for p, n in table.items() if p.split("?", 1)[0] == path)


def install(page) -> FrameCounts:
    """Start counting frames on every WebSocket the page opens."""
    counts = FrameCounts()

    def on_ws(ws):
        url = ws.url
        path = url.split("://", 1)[-1]
        path = path[path.find("/"):] if "/" in path else path

        def on_frame(payload):
            counts.by_path[path] = counts.by_path.get(path, 0) + 1
            if isinstance(payload, (bytes, bytearray)):
                counts.binary_by_path[path] = counts.binary_by_path.get(path, 0) + 1

        ws.on("framereceived", on_frame)

    page.on("websocket", on_ws)
    return counts


def wait_increasing(page, counts: FrameCounts, path: str, *, binary_only: bool = False,
                    start_timeout_s: float = START_TIMEOUT_S,
                    window_s: float = INCREASE_WINDOW_S) -> int:
    """FAIL unless ``path`` delivers frames AND keeps delivering them.

    Waits (pumping the page's event loop) until at least one frame has
    arrived, then requires the count to grow again within ``window_s``.
    Returns the final count.
    """
    deadline = time.monotonic() + start_timeout_s
    while counts.count(path, binary_only) == 0:
        if time.monotonic() > deadline:
            pytest.fail(f"no {'binary ' if binary_only else ''}frames on {path} within "
                        f"{start_timeout_s:.0f} s (seen: {counts.by_path})", pytrace=False)
        page.wait_for_timeout(100)
    first = counts.count(path, binary_only)
    deadline = time.monotonic() + window_s
    while counts.count(path, binary_only) <= first:
        if time.monotonic() > deadline:
            pytest.fail(f"frames on {path} stopped after {first} (no more within "
                        f"{window_s:.0f} s)", pytrace=False)
        page.wait_for_timeout(100)
    return counts.count(path, binary_only)


# Drops every /ws/pcm frame before the page sees it, and the socket's
# frames too (the server never gets the connection): the negative control.
BLOCK_PCM_SCRIPT = """
(() => {
    const Real = window.WebSocket;
    window.WebSocket = function (url, protocols) {
        if (String(url).includes("/ws/pcm")) {
            url = String(url).replace("/ws/pcm", "/ws/pcm-blocked-by-test");
        }
        return protocols === undefined ? new Real(url) : new Real(url, protocols);
    };
    window.WebSocket.prototype = Real.prototype;
    for (const k of ["CONNECTING", "OPEN", "CLOSING", "CLOSED"]) {
        window.WebSocket[k] = Real[k];
    }
})();
"""
