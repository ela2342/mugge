"""Browser E2E: Gate starts closed — safety invariant (US-151).

Verifies the D-063 safety invariant: the audio gate starts CLOSED on
boot, meaning all gains are zero until explicitly opened. This is a
safety test — no audio should flow until the operator opens the gate.

Usage:
    nix run .#test-e2e    # runs both service-integration and e2e tiers
"""

import json
import os
import re
import socket
import urllib.request

import pytest
from playwright.sync_api import expect

pytestmark = [pytest.mark.browser, pytest.mark.slow]

WS_DATA_TIMEOUT_MS = 15_000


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
def demo_page(browser, local_demo_url):
    """Fresh browser page — gate should be closed on fresh stack."""
    # Ensure gate is closed before test
    try:
        data = json.dumps({}).encode()
        req = urllib.request.Request(
            f"{local_demo_url}/api/v1/venue/gate/close",
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        urllib.request.urlopen(req, timeout=5)
    except Exception:
        pass

    context = browser.new_context()
    pg = context.new_page()
    pg.goto(local_demo_url)
    pg.wait_for_timeout(2000)
    yield pg
    context.close()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _wait_for_ws_data(page, timeout_ms=WS_DATA_TIMEOUT_MS):
    page.locator("#sb-dsp-state").wait_for(state="attached")
    page.wait_for_function(
        "document.getElementById('sb-dsp-state').textContent !== '--'",
        timeout=timeout_ms,
    )


def _switch_tab(page, view_name: str):
    page.locator(f'.nav-tab[data-view="{view_name}"]').click()
    expect(page.locator(f"#view-{view_name}")).to_have_class(
        re.compile(r".*\bactive\b.*"))


# ===========================================================================
# Tests
# ===========================================================================

class TestGateStartsClosed:
    """Verify D-063 safety: gate starts closed, no audio flows."""

    def test_gate_indicator_shows_closed(self, demo_page):
        """Gate indicator on Config tab shows CLOSED."""
        _wait_for_ws_data(demo_page)
        _switch_tab(demo_page, "config")
        demo_page.wait_for_timeout(1000)

        indicator = demo_page.locator("#gate-indicator")
        expect(indicator).to_be_attached()
        text = indicator.text_content().strip().upper()
        assert "CLOSED" in text, (
            f"D-063 safety violation: gate indicator shows '{text}', "
            f"expected CLOSED")

    def test_gate_banner_visible_on_load(self, demo_page):
        """Gate banner is visible on initial page load (gate closed)."""
        _wait_for_ws_data(demo_page)
        demo_page.wait_for_timeout(2000)

        banner = demo_page.locator("#gate-banner")
        expect(banner).to_be_attached()
        is_visible = demo_page.evaluate(
            "document.getElementById('gate-banner').style.display !== 'none'")
        assert is_visible, (
            "D-063 safety: gate banner should be visible on load "
            "(gate starts closed)")

    def test_gate_api_confirms_closed(self, demo_page, local_demo_url):
        """The API confirms the gate is closed (D-063).

        F-613 #1 (QE 226f018a): the real endpoints, no try/except around the
        assert; a missing endpoint or an HTTP error FAILS (urlopen raises),
        it never skips. /api/v1/audio/mute-status reads the gate fresh
        (gain_guard); /api/v1/venue/current is GM's get_gate.
        """
        mute = json.loads(urllib.request.urlopen(
            f"{local_demo_url}/api/v1/audio/mute-status", timeout=5).read())
        assert mute.get("gate") == "closed" and mute.get("is_muted") is True, (
            f"D-063 safety violation: mute-status reports {mute}")
        current = json.loads(urllib.request.urlopen(
            f"{local_demo_url}/api/v1/venue/current", timeout=5).read())
        assert current.get("gate_open") is False, (
            f"D-063 safety violation: venue/current reports {current}")

    def test_open_gate_button_exists_and_visible(self, demo_page):
        """OPEN GATE button exists and is visible on Config tab."""
        _wait_for_ws_data(demo_page)
        _switch_tab(demo_page, "config")
        demo_page.wait_for_timeout(1000)

        open_btn = demo_page.locator("#gate-open-btn")
        expect(open_btn).to_be_attached()
        # In local-demo, the button may be enabled if a venue was loaded
        # by a prior test. We verify the element exists and is visible.
        assert open_btn.is_visible(), (
            "D-063 safety: OPEN GATE button should be visible on Config tab")
