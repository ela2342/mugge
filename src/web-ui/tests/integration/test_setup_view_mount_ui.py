"""US-184 phase 2: "What the setup does" mounted in the real page.

The whole index.html on the mock server, with GET /api/v1/setup-view answered
by page.route (a view in the shape setup_view.compute returns; the renderer
itself is covered by test_setup_view_ui.py).

    - the view sits at the top of Config > Audio Gate, drawn when Config opens
    - it re-reads on "pi-audio-gains-changed" (venue load, gate open/close,
      Activate) and on "pi-audio-setup-changed" (Deploy)
    - while Config is hidden an event only marks it stale; showing Config
      re-reads once
    - a slow earlier read never overwrites a later one
    - it only GETs
"""

import json

from playwright.sync_api import expect

from .test_setup_view_ui import view

UI_TIMEOUT_MS = 5_000
MOUNT = "#cfg-setup-view #setup-view-mount"


def _serve(page, seen, v=None):
    """Answer GET /api/v1/setup-view; record each request's method."""
    def handle(route):
        seen.append(route.request.method)
        body = v if v is not None else view("closed")
        route.fulfill(status=200, content_type="application/json", body=json.dumps(body))
    page.route("**/api/v1/setup-view", handle)


def _open_config(page):
    page.locator('.nav-tab[data-view="config"]').click()
    expect(page.locator("#view-config.active")).to_have_count(1, timeout=UI_TIMEOUT_MS)


def _open_other(page):
    page.locator('.nav-tab[data-view="dashboard"]').click()
    expect(page.locator("#view-config.active")).to_have_count(0, timeout=UI_TIMEOUT_MS)


def test_mount_sits_above_the_audio_gate_and_draws_on_config(page):
    seen = []
    _serve(page, seen)
    _open_config(page)
    box = page.locator(MOUNT + " .setup-view")
    expect(box).to_have_count(1, timeout=UI_TIMEOUT_MS)
    expect(box).to_have_attribute("data-gate", "closed")
    expect(box).to_contain_text("What the setup does")
    # The section comes before the gate controls in the same column.
    order = page.evaluate("""() => {
        const sv = document.getElementById('cfg-setup-view');
        const gate = document.getElementById('cfg-audio-gate');
        return sv.parentElement === gate.parentElement &&
            !!(sv.compareDocumentPosition(gate) & Node.DOCUMENT_POSITION_FOLLOWING);
    }""")
    assert order
    assert seen and set(seen) == {"GET"}


def test_rereads_on_gains_changed_and_setup_changed(page):
    seen = []
    _serve(page, seen)
    _open_config(page)
    expect(page.locator(MOUNT + " .setup-view")).to_have_count(1, timeout=UI_TIMEOUT_MS)
    n = len(seen)
    page.evaluate("() => document.dispatchEvent(new CustomEvent('pi-audio-gains-changed'))")
    page.wait_for_timeout(800)
    assert len(seen) == n + 1
    page.evaluate("() => document.dispatchEvent(new CustomEvent('pi-audio-setup-changed'))")
    page.wait_for_timeout(800)
    assert len(seen) == n + 2
    assert set(seen) == {"GET"}


def test_events_debounce_into_one_read(page):
    seen = []
    _serve(page, seen)
    _open_config(page)
    expect(page.locator(MOUNT + " .setup-view")).to_have_count(1, timeout=UI_TIMEOUT_MS)
    n = len(seen)
    page.evaluate("""() => { for (let i = 0; i < 5; i++)
        document.dispatchEvent(new CustomEvent('pi-audio-gains-changed')); }""")
    page.wait_for_timeout(800)
    assert len(seen) == n + 1


def test_hidden_config_marks_stale_and_rereads_once_on_show(page):
    seen = []
    _serve(page, seen)
    _open_config(page)
    expect(page.locator(MOUNT + " .setup-view")).to_have_count(1, timeout=UI_TIMEOUT_MS)
    _open_other(page)
    n = len(seen)
    page.evaluate("() => document.dispatchEvent(new CustomEvent('pi-audio-setup-changed'))")
    page.wait_for_timeout(800)
    assert len(seen) == n            # hidden: no read
    _open_config(page)
    page.wait_for_timeout(800)
    assert len(seen) == n + 1        # shown: one read


def test_no_reread_on_show_when_not_stale(page):
    seen = []
    _serve(page, seen)
    _open_config(page)
    expect(page.locator(MOUNT + " .setup-view")).to_have_count(1, timeout=UI_TIMEOUT_MS)
    page.wait_for_timeout(500)
    n = len(seen)
    _open_other(page)
    _open_config(page)
    page.wait_for_timeout(800)
    assert len(seen) == n


def test_slow_earlier_read_never_overwrites_a_later_one(page):
    # Only the renderer's ordering is tested here, on the mounted element.
    page.route("**/api/v1/setup-view", lambda route: route.fulfill(
        status=200, content_type="application/json", body=json.dumps(view("closed"))))
    _open_config(page)
    expect(page.locator(MOUNT + " .setup-view")).to_have_count(1, timeout=UI_TIMEOUT_MS)
    page.unroute("**/api/v1/setup-view")
    calls = []

    def handle(route):
        calls.append(route)
    page.route("**/api/v1/setup-view", handle)
    page.evaluate("""() => { const m = document.getElementById('setup-view-mount');
        SetupView.refresh(m); SetupView.refresh(m); }""")
    page.wait_for_timeout(300)
    assert len(calls) == 2
    calls[1].fulfill(status=200, content_type="application/json", body=json.dumps(view("open")))
    expect(page.locator(MOUNT + " .setup-view")).to_have_attribute("data-gate", "open", timeout=UI_TIMEOUT_MS)
    calls[0].fulfill(status=200, content_type="application/json", body=json.dumps(view("unknown")))
    page.wait_for_timeout(300)
    expect(page.locator(MOUNT + " .setup-view")).to_have_attribute("data-gate", "open")
