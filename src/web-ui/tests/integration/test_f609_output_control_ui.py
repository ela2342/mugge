"""Browser tests for F-609: one output control (UX r1 0fa7ae34, D-112, D-118).

The status-bar button is the only output control:
    - open (playing):          red "MUTE"; a click posts /api/v1/audio/mute.
    - closed (confirmed):      grey "MUTED · Apply venue levels…"; a click
      opens the confirm and sends NO gate request until "Apply levels".
    - mute running:            "MUTING…"; a click sends nothing.
    - unknown / unverified:    red "MUTE"; a click mutes again.
The confirm names the venue and its levels (read at the press, not cached),
says they step straight up with no fade-in, and shows a refusal in place
of "Apply levels": a running mute, an unverified mute, the safety mute
(watchdog), no venue, or the server's 409 code. Cancel / Escape send nothing.

Also: the gate banner reads "MUTED — no audio output" (no "Open in
Config" link); the Config tab has no gate buttons, only the read-only
Output line; the F-320 E c2 re-zero notice shows from the machine-readable
close_reason_code "rezero" (never the text) until it is clicked.

The mock GM gate is always closed, so the other states come from an init
script that rewrites the /ws/system frames (as in test_f439_gate_ui.py).
page.route stands in for the venue and gate endpoints only where the mock
cannot produce the answer.
"""

import json
import re

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.browser

UI_TIMEOUT_MS = 5_000
NO_REQUEST_HOLD_MS = 1_000

LABEL_MUTED = "MUTED · Apply venue levels…"
BANNER_MUTED = "MUTED — no audio output"
VENUE = "f609-test-venue"

REFUSAL_RUNNING = ("Not applied: a mute is still running. Wait until it "
                   "finishes, then try again.")
REFUSAL_UNVERIFIED = ("Not applied: the last mute could not be confirmed, so "
                      "outputs may still be live. Press MUTE until it "
                      "succeeds, then apply the levels. If MUTE keeps "
                      "failing, turn the amps and IEM/headphone feeds off.")
REFUSAL_NO_VENUE = "No venue loaded: load a venue first."
REZERO_TEXT = ("A gain was found above 0 while muted and was set back to 0 "
               "(Left, Sub 1). Click to dismiss.")

# Rewrites the gate section (and the watchdog alert) of every /ws/system
# frame from window.__o, which a test may change between frames.
WS_OVERRIDE = """
(o) => {
    window.__o = o;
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
                let data;
                try { data = JSON.parse(ev.data); } catch (e) { return fn.call(this, ev); }
                const o = window.__o;
                if (data && data.gate) {
                    data.gate.state = o.state;
                    data.gate.gate_open = o.state === "open";
                    data.gate.mute_unverified = !!o.latched;
                    data.gate.mute_in_progress = !!o.inProgress;
                    data.gate.venue = o.venue || null;
                    data.gate.close_reason = o.closeReason || null;
                    data.gate.close_reason_code = o.code || null;
                    data.gate.close_reason_channels = o.channels || [];
                    data.gate.close_reason_at_ms = o.atMs || null;
                }
                if (data && data.safety_alerts) {
                    data.safety_alerts.watchdog_latched = !!o.watchdog;
                    data.safety_alerts.watchdog_missing_nodes = o.watchdog ? ["usbstreamer"] : [];
                }
                return fn.call(this, new MessageEvent("message",
                    { data: JSON.stringify(data) }));
            });
        }
    });
}
"""

VENUE_DETAIL = {
    "name": VENUE, "description": "",
    "channels": [
        {"key": "1_sat_l", "gain_node": "gain_left_hp", "gain_db": -35.0,
         "gain_mult": 0.0178, "delay_ms": 0.0, "coefficients": "x"},
        {"key": "2_sat_r", "gain_node": "gain_right_hp", "gain_db": -35.0,
         "gain_mult": 0.0178, "delay_ms": 0.0, "coefficients": "x"},
        {"key": "3_sub1_lp", "gain_node": "gain_sub1_lp", "gain_db": -33.0,
         "gain_mult": 0.0224, "delay_ms": 0.0, "coefficients": "x"},
    ] + [
        {"key": k, "gain_node": n, "gain_db": -120.0, "gain_mult": 0.0,
         "delay_ms": 0.0, "coefficients": "x"}
        for k, n in (("4_sub2_lp", "gain_sub2_lp"), ("5_eng_l", "gain_hp_l"),
                     ("6_eng_r", "gain_hp_r"), ("7_iem_l", "gain_iem_l"),
                     ("8_iem_r", "gain_iem_r"))
    ],
}


def _route_json(pg, pattern, status, body, seen=None):
    def handler(route):
        if seen is not None:
            seen.append(route.request.url)
        route.fulfill(status=status, content_type="application/json",
                      body=json.dumps(body))
    pg.route(pattern, handler)


@pytest.fixture()
def open_page(browser, mock_server):
    """Factory: a page on the mock server with the /ws/system override."""
    contexts = []
    page_errors = []

    def _open(state="closed", venue=VENUE, **o):
        context = browser.new_context()
        contexts.append(context)
        o = {"state": state, "venue": venue, **o}
        context.add_init_script(script=f"({WS_OVERRIDE})({json.dumps(o)});")
        pg = context.new_page()
        pg.on("pageerror", lambda exc: page_errors.append(str(exc)))
        _route_json(pg, "**/api/v1/venue/current", 200,
                    {"venue": venue, "gate_open": state == "open",
                     "has_pending_gains": False})
        _route_json(pg, "**/api/v1/venue/detail*", 200, VENUE_DETAIL)
        pg.goto(mock_server)
        pg.wait_for_function(
            "document.getElementById('sb-dsp-state').textContent !== '--'",
            timeout=UI_TIMEOUT_MS)
        return pg

    yield _open
    for context in contexts:
        context.close()
    assert not page_errors, f"uncaught page errors: {page_errors}"


def _set(pg, **o):
    pg.evaluate("o => { window.__o = Object.assign({}, window.__o, o); }", o)


def _panic(pg):
    return pg.locator('[data-testid="panic-button"]')


def _dialog(pg):
    return pg.locator('[data-testid="apply-levels-dialog"]')


def _record_gate_requests(pg):
    seen = []
    pg.on("request", lambda r: seen.append(f"{r.method} {r.url}") if re.search(
        r"/api/v1/(audio/(mute|unmute)|venue/gate/)", r.url) else None)
    return seen


class TestButtonStates:

    def test_closed_reads_muted_apply(self, open_page):
        pg = open_page("closed")
        expect(_panic(pg)).to_have_text(LABEL_MUTED, timeout=UI_TIMEOUT_MS)
        expect(_panic(pg)).to_have_class(re.compile(r"\boc-muted\b"))

    def test_open_reads_mute_and_mutes(self, open_page):
        pg = open_page("open")
        expect(_panic(pg)).to_have_text("MUTE", timeout=UI_TIMEOUT_MS)
        with pg.expect_request("**/api/v1/audio/mute") as req:
            _panic(pg).click()
        assert req.value.method == "POST"
        expect(_dialog(pg)).to_have_count(0)

    def test_running_mute_reads_muting_and_click_sends_nothing(self, open_page):
        pg = open_page("unknown", latched=True, inProgress=True)
        expect(_panic(pg)).to_have_text("MUTING…", timeout=UI_TIMEOUT_MS)
        seen = _record_gate_requests(pg)
        _panic(pg).click()
        pg.wait_for_timeout(NO_REQUEST_HOLD_MS)
        assert seen == [], f"a MUTING click sent requests: {seen}"
        expect(_dialog(pg)).to_have_count(0)

    @pytest.mark.parametrize("latched", [False, True], ids=["unknown", "unverified"])
    def test_unknown_or_unverified_reads_mute_and_mutes(self, open_page, latched):
        pg = open_page("unknown", latched=latched)
        expect(_panic(pg)).to_have_text("MUTE", timeout=UI_TIMEOUT_MS)
        with pg.expect_request("**/api/v1/audio/mute"):
            _panic(pg).click()

    def test_failed_mute_never_shows_muted(self, open_page):
        pg = open_page("open")
        expect(_panic(pg)).to_have_text("MUTE", timeout=UI_TIMEOUT_MS)
        pg.route("**/api/v1/audio/mute",
                 lambda route: route.fulfill(status=502, body="bad gateway"))
        with pg.expect_response("**/api/v1/audio/mute"):
            _panic(pg).click()
        pg.wait_for_timeout(NO_REQUEST_HOLD_MS)
        expect(_panic(pg)).to_have_text("MUTE")


class TestApplyConfirm:

    def test_muted_click_opens_confirm_without_gate_request(self, open_page):
        pg = open_page("closed")
        expect(_panic(pg)).to_have_text(LABEL_MUTED, timeout=UI_TIMEOUT_MS)
        seen = _record_gate_requests(pg)
        _panic(pg).click()
        d = _dialog(pg)
        expect(d).to_be_visible()
        expect(d).to_contain_text("Apply venue levels?")
        expect(d).to_contain_text("Venue: " + VENUE)
        expect(d).to_contain_text("no fade-in")
        expect(d).to_contain_text("Left -35.0 dB · Right -35.0 dB · Sub 1 -33.0 dB")
        expect(d).to_contain_text("Sub 2, HP L, HP R, IEM L, IEM R muted (venue)")
        expect(d).to_contain_text("This raises the levels.")
        expect(pg.locator('[data-testid="apply-levels-confirm"]')).to_be_enabled()
        pg.wait_for_timeout(NO_REQUEST_HOLD_MS)
        assert seen == [], f"opening the confirm sent requests: {seen}"

    @pytest.mark.parametrize("how", ["cancel", "escape"])
    def test_cancel_sends_nothing(self, open_page, how):
        pg = open_page("closed")
        expect(_panic(pg)).to_have_text(LABEL_MUTED, timeout=UI_TIMEOUT_MS)
        seen = _record_gate_requests(pg)
        _panic(pg).click()
        expect(_dialog(pg)).to_be_visible()
        if how == "cancel":
            _dialog(pg).get_by_role("button", name="Cancel").click()
        else:
            pg.keyboard.press("Escape")
        expect(_dialog(pg)).to_have_count(0)
        pg.wait_for_timeout(NO_REQUEST_HOLD_MS)
        assert seen == [], f"cancel sent requests: {seen}"

    def test_apply_posts_gate_open_once(self, open_page):
        pg = open_page("closed")
        expect(_panic(pg)).to_have_text(LABEL_MUTED, timeout=UI_TIMEOUT_MS)
        opened = []
        _route_json(pg, "**/api/v1/venue/gate/open", 200,
                    {"ok": True, "gate_open": True, "venue": VENUE}, seen=opened)
        _panic(pg).click()
        pg.locator('[data-testid="apply-levels-confirm"]').click()
        expect(_dialog(pg)).to_have_count(0, timeout=UI_TIMEOUT_MS)
        assert len(opened) == 1, opened

    def test_levels_read_at_the_press(self, open_page):
        pg = open_page("closed")
        expect(_panic(pg)).to_have_text(LABEL_MUTED, timeout=UI_TIMEOUT_MS)
        details = []
        _route_json(pg, "**/api/v1/venue/detail*", 200, VENUE_DETAIL, seen=details)
        for _ in range(2):
            _panic(pg).click()
            expect(_dialog(pg)).to_contain_text("Left -35.0 dB", timeout=UI_TIMEOUT_MS)
            pg.keyboard.press("Escape")
            expect(_dialog(pg)).to_have_count(0)
        assert len(details) == 2, f"detail not re-read per press: {details}"


class TestApplyRefusals:

    @pytest.mark.parametrize("code,text", [
        ("mute_in_progress", REFUSAL_RUNNING),
        ("mute_unverified", REFUSAL_UNVERIFIED),
    ])
    def test_server_409_shows_reason_in_place(self, open_page, code, text):
        pg = open_page("closed")
        expect(_panic(pg)).to_have_text(LABEL_MUTED, timeout=UI_TIMEOUT_MS)
        _route_json(pg, "**/api/v1/venue/gate/open", 409,
                    {"ok": False, "error": code, "detail": "x"})
        _panic(pg).click()
        pg.locator('[data-testid="apply-levels-confirm"]').click()
        expect(pg.locator('[data-testid="apply-levels-refusal"]')).to_have_text(
            text, timeout=UI_TIMEOUT_MS)
        expect(pg.locator('[data-testid="apply-levels-confirm"]')).to_be_hidden()

    def test_limiter_refusal_uses_server_words(self, open_page):
        pg = open_page("closed")
        expect(_panic(pg)).to_have_text(LABEL_MUTED, timeout=UI_TIMEOUT_MS)
        _route_json(pg, "**/api/v1/venue/gate/open", 409,
                    {"ok": False, "error": "limiter_missing",
                     "detail": "Not applied: the limiter for Left is not set"})
        _panic(pg).click()
        pg.locator('[data-testid="apply-levels-confirm"]').click()
        expect(pg.locator('[data-testid="apply-levels-refusal"]')).to_have_text(
            "Not applied: the limiter for Left is not set", timeout=UI_TIMEOUT_MS)

    def test_no_venue(self, open_page):
        pg = open_page("closed", venue=None)
        expect(_panic(pg)).to_have_text(LABEL_MUTED, timeout=UI_TIMEOUT_MS)
        seen = _record_gate_requests(pg)
        _panic(pg).click()
        expect(pg.locator('[data-testid="apply-levels-refusal"]')).to_have_text(
            REFUSAL_NO_VENUE, timeout=UI_TIMEOUT_MS)
        expect(pg.locator('[data-testid="apply-levels-confirm"]')).to_be_hidden()
        assert seen == []

    def test_safety_mute_disables_apply(self, open_page):
        pg = open_page("closed", watchdog=True)
        expect(_panic(pg)).to_have_text(LABEL_MUTED, timeout=UI_TIMEOUT_MS)
        seen = _record_gate_requests(pg)
        _panic(pg).click()
        expect(pg.locator('[data-testid="apply-levels-refusal"]')).to_have_text(
            "Not applied: the safety mute is active (missing: usbstreamer). "
            "It lifts when the device is back.", timeout=UI_TIMEOUT_MS)
        assert seen == []

    def test_mute_starting_while_open_disables_apply(self, open_page):
        pg = open_page("closed")
        expect(_panic(pg)).to_have_text(LABEL_MUTED, timeout=UI_TIMEOUT_MS)
        _panic(pg).click()
        expect(pg.locator('[data-testid="apply-levels-confirm"]')).to_be_visible(
            timeout=UI_TIMEOUT_MS)
        _set(pg, state="unknown", latched=True, inProgress=True)
        expect(pg.locator('[data-testid="apply-levels-refusal"]')).to_have_text(
            REFUSAL_RUNNING, timeout=UI_TIMEOUT_MS)
        expect(pg.locator('[data-testid="apply-levels-confirm"]')).to_be_hidden()


class TestScreens:

    def test_banner_reads_muted_without_config_link(self, open_page):
        pg = open_page("closed")
        expect(pg.locator(".gate-banner-text")).to_have_text(
            BANNER_MUTED, timeout=UI_TIMEOUT_MS)
        expect(pg.locator(".gate-banner-link")).to_have_count(0)

    def test_config_has_output_line_and_no_gate_buttons(self, open_page):
        pg = open_page("closed")
        pg.locator('.nav-tab[data-view="config"]').click()
        line = pg.locator("#cfg-output-line")
        expect(line).to_have_text(
            "MUTED · venue " + VENUE + " · use the button at the top to apply "
            "the venue levels", timeout=UI_TIMEOUT_MS)
        expect(pg.locator("#gate-open-btn")).to_have_count(0)
        expect(pg.locator("#gate-close-btn")).to_have_count(0)


class TestRezeroNotice:

    def test_shows_from_code_until_clicked(self, open_page):
        pg = open_page("closed", code="rezero", channels=["Left", "Sub 1"],
                       atMs=1000, closeReason="anything")
        n = pg.locator('[data-testid="rezero-notice"]')
        expect(n).to_have_text(REZERO_TEXT, timeout=UI_TIMEOUT_MS)
        # Opening the gate does not hide it; only the click does.
        _set(pg, state="open", code=None, channels=[], atMs=None, closeReason=None)
        pg.wait_for_timeout(NO_REQUEST_HOLD_MS)
        expect(n).to_be_visible()
        n.click()
        expect(n).to_be_hidden()

    def test_new_event_shows_again(self, open_page):
        pg = open_page("closed", code="rezero", channels=["Left", "Sub 1"], atMs=1000)
        n = pg.locator('[data-testid="rezero-notice"]')
        expect(n).to_be_visible(timeout=UI_TIMEOUT_MS)
        n.click()
        expect(n).to_be_hidden()
        _set(pg, atMs=2000)
        expect(n).to_be_visible(timeout=UI_TIMEOUT_MS)

    def test_text_alone_shows_no_notice(self, open_page):
        pg = open_page("closed", closeReason=(
            "a gain was above 0 while muted; set back to 0 (Left)"))
        pg.wait_for_timeout(NO_REQUEST_HOLD_MS)
        expect(pg.locator('[data-testid="rezero-notice"]')).to_have_count(0)
