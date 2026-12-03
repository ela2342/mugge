"""Browser E2E: Dashboard VU meters show live data (US-143).

Verifies that the level meter canvases on the dashboard view receive
monitoring data via /ws/monitoring and render non-zero pixels, proving
the signal path from level-bridge through the browser rendering pipeline.

Usage:
    nix run .#test-e2e    # runs both service-integration and e2e tiers
"""

import os
import re
import socket

import pytest
from playwright.sync_api import expect

from fixtures.backend import (  # noqa: F401  (fixtures)
    tone_on_sw_tap,
    virtual_gate_open,
)
from fixtures.ws_frames import install, wait_increasing

pytestmark = [pytest.mark.browser, pytest.mark.slow]

WS_DATA_TIMEOUT_MS = 15_000
RENDER_TIMEOUT_MS = 20_000


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _probe_server(url: str) -> bool:
    from urllib.parse import urlparse
    parsed = urlparse(url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 8080
    try:
        with socket.create_connection((host, port), timeout=2):
            return True
    except OSError:
        return False


@pytest.fixture(scope="module")
def local_demo_url(require_stack):
    url = os.environ.get("LOCAL_DEMO_URL", "http://localhost:8080")
    if not _probe_server(url):
        require_stack(
            f"Local-demo server not reachable at {url}. "
            f"Start it with: nix run .#local-demo")
    return url


@pytest.fixture()
def dashboard_page(browser, local_demo_url):
    """Fresh browser page on the dashboard tab (F-634: its WebSocket frames
    counted from before navigation)."""
    context = browser.new_context()
    pg = context.new_page()
    pg.ws_frames = install(pg)
    pg.goto(local_demo_url)
    pg.wait_for_timeout(2000)
    expect(pg.locator("#view-dashboard")).to_have_class(
        re.compile(r".*\bactive\b.*"))
    yield pg
    context.close()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _wait_for_ws_data(page, timeout_ms=WS_DATA_TIMEOUT_MS):
    """Wait until WebSocket delivers monitoring data (DSP state not '--')."""
    page.locator("#sb-dsp-state").wait_for(state="attached")
    page.wait_for_function(
        "document.getElementById('sb-dsp-state').textContent !== '--'",
        timeout=timeout_ms,
    )


def _meter_group_has_canvases(page, group_id):
    """Check that a meter group container has child canvas elements."""
    container = page.locator(f"#{group_id}")
    expect(container).to_be_attached()
    canvases = container.locator("canvas")
    return canvases.count()


def _any_meter_canvas_has_pixels(page, group_id, timeout_ms=RENDER_TIMEOUT_MS):
    """Wait until any canvas in a meter group has non-zero rendered pixels."""
    page.wait_for_function(
        """(groupId) => {
            const container = document.getElementById(groupId);
            if (!container) return false;
            const canvases = container.querySelectorAll('canvas');
            for (const c of canvases) {
                if (c.width === 0 || c.height === 0) continue;
                const ctx = c.getContext('2d');
                const data = ctx.getImageData(0, 0, c.width, c.height).data;
                for (let i = 3; i < data.length; i += 4) {
                    if (data[i] > 0) return true;
                }
            }
            return false;
        }""",
        arg=group_id,
        timeout=timeout_ms,
    )


# ===========================================================================
# Tests
# ===========================================================================

class TestDashboardVUMeters:
    """Verify VU meter canvases render live level data in the browser."""

    def test_main_meter_group_exists(self, dashboard_page):
        """MAIN meter group container is present."""
        expect(dashboard_page.locator("#meters-main")).to_be_attached()

    def test_main_meters_have_canvases(self, dashboard_page):
        """MAIN group has canvas elements (dynamically created by dashboard.js)."""
        _wait_for_ws_data(dashboard_page)
        count = _meter_group_has_canvases(dashboard_page, "meters-main")
        assert count >= 2, (
            f"Expected >= 2 meter canvases in MAIN group, got {count}")

    def test_main_meters_render_after_ws_data(self, tone_on_sw_tap, dashboard_page):
        """MAIN meters show the live tone, not just their drawn scale.

        F-634: the renderer draws gradients and scale marks on silence (and
        with ZERO frames), so pixels prove nothing. The page must receive
        /ws/monitoring frames continuously, and the MAIN dB readouts of the
        tone channels (the --tone stimulus on ch 1-2) must read a level, not
        "-inf" (as test_mute_browser_e2e does for CONV>OUT).
        """
        _wait_for_ws_data(dashboard_page)
        wait_increasing(dashboard_page, dashboard_page.ws_frames, "/ws/monitoring")
        dashboard_page.wait_for_function(
            "() => ['0', '1'].every(ch => {"
            " const el = document.getElementById('meters-main-db-' + ch);"
            " return el && el.textContent !== '' && el.textContent !== '-inf'"
            " && el.textContent !== '--'; })",
            timeout=RENDER_TIMEOUT_MS)
        _any_meter_canvas_has_pixels(dashboard_page, "meters-main")

    def test_app_meters_render(self, dashboard_page):
        """APP>CONV meters are drawn on live /ws/monitoring frames (F-634:
        the frames are counted; a drawn canvas alone proves nothing)."""
        _wait_for_ws_data(dashboard_page)
        wait_increasing(dashboard_page, dashboard_page.ws_frames, "/ws/monitoring")
        _any_meter_canvas_has_pixels(dashboard_page, "meters-app")

    def test_dspout_meters_render(self, dashboard_page):
        """CONV>OUT meters are drawn on live /ws/monitoring frames. With the
        gate closed their level is -inf by design, so only the frames are
        required here (test_mute_browser_e2e checks levels with it open)."""
        _wait_for_ws_data(dashboard_page)
        wait_increasing(dashboard_page, dashboard_page.ws_frames, "/ws/monitoring")
        _any_meter_canvas_has_pixels(dashboard_page, "meters-dspout")

    def test_spl_value_updates(self, virtual_gate_open, dashboard_page):
        """The SPL hero value reads a NUMBER from live mic PCM.

        F-634: "attached and visible" passed with no data at all. local-demo
        has the UMIK-1 room sim, so /ws/pcm/monitor must deliver frames and
        the hero must leave '--' for a numeric value. The room sim's input is
        the gated speaker outputs: with the gate closed the mic is digital
        zero and the hero stays '--' by design (spl-global.js skips rms 0;
        CI 46419378103), so the tone plays through the opened virtual gate.
        """
        _wait_for_ws_data(dashboard_page)
        wait_increasing(dashboard_page, dashboard_page.ws_frames, "/ws/pcm/monitor",
                        binary_only=True)
        spl = dashboard_page.locator("#spl-value")
        expect(spl).to_have_text(re.compile(r"^-?\d+(\.\d+)?$"), timeout=RENDER_TIMEOUT_MS)

    def test_lufs_elements_present(self, dashboard_page):
        """LUFS display elements (ST, INT, MOM) are present."""
        for lufs_id in ("lufs-short", "lufs-integrated", "lufs-momentary"):
            el = dashboard_page.locator(f"#{lufs_id}")
            expect(el).to_be_attached()
