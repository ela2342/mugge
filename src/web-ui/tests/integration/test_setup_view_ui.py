"""US-184 "What the setup does": the standalone renderer (static/js/setup-view.js).

UX design r1 89151e3f sections 1-3 and 5. The renderer alone: each test loads
ONLY setup-view.js into an empty page on the mock server's origin (the page
mount is covered by test_setup_view_mount_ui.py) and answers GET /api/v1/setup-view by page.route with
a view built here, in the shape setup_view.compute returns.

    - gate OPEN: solid lines, no banner; a line per drawn channel, the limit lines
    - gate CLOSED: the amber banner text; lines faded + dashed
    - gate UNKNOWN: the red banner text
    - muted / unreadable channels: no line, the legend says why
    - nothing readable: "Can't read the running setup"
    - restart pending: "g13 runs after the next audio engine restart"
    - legend tap hides / shows a channel
    - preview (opts.after): the "after" set is dashed; the legend shows a -> b
    - the re-read button GETs again (and never POSTs)
"""

import copy
import json
from pathlib import Path

import pytest
from playwright.sync_api import expect

JS = Path(__file__).resolve().parents[2] / "static" / "js" / "setup-view.js"
F = [round(20 * (1000 ** (i / 199)), 2) for i in range(200)]
LABELS = [("left", "Left"), ("right", "Right"), ("sub1", "Sub 1"), ("sub2", "Sub 2"),
          ("hp_l", "HP L"), ("hp_r", "HP R"), ("iem_l", "IEM L"), ("iem_r", "IEM R")]


def chan(key, label, i, state="ok", gain=-35.0, limit=None, reason=""):
    return {"key": key, "label": label, "index": i, "sum_lr": key.startswith("sub"),
            "state": state, "reason": reason, "gain_db": gain if state == "ok" else None,
            "gain_source": "venue", "delay_ms": 0.0 if i < 4 else None, "limit_dbfs": limit,
            "db": [gain] * len(F) if state == "ok" else None}


def view(gate="open", **over):
    chans = [chan("left", "Left", 0, limit=-33.8), chan("right", "Right", 1, limit=-33.8),
             chan("sub1", "Sub 1", 2, gain=-27.0, limit=-14.8),
             chan("sub2", "Sub 2", 3, state="muted", reason="muted (venue)")]
    chans += [chan(k, l, i + 4, state="muted", reason="muted (venue)") for i, (k, l) in enumerate(LABELS[4:])]
    v = {"read_at": "12:03:05", "gate": gate,
         "lines_are": {"open": "live", "closed": "after_open_gate"}.get(gate, "worst_case"),
         "venue": "home-lab-knobs-up", "filters": {"loaded": "g12", "current": "g12", "restart_needed": False},
         "freqs_hz": F, "channels": chans, "message": ""}
    v.update(over)
    return v


@pytest.fixture()
def sv_page(browser, mock_server):
    ctx = browser.new_context(viewport={"width": 1280, "height": 900})
    pg = ctx.new_page()
    errors = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    pg.goto(f"{mock_server}/static/js/setup-view.js")  # the mock server's origin
    pg.set_content('<html><body><div id="v"></div></body></html>')
    pg.add_script_tag(path=str(JS))
    requests = []
    pg.on("request", lambda r: requests.append((r.method, r.url)) if "setup-view" in r.url and r.url.endswith("setup-view") else None)

    def serve(v):
        pg.unroute("**/api/v1/setup-view")
        pg.route("**/api/v1/setup-view", lambda route: route.fulfill(
            status=200, content_type="application/json", body=json.dumps(v)))

    def mount(v, after=None):
        serve(v)
        pg.evaluate("a => SetupView.mount(document.getElementById('v'), a ? {after: a} : {})", after)
        expect(pg.locator(".setup-view")).to_have_count(1, timeout=5_000)

    pg.serve, pg.mount, pg.requests = serve, mount, requests
    yield pg
    ctx.close()
    assert not errors, errors


def test_open_gate_draws_solid_lines_and_limits_no_banner(sv_page):
    sv_page.mount(view("open"))
    box = sv_page.locator(".setup-view")
    expect(box).to_have_attribute("data-gate", "open")
    expect(sv_page.locator(".setup-view-banner")).to_have_count(0)
    paths = sv_page.locator("path[data-set='now']")
    expect(paths).to_have_count(3)  # left, right, sub1 (the rest muted)
    assert sv_page.locator("path[data-channel='left']").get_attribute("stroke-dasharray") == ""
    expect(sv_page.locator("line[data-limit]")).to_have_count(3)
    expect(box).to_contain_text("Showing: filters g12 (running) · venue home-lab-knobs-up · gate OPEN · 12:03:05")
    expect(box).to_contain_text("Left limit -33.8")
    expect(box).to_contain_text("output level before the limiter (dBFS)")


def test_closed_gate_banner_and_faded_dashed_lines(sv_page):
    sv_page.mount(view("closed"))
    expect(sv_page.locator(".setup-view-banner[data-banner='closed']")).to_have_text(
        "Gate CLOSED: nothing reaches the speakers now. The lines show what you get after OPEN GATE.")
    p = sv_page.locator("path[data-channel='left']")
    assert p.get_attribute("stroke-dasharray") == "6,4" and p.get_attribute("opacity") == "0.55"


def test_unknown_gate_red_banner_lines_as_open(sv_page):
    sv_page.mount(view("unknown"))
    expect(sv_page.locator(".setup-view-banner[data-banner='unknown']")).to_have_text(
        "Gate state unknown: outputs may be live")
    assert sv_page.locator("path[data-channel='left']").get_attribute("stroke-dasharray") == ""


def test_legend_values_muted_unreadable_and_sub_note(sv_page):
    v = view("open")
    v["channels"][1] = chan("right", "Right", 1, state="unreadable", reason="can't read the filter (combined_right_hp.wav)")
    sv_page.mount(v)
    leg = sv_page.locator(".setup-view-legend")
    expect(leg.locator("[data-channel='left'] .setup-view-values")).to_have_text(
        "gain -35.0 dB · delay 0.00 ms · limit -33.8 dBFS")
    expect(leg.locator("[data-channel='right'] .setup-view-values")).to_have_text(
        "can't read the filter (combined_right_hp.wav)")
    expect(leg.locator("[data-channel='sub2'] .setup-view-values")).to_have_text("muted (venue) · no line")
    expect(leg.locator("[data-channel='sub1'] .setup-view-subnote")).to_have_text(
        "(same signal on L and R (bass is usually mono))")
    expect(sv_page.locator("path[data-channel='right']")).to_have_count(0)


def test_nothing_readable_says_so(sv_page):
    v = view("closed", message="Can't read the running setup")
    for c in v["channels"]:
        c.update(state="unreadable", reason="can't read the filter (the loaded generation is unknown)", db=None)
    sv_page.mount(v)
    expect(sv_page.locator(".setup-view-empty")).to_have_text("Can't read the running setup")
    expect(sv_page.locator("svg.setup-view-graph")).to_have_count(0)


def test_restart_pending_note(sv_page):
    sv_page.mount(view("open", filters={"loaded": "g12", "current": "g13", "restart_needed": True}))
    expect(sv_page.locator(".setup-view-restart")).to_have_text("g13 runs after the next audio engine restart")


def test_legend_tap_hides_and_shows_a_channel(sv_page):
    sv_page.mount(view("open"))
    sv_page.locator(".setup-view-legend [data-channel='left']").click()
    expect(sv_page.locator("path[data-channel='left']")).to_have_count(0)
    sv_page.locator(".setup-view-legend [data-channel='left']").click()
    expect(sv_page.locator("path[data-channel='left']")).to_have_count(1)


def test_preview_after_set_is_dashed_with_a_to_b_gains(sv_page):
    now = view("open")
    after = copy.deepcopy(now)
    after["channels"][0] = chan("left", "Left", 0, gain=-33.0, limit=-33.8)
    sv_page.mount(now, after=after)
    a = sv_page.locator("path[data-channel='left'][data-set='after']")
    expect(a).to_have_count(1)
    assert a.get_attribute("stroke-dasharray") == "6,4"
    expect(sv_page.locator(".setup-view-legend [data-channel='left'] .setup-view-values")).to_contain_text(
        "gain -35.0 → -33.0 dB")


def test_reread_gets_again_and_never_posts(sv_page):
    sv_page.mount(view("closed"))
    sv_page.serve(view("open"))
    sv_page.locator(".setup-view-reread").click()
    expect(sv_page.locator(".setup-view")).to_have_attribute("data-gate", "open")
    assert all(m == "GET" for m, _ in sv_page.requests) and len(sv_page.requests) >= 2


def test_phone_width_renders_full_width(browser, mock_server):
    ctx = browser.new_context(viewport={"width": 390, "height": 844})
    pg = ctx.new_page()
    pg.goto(f"{mock_server}/static/js/setup-view.js")
    pg.set_content('<html><body style="margin:0"><div id="v"></div></body></html>')
    pg.add_script_tag(path=str(JS))
    pg.evaluate("v => SetupView.render(document.getElementById('v'), v)", view("open"))
    w = pg.locator("svg.setup-view-graph").bounding_box()["width"]
    assert w >= 380, w
    ctx.close()
