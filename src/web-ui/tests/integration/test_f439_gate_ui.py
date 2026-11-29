"""Browser tests for the F-439 gate UI (US-160 AC1/AC2; UX 220558aa, f05b5f4a).

Status bar panic button, driven by ``/ws/system`` ``gate.state``:
    - closed:  'MUTED' (muted class); a click goes to the AUDIO GATE section
      and sends no request.
    - open:    'MUTE'; a click posts /api/v1/audio/mute.
    - unknown: 'MUTE', never 'MUTED' (GM unreachable must not look muted);
      a click posts /api/v1/audio/mute at once (UX 031e271f).
    - measuring, gate closed: 'ABORT'; a click posts the measurement abort,
      no mute and no view switch (UX b8f5c054).

The mock GM gate is always closed, so open and unknown come from an init
script that rewrites ``gate`` in each /ws/system frame before app.js sees
it (``WS_GATE_OVERRIDE``). A running measurement is made the same way, from
/ws/measurement frames (``WS_MEASURING_OVERRIDE``).

Config tab gain apply:
    - 409 gate_closed (the real mock server): the sliders show a fresh
      GET /api/v1/config readback, then the warning text.
    - 409 gate_unknown with a failing readback: the sliders go disabled
      and '-- dB', with the danger text.
    - 409 without a reason, and 422: their own texts.
    - the text follows the ``reason`` field, never the ``error`` string.
    page.route stands in for the server only where the mock cannot produce
    the response (gate_unknown, 422, a failing readback).

Failed mute (UX 16265b4e W1-W4, W4 final 695b493d):
    - gate banner: "No audio output" only for a confirmed closed gate;
      MUTE FAILED while the server latch is set (``gate.mute_unverified``)
      or after a failed MUTE / Close Gate here; AUDIO STATE UNKNOWN when
      the state cannot be read.
    - MUTE failing (502 by code, or no answer): the button stays MUTE and
      the banner text stays until an ok MUTE or Close Gate; opening the
      gate never clears it (UX fff8391d, AE M4).
    - Close Gate and profile activation failures: their texts by code.

Mute in flight (UX 428b03d6 W7-W9 + fff8391d; Arch 7baa0e59 D5):
    - while ``gate.mute_in_progress`` the banner reads MUTING, ahead of
      MUTE FAILED and never "No audio output"; when the sweep ends the
      server latch decides.
    - Open Gate refused with 409 mute_in_progress / mute_unverified: the
      W8a / W8b text in gate-status, never the Close Gate (W3) text.
    - W9: every amps-off text names the IEM/headphone feeds.

These pages check uncaught page errors, not console errors: Chromium logs
every 4xx/5xx fetch as a console error, and those responses are the point.
"""

import json
import re

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.browser

UI_TIMEOUT_MS = 5_000

PANIC_TITLE_MUTE = "Mute all outputs now (closes the audio gate)"
PANIC_TITLE_MUTED = ("All outputs muted: the audio gate is closed. To play "
                     "again, use OPEN GATE in the Audio Gate section.")

GATE_CLOSED_TEXT = ("Not applied: the audio gate is closed, so no gain was "
                    "changed. Gains can only be changed while the gate is open.")
GATE_UNKNOWN_TEXT = ("Not applied: the audio gate state could not be checked, "
                     "so no gain was changed. Try again; if this keeps "
                     "happening, check that the audio services are running.")
GATE_DEFAULT_TEXT = ("Not applied: the audio gate is not confirmed open, so no "
                     "gain was changed.")
INVALID_GAIN_TEXT = "Not applied: invalid gain value, so no gain was changed."

GAIN_NODES = (
    "gain_left_hp", "gain_right_hp", "gain_sub1_lp", "gain_sub2_lp",
    "gain_hp_l", "gain_hp_r", "gain_iem_l", "gain_iem_r",
)
PROBE_GAIN = "gain_left_hp"
PROBE_MULT = 0.05

# Rewrites gate.state / gate.gate_open / gate.mute_unverified /
# gate.mute_in_progress in every /ws/system frame, from
# window.__gateOverride (a test may change it between frames).
WS_GATE_OVERRIDE = """
(state, latched, inProgress) => {
    window.__gateOverride = {state, latched, inProgress};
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
                const o = window.__gateOverride;
                if (data && data.gate) {
                    data.gate.state = o.state;
                    data.gate.gate_open = o.state === "open";
                    data.gate.mute_unverified = o.latched;
                    data.gate.mute_in_progress = o.inProgress;
                    data.gate.close_reason = window.__closeReason || null;
                }
                return fn.call(this, new MessageEvent("message",
                    { data: JSON.stringify(data) }));
            });
        }
    });
}
"""

# Drops every /ws/system frame (no gate state from the WebSocket).
WS_SYSTEM_DROP = """
() => {
    const desc = Object.getOwnPropertyDescriptor(WebSocket.prototype, "onmessage");
    Object.defineProperty(WebSocket.prototype, "onmessage", {
        configurable: true,
        get() { return desc.get.call(this); },
        set(fn) {
            desc.set.call(this, this.url.includes("/ws/system") ? function () {} : fn);
        }
    });
}
"""

# Rewrites state to "measuring" in every /ws/measurement frame.
WS_MEASURING_OVERRIDE = """
() => {
    const desc = Object.getOwnPropertyDescriptor(WebSocket.prototype, "onmessage");
    Object.defineProperty(WebSocket.prototype, "onmessage", {
        configurable: true,
        get() { return desc.get.call(this); },
        set(fn) {
            if (!fn || !this.url.includes("/ws/measurement")) {
                desc.set.call(this, fn);
                return;
            }
            desc.set.call(this, function (ev) {
                let data;
                try { data = JSON.parse(ev.data); } catch (e) { return fn.call(this, ev); }
                if (data && "state" in data) data.state = "measuring";
                return fn.call(this, new MessageEvent("message",
                    { data: JSON.stringify(data) }));
            });
        }
    });
}
"""


@pytest.fixture()
def open_page(browser, mock_server):
    """Factory: a page on the mock server, optionally with a gate override."""
    contexts = []
    page_errors = []

    def _open(gate_state=None, measuring=False, latched=False,
              in_progress=False):
        context = browser.new_context()
        contexts.append(context)
        if gate_state is not None:
            context.add_init_script(
                script=f"({WS_GATE_OVERRIDE})({json.dumps(gate_state)}, "
                       f"{json.dumps(latched)}, {json.dumps(in_progress)});")
        if measuring:
            context.add_init_script(script=f"({WS_MEASURING_OVERRIDE})();")
        pg = context.new_page()
        pg.on("pageerror", lambda exc: page_errors.append(str(exc)))
        pg.goto(mock_server)
        pg.wait_for_function(
            "document.getElementById('sb-dsp-state').textContent !== '--'",
            timeout=UI_TIMEOUT_MS)
        return pg

    yield _open
    for context in contexts:
        context.close()
    assert not page_errors, f"uncaught page errors: {page_errors}"


def _panic(pg):
    return pg.locator('[data-testid="panic-button"]')


def _open_config(pg):
    pg.locator('.nav-tab[data-view="config"]').click()
    expect(pg.locator("#view-config")).to_have_class(re.compile(r"\bactive\b"))
    expect(pg.locator(f"#cfg-gain-{PROBE_GAIN}")).to_be_enabled(timeout=UI_TIMEOUT_MS)


def _move_probe_slider(pg):
    pg.locator(f"#cfg-gain-{PROBE_GAIN}").evaluate(
        "(el, v) => { el.value = String(v); el.dispatchEvent(new Event('input')); }",
        PROBE_MULT)
    expect(pg.locator("#cfg-gain-apply")).to_be_enabled()


def _route_json(pg, pattern, status, body):
    pg.route(pattern, lambda route: route.fulfill(
        status=status, content_type="application/json", body=json.dumps(body)))


# ---------------------------------------------------------------------------
# Status bar panic button
# ---------------------------------------------------------------------------

class TestPanicButtonGateStates:

    def test_closed_shows_muted(self, open_page):
        pg = open_page()
        btn = _panic(pg)
        expect(btn).to_have_text("MUTED", timeout=UI_TIMEOUT_MS)
        expect(btn).to_have_class(re.compile(r"\bmuted\b"))
        expect(btn).to_have_attribute("title", PANIC_TITLE_MUTED)

    def test_muted_click_goes_to_audio_gate(self, open_page):
        pg = open_page()
        mute_posts = []
        pg.on("request", lambda req: mute_posts.append(req.url)
              if "/api/v1/audio/" in req.url else None)
        btn = _panic(pg)
        expect(btn).to_have_text("MUTED", timeout=UI_TIMEOUT_MS)
        btn.click()
        expect(pg.locator("#view-config")).to_have_class(
            re.compile(r"\bactive\b"), timeout=UI_TIMEOUT_MS)
        expect(pg.locator("#cfg-audio-gate")).to_be_in_viewport()
        assert mute_posts == [], f"MUTED click sent requests: {mute_posts}"

    def test_unknown_is_not_muted(self, open_page):
        pg = open_page("unknown")
        btn = _panic(pg)
        expect(btn).to_have_text("MUTE", timeout=UI_TIMEOUT_MS)
        expect(btn).not_to_have_class(re.compile(r"\bmuted\b"))
        expect(btn).to_have_attribute("title", PANIC_TITLE_MUTE)

    def test_unknown_click_closes_gate(self, open_page):
        """UX 031e271f: unknown is not muted, so a click mutes at once."""
        pg = open_page("unknown")
        dialogs = []
        pg.on("dialog", lambda d: (dialogs.append(d.message), d.dismiss()))
        btn = _panic(pg)
        expect(btn).to_have_text("MUTE", timeout=UI_TIMEOUT_MS)
        with pg.expect_response(
                lambda r: r.url.endswith("/api/v1/audio/mute")
                and r.request.method == "POST") as resp_info:
            btn.click()
        resp = resp_info.value
        assert resp.status == 200 and resp.json() == {
            "ok": True, "gate_open": False, "zeroed": []}
        assert dialogs == [], f"MUTE asked for confirmation: {dialogs}"

    def test_measuring_shows_abort_and_click_aborts(self, open_page):
        """UX b8f5c054: a running measurement wins over a closed gate."""
        pg = open_page(measuring=True)
        _route_json(pg, "**/api/v1/measurement/abort", 200, {"ok": True})
        requests = []
        pg.on("request", lambda req: requests.append((req.method, req.url))
              if "/api/v1/audio/" in req.url else None)
        btn = _panic(pg)
        expect(btn).to_have_text("ABORT", timeout=UI_TIMEOUT_MS)
        expect(btn).not_to_have_class(re.compile(r"\bmuted\b"))
        with pg.expect_request(
                lambda r: r.url.endswith("/api/v1/measurement/abort")
                and r.method == "POST"):
            btn.click()
        assert requests == [], f"ABORT click sent audio requests: {requests}"
        expect(pg.locator("#view-config")).not_to_have_class(re.compile(r"\bactive\b"))

    def test_open_shows_mute_and_click_closes_gate(self, open_page):
        pg = open_page("open")
        btn = _panic(pg)
        expect(btn).to_have_text("MUTE", timeout=UI_TIMEOUT_MS)
        expect(btn).to_have_attribute("title", PANIC_TITLE_MUTE)
        with pg.expect_response(
                lambda r: r.url.endswith("/api/v1/audio/mute")
                and r.request.method == "POST") as resp_info:
            btn.click()
        resp = resp_info.value
        assert resp.status == 200 and resp.json() == {
            "ok": True, "gate_open": False, "zeroed": []}


# ---------------------------------------------------------------------------
# Config tab gain apply refusals
# ---------------------------------------------------------------------------

class TestGainApplyRefused:

    def test_gate_closed_reverts_to_readback(self, open_page, mock_server):
        pg = open_page()
        _open_config(pg)
        _move_probe_slider(pg)
        requests = []
        pg.on("request", lambda req: requests.append((req.method, req.url)))

        pg.locator("#cfg-gain-apply").click()
        status = pg.locator("#cfg-gain-status")
        expect(status).to_have_text(GATE_CLOSED_TEXT, timeout=UI_TIMEOUT_MS)
        expect(status).to_have_class(re.compile(r"\bc-warning\b"))

        paths = [(m, u.split(mock_server, 1)[-1]) for m, u in requests]
        post = paths.index(("POST", "/api/v1/config/gain"))
        assert ("GET", "/api/v1/config") in paths[post + 1:], (
            f"no readback after the refused apply: {paths}")
        gains = pg.evaluate(
            "fetch('/api/v1/config').then(r => r.json()).then(d => d.gains)")
        for name in GAIN_NODES:
            # A range input snaps its value to its step, so a readback of
            # 0.000631 shows as 0.0006 (step 0.0001): compare to the step and
            # max the slider itself carries (QE 131288d3 NB1).
            slider = pg.locator(f"#cfg-gain-{name}")
            step, top = slider.get_attribute("step"), slider.get_attribute("max")
            assert step and top, f"{name} slider has no step/max: {step!r} {top!r}"
            ui = float(slider.input_value())
            assert ui == pytest.approx(min(gains[name]["mult"], float(top)),
                                       abs=float(step) / 2), (
                f"{name} slider {ui} != readback {gains[name]} (to step {step})")
        assert float(pg.locator(f"#cfg-gain-{PROBE_GAIN}").input_value()) != PROBE_MULT
        expect(pg.locator("#cfg-gain-apply")).to_be_disabled()

    def test_gate_unknown_with_failing_readback(self, open_page):
        pg = open_page()
        _open_config(pg)
        _move_probe_slider(pg)
        _route_json(pg, "**/api/v1/config/gain", 409,
                    {"ok": False, "error": "gate_not_open", "reason": "gate_unknown",
                     "applied": {}})
        _route_json(pg, "**/api/v1/config", 500, {"error": "readback failed"})

        pg.locator("#cfg-gain-apply").click()
        status = pg.locator("#cfg-gain-status")
        expect(status).to_have_text(GATE_UNKNOWN_TEXT, timeout=UI_TIMEOUT_MS)
        expect(status).to_have_class(re.compile(r"\bc-danger\b"))
        for name in GAIN_NODES:
            expect(pg.locator(f"#cfg-gain-{name}")).to_be_disabled()
            expect(pg.locator(f"#cfg-gain-value-{name}")).to_have_text("-- dB")
        expect(pg.locator("#cfg-gain-apply")).to_be_disabled()
        expect(pg.locator("#cfg-gain-reset")).to_be_disabled()

    def test_refusal_without_reason(self, open_page):
        pg = open_page()
        _open_config(pg)
        _move_probe_slider(pg)
        _route_json(pg, "**/api/v1/config/gain", 409,
                    {"ok": False, "error": "gate_not_open"})

        pg.locator("#cfg-gain-apply").click()
        status = pg.locator("#cfg-gain-status")
        expect(status).to_have_text(GATE_DEFAULT_TEXT, timeout=UI_TIMEOUT_MS)
        expect(status).to_have_class(re.compile(r"\bc-warning\b"))

    def test_refusal_text_follows_reason_not_error_string(self, open_page):
        """UX f05b5f4a/9c7109b4: the text is picked by reason, never by error."""
        pg = open_page()
        _open_config(pg)
        _move_probe_slider(pg)
        _route_json(pg, "**/api/v1/config/gain", 409,
                    {"ok": False, "error": "gate_unknown", "reason": "gate_closed",
                     "applied": {}})

        pg.locator("#cfg-gain-apply").click()
        status = pg.locator("#cfg-gain-status")
        expect(status).to_have_text(GATE_CLOSED_TEXT, timeout=UI_TIMEOUT_MS)
        expect(status).to_have_class(re.compile(r"\bc-warning\b"))

    def test_invalid_value_422(self, open_page):
        pg = open_page()
        _open_config(pg)
        _move_probe_slider(pg)
        _route_json(pg, "**/api/v1/config/gain", 422,
                    {"detail": [{"msg": "Mult must be finite"}]})

        pg.locator("#cfg-gain-apply").click()
        status = pg.locator("#cfg-gain-status")
        expect(status).to_have_text(INVALID_GAIN_TEXT, timeout=UI_TIMEOUT_MS)
        expect(status).to_have_class(re.compile(r"\bc-danger\b"))
        expect(pg.locator("#cfg-gain-apply")).to_be_enabled()


# ---------------------------------------------------------------------------
# Failed mute (UX 16265b4e W1-W4, 695b493d)
# ---------------------------------------------------------------------------

BANNER_CLOSED = "AUDIO GATE CLOSED — No audio output"
AMPS_OFF = "turn the amps and IEM/headphone feeds off"  # W9
BANNER_MUTE_FAILED = ("MUTE FAILED: outputs may still be live. Press MUTE "
                      "again. If it fails again, " + AMPS_OFF + ".")
BANNER_UNKNOWN = ("AUDIO STATE UNKNOWN: outputs may be live. Press MUTE. If "
                  "that fails, " + AMPS_OFF + ".")
BANNER_MUTING = (  # W7
    "MUTING: setting all outputs to zero (normally a few seconds). Outputs "
    "may still be live. If you still hear the PA, monitors or in-ears, turn "
    "the amps and IEM/headphone feeds down or off now.")
CLOSE_RETRY = (" Press Close Gate or MUTE again. If it fails again, "
               + AMPS_OFF + ".")
ACTIVATE_MUTE_FAILED = (
    "Not activated: outputs could not be confirmed muted, so the profile was "
    "NOT applied. The previous profile is still active. Some outputs may "
    "already be silent, others may still be live. Press MUTE, then try "
    "again. If MUTE fails, " + AMPS_OFF + ".")
OPEN_REFUSED_IN_PROGRESS = (  # W8a
    "Open Gate refused: a mute is still running. Wait until it finishes, "
    "then try again.")
OPEN_REFUSED_GATE_STATE_UNKNOWN = (  # F-320 E, UX r1 74edd8a7
    "Not opened: the system is still checking that every output is at 0 "
    "(normally a few seconds after a start). Try again in a moment.")
OPEN_REFUSED_UNVERIFIED = (  # W8b
    "Open Gate refused: the last mute could not be confirmed, so outputs may "
    "still be live. Press MUTE until it succeeds, then open the gate. If MUTE "
    "keeps failing, " + AMPS_OFF + ".")


def _banner(pg):
    return pg.locator("#gate-banner .gate-banner-text")


class TestGateBannerStates:
    """W2: "No audio output" only for a confirmed closed gate."""

    def test_confirmed_closed(self, open_page):
        pg = open_page()
        expect(_banner(pg)).to_have_text(BANNER_CLOSED, timeout=UI_TIMEOUT_MS)
        expect(pg.locator("#gate-banner")).to_be_visible()

    def test_latch_set_reads_mute_failed(self, open_page):
        pg = open_page("unknown", latched=True)
        banner = _banner(pg)
        expect(banner).to_contain_text("MUTE FAILED", timeout=UI_TIMEOUT_MS)
        expect(banner).not_to_contain_text("No audio output")
        expect(banner).to_have_text(BANNER_MUTE_FAILED)
        expect(pg.locator("#gate-banner")).to_be_visible()

    def test_unknown_without_latch(self, open_page):
        pg = open_page("unknown")
        expect(_banner(pg)).to_have_text(BANNER_UNKNOWN, timeout=UI_TIMEOUT_MS)
        expect(pg.locator("#gate-banner")).to_be_visible()

    def test_open_hides_the_banner(self, open_page):
        pg = open_page("open")
        expect(pg.locator("#gate-banner")).to_be_hidden(timeout=UI_TIMEOUT_MS)

    def test_initial_fetch_failure_is_unknown(self, browser, mock_server):
        """No WS frame yet and mute-status fails: never "No audio output"."""
        context = browser.new_context()
        try:
            context.add_init_script(script=f"({WS_SYSTEM_DROP})();")
            pg = context.new_page()
            pg.route("**/api/v1/audio/mute-status", lambda r: r.abort())
            pg.goto(mock_server)
            expect(_banner(pg)).to_have_text(BANNER_UNKNOWN, timeout=UI_TIMEOUT_MS)
            expect(pg.locator("#gate-banner")).to_be_visible()
        finally:
            context.close()


def _fail_mute(pg, how):
    if how == "network":
        pg.route("**/api/v1/audio/mute", lambda r: r.abort())
    else:
        _route_json(pg, "**/api/v1/audio/mute", 502, {
            "ok": False, "error": how, "detail": "test",
            "channels": ["gain_sub1_lp"] if how == "mute_unverified" else [],
            "zeroed": []})


class TestPanicMuteFails:
    """W1: the button stays MUTE and the banner says MUTE FAILED until a
    MUTE succeeds; a gate that reads open does not clear it (fff8391d)."""

    @pytest.mark.parametrize("how", ["close_gate_failed", "mute_unverified",
                                     "network"])
    def test_failed_mute_is_persistent(self, open_page, how):
        pg = open_page("unknown")
        _fail_mute(pg, how)
        btn = _panic(pg)
        expect(btn).to_have_text("MUTE", timeout=UI_TIMEOUT_MS)
        btn.click()
        expect(_banner(pg)).to_have_text(BANNER_MUTE_FAILED, timeout=UI_TIMEOUT_MS)
        pg.wait_for_timeout(2_500)  # past the 1.5 s flash and a few WS frames
        expect(_banner(pg)).to_have_text(BANNER_MUTE_FAILED)
        expect(btn).to_have_text("MUTE")
        expect(btn).not_to_have_class(re.compile(r"\bmuted\b"))

    def test_ok_mute_clears_mute_failed(self, open_page):
        pg = open_page("unknown")
        _fail_mute(pg, "mute_unverified")
        _panic(pg).click()
        expect(_banner(pg)).to_have_text(BANNER_MUTE_FAILED, timeout=UI_TIMEOUT_MS)
        pg.unroute("**/api/v1/audio/mute")
        _route_json(pg, "**/api/v1/audio/mute", 200,
                    {"ok": True, "gate_open": False, "zeroed": GAIN_NODES})
        _panic(pg).click()
        expect(_banner(pg)).not_to_have_text(BANNER_MUTE_FAILED,
                                             timeout=UI_TIMEOUT_MS)

    def test_gate_open_does_not_clear_mute_failed(self, open_page):
        """Inverted (UX fff8391d point 1; Arch e0ed61b9 point 1: the latch
        clears only on an ok mute_all): opening never clears MUTE FAILED."""
        pg = open_page("open")
        _fail_mute(pg, "close_gate_failed")
        _panic(pg).click()
        expect(_banner(pg)).to_have_text(BANNER_MUTE_FAILED, timeout=UI_TIMEOUT_MS)
        pg.wait_for_timeout(2_500)  # frames that read open with no latch
        expect(_banner(pg)).to_have_text(BANNER_MUTE_FAILED)
        expect(pg.locator("#gate-banner")).to_be_visible()


def _config_with_gate_open(pg):
    _route_json(pg, "**/api/v1/venue/current", 200, {
        "venue": "test", "gate_open": True, "has_pending_gains": False})
    pg.locator('.nav-tab[data-view="config"]').click()
    expect(pg.locator("#gate-close-btn")).to_be_enabled(timeout=UI_TIMEOUT_MS)


class TestCloseGateFails:
    """W3: Close Gate failure text keyed by the error code, c-danger."""

    @pytest.mark.parametrize("body,text", [
        ({"ok": False, "error": "close_gate_failed", "detail": "x",
          "channels": [], "zeroed": list(GAIN_NODES)},
         "Close Gate FAILED: gate could not be closed. Outputs may still be "
         "live." + CLOSE_RETRY),
        ({"ok": False, "error": "mute_unverified", "detail": "x",
          "channels": ["gain_sub1_lp", "gain_mid_l"], "zeroed": ["gain_left_hp"]},
         "Close Gate FAILED: could not confirm all outputs at zero (not "
         "confirmed: gain_sub1_lp, gain_mid_l)." + CLOSE_RETRY),
        ({"ok": False, "error": "mute_unverified", "detail": "x",
          "channels": [], "zeroed": []},
         "Close Gate FAILED: could not confirm all outputs at zero."
         + CLOSE_RETRY),
    ], ids=["close_gate_failed", "mute_unverified", "mute_unverified_no_channels"])
    def test_failure_text(self, open_page, body, text):
        pg = open_page("open")
        _config_with_gate_open(pg)
        _route_json(pg, "**/api/v1/venue/gate/close", 502, body)
        pg.locator("#gate-close-btn").click()
        status = pg.locator("#gate-status")
        expect(status).to_have_text(text, timeout=UI_TIMEOUT_MS)
        expect(status).to_have_class(re.compile(r"\bc-danger\b"))
        expect(pg.locator("#gate-close-btn")).to_be_enabled()

    def test_no_answer(self, open_page):
        pg = open_page("open")
        _config_with_gate_open(pg)
        pg.route("**/api/v1/venue/gate/close", lambda r: r.abort())
        pg.locator("#gate-close-btn").click()
        expect(pg.locator("#gate-status")).to_have_text(
            "Close Gate FAILED: gate could not be closed. Outputs may still be "
            "live." + CLOSE_RETRY, timeout=UI_TIMEOUT_MS)


class TestActivationMuteFails:
    """W4: activation stopped by a failed mute (UX 695b493d)."""

    def test_mute_failed_text(self, open_page):
        pg = open_page()
        _route_json(pg, "**/api/v1/speakers/profiles/*/activate", 500, {
            "activated": False, "error": "mute_failed",
            "detail": "mute_unverified: x", "mute_error": "mute_unverified",
            "channels": ["gain_sub1_lp"], "zeroed": []})
        pg.locator('.nav-tab[data-view="config"]').click()
        pg.locator("#spk-profile-list [data-name]").first.click()
        btn = pg.locator("#spk-activate-btn")
        expect(btn).to_be_visible(timeout=UI_TIMEOUT_MS)
        btn.click()
        status = pg.locator("#spk-detail-status")
        expect(status).to_have_text(ACTIVATE_MUTE_FAILED, timeout=UI_TIMEOUT_MS)
        expect(status).to_have_class(re.compile(r"\bc-danger\b"))


# ---------------------------------------------------------------------------
# Mute in flight (UX 428b03d6 W7/W8, fff8391d; Arch 7baa0e59 D5, e0ed61b9)
# ---------------------------------------------------------------------------

def _set_gate(pg, state, latched, in_progress):
    pg.evaluate("o => { window.__gateOverride = o; }",
                {"state": state, "latched": latched, "inProgress": in_progress})


class TestMuteInFlightBanner:
    """W7: MUTING while the sweep runs; then MUTE FAILED or the closed text."""

    def test_in_progress_reads_muting(self, open_page):
        # During a sweep the server sets the latch too (Arch D1): W7 wins.
        pg = open_page("unknown", latched=True, in_progress=True)
        banner = _banner(pg)
        expect(banner).to_have_text(BANNER_MUTING, timeout=UI_TIMEOUT_MS)
        expect(banner).not_to_contain_text("MUTE FAILED")
        expect(banner).not_to_contain_text("No audio output")
        expect(pg.locator("#gate-banner")).to_be_visible()
        expect(pg.locator("#gate-banner")).to_have_attribute(
            "data-banner-state", "muting")
        expect(_panic(pg)).to_have_text("MUTE")

    @pytest.mark.parametrize("ok", [True, False], ids=["ok", "failed"])
    def test_sweep_end_follows_the_server(self, open_page, ok):
        pg = open_page("unknown", latched=True, in_progress=True)
        expect(_banner(pg)).to_have_text(BANNER_MUTING, timeout=UI_TIMEOUT_MS)
        _set_gate(pg, "closed" if ok else "unknown", not ok, False)
        expect(_banner(pg)).to_have_text(
            BANNER_CLOSED if ok else BANNER_MUTE_FAILED, timeout=UI_TIMEOUT_MS)

    def test_config_indicator_reads_muting(self, open_page):
        """QE N-1 (#93): the Config indicator shows MUTING in red during the
        sweep, as the banner does; when the sweep ends it follows the server."""
        pg = open_page("unknown", latched=True, in_progress=True)
        pg.locator('.nav-tab[data-view="config"]').click()
        ind = pg.locator("#gate-indicator")
        expect(ind).to_have_text("MUTING", timeout=UI_TIMEOUT_MS)
        expect(ind).to_have_class(re.compile(r"\bc-danger\b"))
        _set_gate(pg, "closed", False, False)
        expect(ind).to_have_text("CLOSED", timeout=UI_TIMEOUT_MS)
        expect(ind).not_to_have_class(re.compile(r"\bc-danger\b"))

    def test_client_timeout_during_sweep_then_ok(self, open_page):
        """The client's MUTE fails (e.g. its 10 s timeout) while the server
        still sweeps: W7 shows, and the sweep's ok outcome then wins."""
        pg = open_page("unknown", latched=True, in_progress=True)
        _fail_mute(pg, "network")
        _panic(pg).click()
        pg.wait_for_timeout(1_500)
        expect(_banner(pg)).to_have_text(BANNER_MUTING)
        _set_gate(pg, "closed", False, False)
        expect(_banner(pg)).to_have_text(BANNER_CLOSED, timeout=UI_TIMEOUT_MS)


def _config_with_gate_closed(pg):
    _route_json(pg, "**/api/v1/venue/current", 200, {
        "venue": "test", "gate_open": False, "has_pending_gains": False})
    pg.on("dialog", lambda d: d.accept())
    pg.locator('.nav-tab[data-view="config"]').click()
    expect(pg.locator("#gate-open-btn")).to_be_enabled(timeout=UI_TIMEOUT_MS)


class TestOwnActionHold:
    """QE N-2 (#93): the 1.5 s own-action hold in venue.js must not hide a
    server-side change for good. /ws/system resends its snapshot even
    without a change (real mode: ws_system.py _HEARTBEAT_S = 1.0 with a
    0.25 s change check, _CHANGE_CHECK_S; mock mode: every 1.0 s), so the
    first frame after the hold corrects the indicator."""

    def test_server_close_during_hold_shows_closed(self, open_page):
        pg = open_page("closed")
        _config_with_gate_closed(pg)
        _route_json(pg, "**/api/v1/venue/gate/open", 200,
                    {"ok": True, "gate_open": True})
        ind = pg.locator("#gate-indicator")
        # The server keeps reporting closed (a close right after this tab's
        # Open): OPEN during the hold, then CLOSED within hold + 2 s.
        pg.locator("#gate-open-btn").click()
        expect(ind).to_have_text("OPEN", timeout=UI_TIMEOUT_MS)
        expect(ind).to_have_text("CLOSED", timeout=1_500 + 2_000)


class TestCloseReason:
    """F-320 E c2 (AE): GM's close reason shows in the gate state line."""

    def test_close_reason_in_the_state_line(self, open_page):
        pg = open_page("closed")
        _config_with_gate_closed(pg)
        expect(pg.locator("#gate-status")).not_to_contain_text("Gate closed:")
        pg.evaluate("r => { window.__closeReason = r; }",
                    "a gain was above 0 while muted; set back to 0 (Left)")
        status = pg.locator("#gate-status")
        expect(status).to_have_text(
            "Gate closed: a gain was above 0 while muted; set back to 0 (Left)",
            timeout=UI_TIMEOUT_MS)
        expect(status).to_have_class(re.compile(r"\bc-warning\b"))


class TestOpenGateRefused:
    """W8a/W8b: 409 by exact code, c-danger, button stays usable."""

    @pytest.mark.parametrize("code,text", [
        ("mute_in_progress", OPEN_REFUSED_IN_PROGRESS),
        ("mute_unverified", OPEN_REFUSED_UNVERIFIED),
        ("gate_state_unknown", OPEN_REFUSED_GATE_STATE_UNKNOWN),
    ])
    def test_refusal_text(self, open_page, code, text):
        pg = open_page("unknown", latched=True)
        _config_with_gate_closed(pg)
        _route_json(pg, "**/api/v1/venue/gate/open", 409,
                    {"ok": False, "error": code, "detail": "x"})
        pg.locator("#gate-open-btn").click()
        status = pg.locator("#gate-status")
        expect(status).to_have_text(text, timeout=UI_TIMEOUT_MS)
        expect(status).to_have_class(re.compile(r"\bc-danger\b"))
        expect(status).not_to_contain_text("Close Gate FAILED")  # never W3
        expect(pg.locator("#gate-open-btn")).to_be_enabled()
        # UX ruling (#93): the server reports gate.state "unknown" here (the
        # mute latch), so the Config indicator says UNKNOWN in red, as the
        # gate banner does; the Open/Close buttons are unchanged.
        ind = pg.locator("#gate-indicator")
        expect(ind).to_have_text("UNKNOWN", timeout=UI_TIMEOUT_MS)
        expect(ind).to_have_class(re.compile(r"\bc-danger\b"))

    def test_refusal_cleared_by_an_ok_mute(self, open_page):
        pg = open_page("unknown", latched=True)
        _config_with_gate_closed(pg)
        _route_json(pg, "**/api/v1/venue/gate/open", 409,
                    {"ok": False, "error": "mute_unverified", "detail": "x"})
        pg.locator("#gate-open-btn").click()
        expect(pg.locator("#gate-status")).to_have_text(
            OPEN_REFUSED_UNVERIFIED, timeout=UI_TIMEOUT_MS)
        _route_json(pg, "**/api/v1/audio/mute", 200,
                    {"ok": True, "gate_open": False, "zeroed": GAIN_NODES})
        _panic(pg).click()
        expect(pg.locator("#gate-status")).to_have_text("", timeout=UI_TIMEOUT_MS)
