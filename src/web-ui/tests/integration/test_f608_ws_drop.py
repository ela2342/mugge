"""Browser tests for F-608: a silent /ws/system (AE r3 43091753, O1 + O3).

/ws/system sends at least once a second (ws_system.py _HEARTBEAT_S = 1.0;
mock mode every 1.0 s). When no frame arrives for 3 s, app.js (checked
every 1 s):
    - O1: shows the "Connection lost" overlay; the F-134 force-close and
      reconnect stay at 10 s, so the socket is not closed at 3 s;
    - O3: sends one synthetic gate "unknown" to the gate consumers, so the
      gate banner, the status-bar MUTE and the Config Output line (F-609)
      show their existing UNKNOWN states (MUTE then runs the real mute).
The first fresh frame restores all of them.

The socket stays open while its frames are dropped by an init script
(``WS_SYSTEM_PAUSE``): the silent-socket case, not a hard close.
"""

import re

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.browser

UI_TIMEOUT_MS = 5_000

BANNER_CLOSED = "MUTED — no audio output"  # F-609
LABEL_MUTED = "MUTED · Apply venue levels…"
BANNER_UNKNOWN = ("AUDIO STATE UNKNOWN: outputs may be live. Press MUTE. If "
                  "that fails, turn the amps and IEM/headphone feeds off.")

# Drops /ws/system frames while window.__pauseSystem is true.
WS_SYSTEM_PAUSE = """
() => {
    window.__pauseSystem = false;
    window.__systemSockets = 0;
    const Orig = window.WebSocket;
    window.WebSocket = function (url, protocols) {
        if (String(url).includes("/ws/system")) window.__systemSockets++;
        return protocols === undefined ? new Orig(url) : new Orig(url, protocols);
    };
    window.WebSocket.prototype = Orig.prototype;
    Object.assign(window.WebSocket, {CONNECTING: 0, OPEN: 1, CLOSING: 2, CLOSED: 3});
    const desc = Object.getOwnPropertyDescriptor(WebSocket.prototype, "onmessage");
    Object.defineProperty(WebSocket.prototype, "onmessage", {
        configurable: true,
        get() { return desc.get.call(this); },
        set(fn) {
            if (!fn || !this.url.includes("/ws/system")) {
                desc.set.call(this, fn);
                return;
            }
            desc.set.call(this, function (ev) {
                if (window.__pauseSystem) return;
                window.__lastFrameAt = Date.now();
                return fn.call(this, ev);
            });
        }
    });
    // When the overlay first turns visible (the F-608 stale mark).
    document.addEventListener("DOMContentLoaded", () => {
        const o = document.getElementById("reconnect-overlay");
        new MutationObserver(() => {
            if (o.classList.contains("visible") && !window.__lostAt)
                window.__lostAt = Date.now();
        }).observe(o, {attributes: true});
    });
}
"""

# Timer jitter allowed on top of the 3-4 s window.
JITTER_MS = 300

_VISIBLE_RE = re.compile(r"\bvisible\b")


@pytest.fixture()
def pg(browser, mock_server):
    context = browser.new_context()
    context.add_init_script(script=f"({WS_SYSTEM_PAUSE})();")
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.goto(mock_server)
    page.wait_for_function(
        "document.getElementById('sb-dsp-state').textContent !== '--'",
        timeout=UI_TIMEOUT_MS)
    yield page
    context.close()
    assert not errors, f"uncaught page errors: {errors}"


def _displays(page):
    return (page.locator("#gate-banner .gate-banner-text"),
            page.locator('[data-testid="panic-button"]'),
            page.locator("#cfg-output-line"),
            page.locator("#reconnect-overlay"))


def _expect_closed(page):
    banner, panic, ind, overlay = _displays(page)
    expect(banner).to_have_text(BANNER_CLOSED, timeout=UI_TIMEOUT_MS)
    expect(panic).to_have_text(LABEL_MUTED, timeout=UI_TIMEOUT_MS)
    expect(ind).to_contain_text("MUTED", timeout=UI_TIMEOUT_MS)
    expect(overlay).not_to_have_class(_VISIBLE_RE, timeout=UI_TIMEOUT_MS)


def _system_sockets(page):
    """How many /ws/system sockets this page has opened."""
    return page.evaluate("window.__systemSockets")


def _pause(page, on):
    # The overlay also shows while the page first connects: time from here.
    page.evaluate("v => { window.__lostAt = 0; window.__pauseSystem = v; }", on)


class TestSilentSystemSocket:

    def test_unknown_and_overlay_within_4s_then_restored(self, pg):
        pg.locator('.nav-tab[data-view="config"]').click()
        _expect_closed(pg)
        banner, panic, ind, overlay = _displays(pg)

        _pause(pg, True)
        # 3 s after the last frame, checked every 1 s: the mark falls 3-4 s
        # after the last frame (at most 5 s after the pause).
        expect(overlay).to_have_class(_VISIBLE_RE, timeout=5_000 + JITTER_MS)
        lost_after = pg.evaluate("window.__lostAt - window.__lastFrameAt")
        assert 3_000 <= lost_after <= 4_000 + JITTER_MS, (
            f"overlay {lost_after} ms after the last frame, not 3-4 s")
        expect(banner).to_have_text(BANNER_UNKNOWN, timeout=500)
        expect(panic).to_have_text("MUTE", timeout=500)
        expect(panic).not_to_have_class(re.compile(r"\boc-muted\b"))
        expect(ind).to_contain_text("UNKNOWN", timeout=500)
        expect(ind).to_have_class(re.compile(r"\bc-danger\b"))

        _pause(pg, False)
        _expect_closed(pg)

    def test_no_force_close_at_the_3s_mark(self, pg):
        """O1: the 3 s mark only changes the display; F-134 closes at 10 s."""
        _expect_closed(pg)
        assert _system_sockets(pg) == 1
        _pause(pg, True)
        expect(pg.locator("#reconnect-overlay")).to_have_class(
            _VISIBLE_RE, timeout=5_000 + JITTER_MS)
        pg.wait_for_timeout(2_000)
        assert _system_sockets(pg) == 1, "/ws/system reconnected before 10 s"
        _pause(pg, False)
        expect(pg.locator("#reconnect-overlay")).not_to_have_class(
            _VISIBLE_RE, timeout=UI_TIMEOUT_MS)


class TestMuteAboveOverlay:
    """UX + AE 03c9d09c: with the overlay up, MUTE alone stays clickable."""

    def test_mute_clickable_and_sends_the_mute(self, pg):
        _pause(pg, True)
        overlay, panic = pg.locator("#reconnect-overlay"), _displays(pg)[1]
        expect(overlay).to_have_class(_VISIBLE_RE, timeout=5_000 + JITTER_MS)
        expect(panic).to_have_text("MUTE", timeout=500)
        # A real click (Playwright fails it if anything covers the button).
        with pg.expect_request(lambda r: r.url.endswith("/api/v1/audio/mute")
                               and r.method == "POST"):
            panic.click(timeout=2_000)

    def test_everything_else_stays_under_the_overlay(self, pg):
        _pause(pg, True)
        expect(pg.locator("#reconnect-overlay")).to_have_class(
            _VISIBLE_RE, timeout=5_000 + JITTER_MS)
        top = pg.evaluate("""() => ['.nav-tab[data-view="config"]', '#sb-mode',
                                    '#sb-lim-L', '#sb-clip'].map(sel => {
            const r = document.querySelector(sel).getBoundingClientRect();
            const el = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
            return [sel, el && el.closest('#reconnect-overlay') !== null];
        })""")
        assert all(covered for _, covered in top), top

