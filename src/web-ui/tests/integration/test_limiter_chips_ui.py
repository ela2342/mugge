"""Browser tests: per-speaker limiter chips (UX r2 b8717e63).

The chips L R S1 S2 sit in the status bar on every tab and follow the
``limiter`` section of /ws/system (app/limiter_indicators.py computes the
states). The mock server has no GM limiter status, so its chips read
unknown; an init script rewrites ``limiter`` in each frame from
window.__limiterOverride to show the other states.
"""

import json
import pathlib
import re

import pytest
from playwright.sync_api import expect

from app import limiter_indicators as li

pytestmark = pytest.mark.browser

UI_TIMEOUT_MS = 5_000

WS_LIMITER_OVERRIDE = """
(section) => {
    window.__limiterOverride = section;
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
                if (window.__limiterOverride) data.limiter = window.__limiterOverride;
                return fn.call(this, new MessageEvent("message", { data: JSON.stringify(data) }));
            });
        }
    });
}
"""

CHANNELS = {
    "left_hp": {"backstop": 0.0215061}, "right_hp": {"backstop": 0.0215061},
    "sub1_lp": {"backstop": 0.191136}, "sub2_lp": {"backstop": 0.191136},
}


def section(ok=True, reason=None, peaks=None, limits=None, speakers=None, data_dbfs=None):
    det = li.BackstopDetector()
    for chip, n in (peaks or {}).items():
        det.counts[chip] = n
    ch = {k: {**v, **((limits or {}).get(k) or {})} for k, v in CHANNELS.items()}
    return li.chips({"record": "ok", "checked": True, "ok": ok, "reason": reason,
                     "failsafe": False, "channels": ch}, det, speakers, data_dbfs)


@pytest.fixture()
def open_page(browser, mock_server):
    contexts, errors = [], []

    def _open(limiter=None):
        context = browser.new_context()
        contexts.append(context)
        context.add_init_script(script=f"({WS_LIMITER_OVERRIDE})({json.dumps(limiter)});")
        pg = context.new_page()
        pg.on("pageerror", lambda exc: errors.append(str(exc)))
        pg.goto(mock_server)
        pg.wait_for_function(
            "document.getElementById('sb-dsp-state').textContent !== '--'",
            timeout=UI_TIMEOUT_MS)
        return pg

    yield _open
    for c in contexts:
        c.close()
    assert not errors, f"uncaught page errors: {errors}"


def _chip(pg, chip):
    return pg.locator(f'[data-testid="lim-chip-{chip}"]')


def _set(pg, limiter):
    pg.evaluate("s => { window.__limiterOverride = s; }", limiter)


RED = re.compile(r"\bc-danger\b")
AMBER = re.compile(r"\bc-warning\b")
GREY = re.compile(r"\bc-grey\b")


class TestLimiterChips:

    def test_mock_without_gm_reads_unknown(self, open_page):
        pg = open_page()
        for chip in li.CHIPS:
            expect(_chip(pg, chip)).to_have_text(f"{chip} ?", timeout=UI_TIMEOUT_MS)
            expect(_chip(pg, chip)).to_have_class(GREY)
            expect(_chip(pg, chip)).to_have_attribute("title", "Limiter state can't be read.")

    def test_normal(self, open_page):
        pg = open_page(section())
        for chip in li.CHIPS:
            expect(_chip(pg, chip)).to_have_text(chip, timeout=UI_TIMEOUT_MS)
            expect(_chip(pg, chip)).to_have_class(GREY)
        expect(_chip(pg, "L")).to_have_attribute("title", "Limiter ready.")

    def test_missing_and_mismatch(self, open_page):
        pg = open_page(section(ok=False, reason="limiter missing: limiter_mains (x)"))
        for chip in ("L", "R"):
            expect(_chip(pg, chip)).to_have_text(f"{chip} ✕", timeout=UI_TIMEOUT_MS)
            expect(_chip(pg, chip)).to_have_class(RED)
        expect(_chip(pg, "S1")).to_have_text("S1")
        expect(_chip(pg, "R")).to_have_attribute(
            "title", "Not applied: the mains limiter (Left and Right) is missing, "
                     "so Left and Right are not protected.")
        _set(pg, section(ok=False, reason="limiter mismatch: limiter_sub1 th 1 vs record 0.18"))
        expect(_chip(pg, "S1")).to_have_text("S1 ≠", timeout=UI_TIMEOUT_MS)
        expect(_chip(pg, "S1")).to_have_class(RED)
        expect(_chip(pg, "L")).to_have_text("L")

    def test_shipped_record_shows_sub2_off(self, open_page):
        """team-lead: on the shipped profile sub 2 has no speaker, so it is
        silent and shows amber "S2 off"; the others are ready (grey)."""
        rec = json.loads((pathlib.Path(__file__).resolve().parents[4]
                          / "configs/pipewire/limiter-record.json").read_text())
        channels = {e["node"]: {"node": e["node"], "dbfs": e["dbfs"], "limit": e["limit"],
                                "backstop": rec["backstop"][f"clamp_{e['node']}"]}
                    for e in rec["slots"].values()}
        pg = open_page(li.chips({"record": "ok", "checked": True, "ok": True, "reason": None,
                                 "failsafe": False, "channels": channels}, None))
        expect(_chip(pg, "S2")).to_have_text("S2 off", timeout=UI_TIMEOUT_MS)
        expect(_chip(pg, "S2")).to_have_class(AMBER)
        expect(_chip(pg, "S2")).to_have_attribute(
            "title", "No speaker on Sub 2: this output stays silent.")
        for chip in ("L", "R", "S1"):
            expect(_chip(pg, chip)).to_have_text(chip)
            expect(_chip(pg, chip)).to_have_class(GREY)

    def test_no_data_off_and_user_set_amber(self, open_page):
        """D-123: amber "L off" (no power data, silent; UX ade8f7c7) and amber
        "S1 ✎" (set by the owner; UX r4: never grey, never "ready")."""
        pg = open_page(section(
            limits={"left_hp": {"limit": "no-data", "dbfs": -48.0},
                    "right_hp": {"limit": "no-data", "dbfs": -48.0},
                    "sub1_lp": {"limit": "user-set", "dbfs": -20.0}},
            speakers={"L": "Wideband Self-Built v1", "R": "Wideband Self-Built v1"},
            data_dbfs={"S1": None}))
        for chip in ("L", "R"):
            expect(_chip(pg, chip)).to_have_text(f"{chip} off", timeout=UI_TIMEOUT_MS)
            expect(_chip(pg, chip)).to_have_class(AMBER)
        expect(_chip(pg, "L")).to_have_attribute(
            "title", "No power data for Wideband Self-Built v1: silent until you set "
                     "its limiter or enter its power data.")
        expect(_chip(pg, "S1")).to_have_text("S1 ✎")
        expect(_chip(pg, "S1")).to_have_class(AMBER)
        expect(_chip(pg, "S1")).to_have_attribute(
            "title", "Limiter set by you: -20.00 dBFS. Not checked against this speaker "
                     "(no power data).")
        _set(pg, section(limits={"sub1_lp": {"limit": "user-set", "dbfs": -20.0}},
                         data_dbfs={"S1": -14.87}))
        expect(_chip(pg, "S1")).to_have_attribute(
            "title", "Limiter set by you: -20.00 dBFS (from speaker data: -14.87 dBFS).",
            timeout=UI_TIMEOUT_MS)
        expect(_chip(pg, "S2")).to_have_text("S2")   # no limit key here: ready

    def test_peak_click_clears(self, open_page):
        pg = open_page(section(peaks={"S2": 2}))
        chip = _chip(pg, "S2")
        expect(chip).to_have_text("S2 PEAK 2", timeout=UI_TIMEOUT_MS)
        expect(chip).to_have_class(RED)
        expect(chip).to_have_attribute(
            "title", "A peak got past the Sub 2 limiter. The backstop caught it "
                     "(2 times). Click to clear.")
        with pg.expect_response(lambda r: r.url.endswith("/api/v1/limiter/backstop/clear")
                                and r.request.method == "POST") as info:
            chip.click()
        assert info.value.status == 200
        assert json.loads(info.value.request.post_data) == {"chip": "S2"}

    def test_non_peak_click_sends_nothing(self, open_page):
        pg = open_page(section(ok=False, reason="limiter missing: limiter_sub1 (x)"))
        posts = []
        pg.on("request", lambda r: posts.append(r.url) if "/limiter/" in r.url else None)
        expect(_chip(pg, "S1")).to_have_text("S1 ✕", timeout=UI_TIMEOUT_MS)
        _chip(pg, "S1").click()
        pg.wait_for_timeout(300)
        assert posts == []


class TestOpenRefusalLine:

    def test_limiter_refusal_shows_the_ux_words(self, open_page):
        pg = open_page()
        pg.route("**/api/v1/venue/current", lambda route: route.fulfill(
            status=200, content_type="application/json",
            body=json.dumps({"venue": "test", "gate_open": False, "has_pending_gains": False})))
        # F-609: the refusal shows in the status-bar Apply confirm, which
        # reads the venue's levels at the press.
        pg.route("**/api/v1/venue/detail*", lambda route: route.fulfill(
            status=200, content_type="application/json",
            body=json.dumps({"name": "test", "description": "", "channels": [
                {"key": "1_sat_l", "gain_node": "gain_left_hp", "gain_db": -35.0,
                 "gain_mult": 0.0178, "delay_ms": 0.0, "coefficients": "x"}]})))
        btn = pg.locator('[data-testid="panic-button"]')
        expect(btn).to_have_text("MUTED · Apply venue levels…", timeout=UI_TIMEOUT_MS)
        code, text = li.refusal_message("limiter missing: limiter_sub1 (x)")
        pg.route("**/api/v1/venue/gate/open", lambda route: route.fulfill(
            status=409, content_type="application/json",
            body=json.dumps({"ok": False, "error": code, "detail": text})))
        btn.click()
        apply = pg.locator('[data-testid="apply-levels-confirm"]')
        expect(apply).to_be_enabled(timeout=UI_TIMEOUT_MS)
        apply.click()
        status = pg.locator('[data-testid="apply-levels-refusal"]')
        expect(status).to_have_text(
            "Not applied: the Sub 1 limiter is missing, so Sub 1 is not protected.",
            timeout=UI_TIMEOUT_MS)
        expect(status).to_have_class(RED)
        expect(apply).to_be_hidden()

