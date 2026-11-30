"""Browser E2E: Venue select and gate open/close through browser (US-146).

Verifies that venue selection and audio gate operations work through
the browser UI, not just via API.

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

from fixtures.backend import SILENT_AFTER_OPEN_GAIN_NODES

pytestmark = [pytest.mark.browser, pytest.mark.slow]

VENUE_NAME = "local-demo"
WS_DATA_TIMEOUT_MS = 15_000
GATE_TIMEOUT_MS = 10_000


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
def config_page(browser, local_demo_url):
    """Fresh browser page on the Config tab."""
    context = browser.new_context()
    pg = context.new_page()
    pg.goto(local_demo_url)
    pg.wait_for_timeout(2000)
    pg.locator('.nav-tab[data-view="config"]').click()
    expect(pg.locator("#view-config")).to_have_class(
        re.compile(r".*\bactive\b.*"))
    pg.wait_for_timeout(1000)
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


def _api_post(base_url, path, body=None, timeout=10):
    data = json.dumps(body or {}).encode()
    req = urllib.request.Request(
        f"{base_url}{path}",
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    resp = urllib.request.urlopen(req, timeout=timeout)
    return json.loads(resp.read())


# ===========================================================================
# Tests
# ===========================================================================

class TestVenueSelection:
    """Verify venue selection works through the browser."""

    def test_venue_dropdown_populated(self, config_page):
        """Venue dropdown has options from the seeded config."""
        _wait_for_ws_data(config_page)
        config_page.wait_for_timeout(2000)
        select = config_page.locator("#venue-select")
        options = select.locator("option")
        # Should have at least the placeholder + one venue
        assert options.count() >= 2, (
            f"Expected >= 2 venue options (incl placeholder), "
            f"got {options.count()}")

    def test_venue_apply_button_enables_on_select(self, config_page):
        """APPLY button enables when a venue is selected."""
        _wait_for_ws_data(config_page)
        config_page.wait_for_timeout(2000)
        select = config_page.locator("#venue-select")

        # Try to select the local-demo venue
        options = select.locator("option")
        found = False
        for i in range(options.count()):
            val = options.nth(i).get_attribute("value") or ""
            if val and val != "":
                select.select_option(val)
                found = True
                break
        if not found:
            # F-614 (QE e2988620, kind D): the stack ships venue profiles.
            pytest.fail("No venue options available", pytrace=False)

        config_page.wait_for_timeout(500)
        apply_btn = config_page.locator("#venue-apply-btn")
        expect(apply_btn).to_be_enabled()


class TestGateControls:
    """The output state through the browser (F-609: the Config tab shows a
    read-only Output line; the control is the status-bar button)."""

    def test_gate_starts_closed(self, config_page):
        """The Output line shows MUTED on initial load."""
        _wait_for_ws_data(config_page)
        line = config_page.locator("#cfg-output-line")
        expect(line).to_contain_text("MUTED", timeout=GATE_TIMEOUT_MS)
        assert line.text_content().startswith("MUTED"), line.text_content()

    def test_gate_open_close_via_api_reflected_in_browser(
            self, config_page, local_demo_url):
        """Gate state changes via API are reflected in the browser UI.

        A REAL check (no skip): the Config tab's Output line follows the gate
        state on /ws/system, so a change made elsewhere (here: the API) shows
        within seconds (the QE #93 C1 item; it skipped before because
        venue.js only reacted to gate events that never arrive)."""
        _wait_for_ws_data(config_page)

        # Select and open gate via API
        try:
            _api_post(local_demo_url, "/api/v1/venue/select",
                      {"venue": VENUE_NAME})
            _api_post(local_demo_url, "/api/v1/venue/gate/open")
        except Exception as exc:
            pytest.fail(f"Open Gate via the API failed: {exc}")

        # The indicator follows gate.state on /ws/system (GM polled about
        # every 0.5 s, pushed on change). Poll instead of a flat timeout.
        try:
            config_page.wait_for_function(
                """() => {
                    const el = document.getElementById('cfg-output-line');
                    return el && el.textContent.startsWith('PLAYING');
                }""",
                timeout=10_000,
            )
        except Exception:
            # Never leave the gate open for the next test (it made
            # TestGateOpenShowsVenueGains find the gate already open).
            try:
                _api_post(local_demo_url, "/api/v1/venue/gate/close")
            except Exception:
                pass
            pytest.fail("the Config tab's Output line did not show PLAYING "
                        "within 10 s of an API-made Open Gate")

        # Close gate via API
        try:
            _api_post(local_demo_url, "/api/v1/venue/gate/close")
        except Exception:
            pass

        try:
            config_page.wait_for_function(
                """() => {
                    const el = document.getElementById('cfg-output-line');
                    return el && el.textContent.startsWith('MUTED');
                }""",
                timeout=10_000,
            )
        except Exception:
            pytest.fail("the Config tab's Output line did not show MUTED "
                        "within 10 s of an API-made Close Gate")


def _api_get(base_url, path, timeout=10):
    resp = urllib.request.urlopen(f"{base_url}{path}", timeout=timeout)
    return json.loads(resp.read())


def _mult_to_db_text(mult):
    """Python twin of config.js multToDb() + " dB"."""
    import math
    if mult <= 0:
        return "-INF dB"
    db = 20 * math.log10(mult)
    if db <= -100:
        return "-INF dB"
    return f"{db:.1f} dB"


class TestGateOpenShowsVenueGains:
    """F-566 QE (b): after applying the venue levels on local-demo (F-609:
    the status-bar "MUTED · Apply venue levels…" + its confirm), the Config
    tab's gain readouts equal the venue's values (never a stale -INF)."""

    def test_open_gate_displays_venue_gains(self, config_page, local_demo_url):
        # Start from a closed gate whatever an earlier test left behind; the
        # venue select then reports gate_open false.
        _api_post(local_demo_url, "/api/v1/venue/gate/close")
        _wait_for_ws_data(config_page)
        detail = _api_get(local_demo_url,
                          f"/api/v1/venue/detail?name={VENUE_NAME}")
        expected = {ch["gain_node"]: _mult_to_db_text(ch["gain_mult"])
                    for ch in detail["channels"]}
        assert expected and all(v != "-INF dB" for v in expected.values()), (
            f"local-demo venue has no finite gains: {expected}")
        # D-124: a slot without its own speaker + amp data stays silent after
        # Open Gate (gain 0), whatever the venue says.
        for node in SILENT_AFTER_OPEN_GAIN_NODES:
            assert node in expected, (node, expected)
            expected[node] = "-INF dB"

        config_page.wait_for_function(
            "(v) => !!document.querySelector("
            "'#venue-select option[value=\"' + v + '\"]')",
            arg=VENUE_NAME, timeout=WS_DATA_TIMEOUT_MS)
        config_page.locator("#venue-select").select_option(VENUE_NAME)
        config_page.locator("#venue-apply-btn").click()
        expect(config_page.locator("#venue-status")).to_contain_text(
            "loaded", timeout=GATE_TIMEOUT_MS)
        btn = config_page.locator('[data-testid="panic-button"]')
        expect(btn).to_have_text("MUTED · Apply venue levels…",
                                 timeout=GATE_TIMEOUT_MS)
        btn.click()
        dialog = config_page.locator('[data-testid="apply-levels-dialog"]')
        expect(dialog).to_contain_text("Venue: " + VENUE_NAME,
                                       timeout=GATE_TIMEOUT_MS)
        confirm = config_page.locator('[data-testid="apply-levels-confirm"]')
        expect(confirm).to_be_enabled(timeout=GATE_TIMEOUT_MS)
        confirm.click()
        try:
            expect(dialog).to_have_count(0, timeout=GATE_TIMEOUT_MS)
            expect(btn).to_have_text("MUTE", timeout=GATE_TIMEOUT_MS)
            expect(config_page.locator("#cfg-output-line")).to_contain_text(
                "PLAYING", timeout=GATE_TIMEOUT_MS)
            config_page.wait_for_function(
                """(exp) => Object.entries(exp).every(([n, t]) => {
                    const el = document.getElementById('cfg-gain-value-' + n);
                    return el && el.textContent.trim() === t;
                })""",
                arg=expected, timeout=GATE_TIMEOUT_MS)
        except Exception:
            shown = config_page.evaluate(
                """(names) => Object.fromEntries(names.map(n => {
                    const el = document.getElementById('cfg-gain-value-' + n);
                    return [n, el ? el.textContent.trim() : null];
                }))""", list(expected))
            pytest.fail(f"displayed gains {shown} != venue gains {expected}")
        finally:
            try:
                _api_post(local_demo_url, "/api/v1/venue/gate/close")
            except Exception:
                pass
