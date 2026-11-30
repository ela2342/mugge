"""Browser tests: D-123, speakers without power data and user-set limiters.

Owner, verbatim: "For speakers without data, I want a fat warning and a way
to adjust the settings." and "The only safe value for an unknown speaker is
negative infinity." Texts: UX r4 ad396409 + team-lead's changes + the silent
addendum ade8f7c7.

- Speakers section: at the top, one amber box per no-data speaker, with the
  field "Limiter for <speaker> (dBFS)", "Set limiter", the owner's note
  under the field and the power-data alternative; a user-set speaker gets
  the smaller "set by you" line with [Change].
- Activate result: one amber line per no-data speaker.
- Identity detail: the same warning when the identity has no power data.
The status-bar chips ("L off", "L ✎") are in test_limiter_chips_ui.py.

The previews run the real server code on the repo's profiles
(pa-2way-80hz-s218: its mains identity has no power data). Every write
(PUT profile, Activate) and the active-profile read are routed, so nothing
in the repo changes.
"""

import json
import re

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.browser

UI_TIMEOUT_MS = 5_000
S218 = "pa-2way-80hz-s218"
NODATA_TEXT = ("No power data for Wideband Self-Built v1 (Left, Right): this speaker "
               "stays silent until you set its limiter or enter its power data.")


def _route_active(page, profile):
    page.route("**/api/v1/speakers/active-profile", lambda route: route.fulfill(
        status=200, content_type="application/json",
        body=json.dumps({"profile": profile, "generation": "g7" if profile else None})))


def _route_put(page, seen):
    def handle(route):
        if route.request.method == "PUT":
            seen.append(json.loads(route.request.post_data))
            route.fulfill(status=200, content_type="application/json",
                          body=json.dumps({"saved": True}))
        else:
            route.continue_()
    page.route(f"**/api/v1/speakers/profiles/{S218}", handle)


def _open_config(page):
    page.locator('.nav-tab[data-view="config"]').click()


def _box(page):
    return page.locator('[data-testid="spk-nodata-box"]')


def test_active_profile_without_power_data_shows_the_box_at_the_top(page):
    _route_active(page, S218)
    _open_config(page)
    box = _box(page)
    expect(box).to_have_count(1, timeout=UI_TIMEOUT_MS)
    expect(box).to_contain_text("⚠ " + NODATA_TEXT)
    expect(box).to_have_class(re.compile(r"\blim-notice-banner\b"))
    expect(box.get_by_label("Limiter for Wideband Self-Built v1 (dBFS)")).to_be_visible()
    expect(box.locator('[data-testid="spk-limiter-set"]')).to_have_text("Set limiter")
    expect(box).to_contain_text(re.compile(r"max -?\d+\.\d\d dBFS \(amp limit\)"))
    note = box.locator('[data-testid="spk-limiter-note"]')
    expect(note).to_have_text(re.compile(
        r"^No power data for this speaker, so this value is not checked against it "
        r"— only capped at the amp limit \(-?\d+\.\d\d dBFS\)\.$"))
    expect(box).to_contain_text(
        "Or enter its power (W, continuous) and impedance (Ω) from the data sheet "
        "below; the limiter is then computed for you.")


def test_no_box_for_a_profile_with_power_data(page):
    _route_active(page, None)
    _open_config(page)
    page.locator('#spk-profile-list [data-name="2way-200hz-markaudio-ultimax"]').click()
    expect(page.locator('[data-testid="profile-limiter-preview"]')).to_contain_text(
        "Limiters", timeout=UI_TIMEOUT_MS)
    expect(_box(page)).to_have_count(0)


def test_selected_profile_shows_its_box_and_silent_slots(page):
    _route_active(page, None)
    _open_config(page)
    page.locator(f'#spk-profile-list [data-name="{S218}"]').click()
    expect(_box(page)).to_have_count(1, timeout=UI_TIMEOUT_MS)
    expect(page.locator('[data-testid="profile-limiter-preview"]')).to_contain_text(
        "silent (no power data)")


def test_set_limiter_on_an_inactive_profile_saves_both_mains(page):
    seen = []
    _route_active(page, "2way-200hz-markaudio-ultimax")
    _route_put(page, seen)
    _open_config(page)
    page.locator(f'#spk-profile-list [data-name="{S218}"]').click()
    box = _box(page)
    expect(box).to_have_count(1, timeout=UI_TIMEOUT_MS)
    box.locator('[data-testid="spk-limiter-input"]').fill("-30")
    box.locator('[data-testid="spk-limiter-set"]').click()
    expect(page.locator('[data-testid="spk-limiter-saved"]')).to_have_text(
        "Saved. The new limit takes effect after the next Activate of this profile.",
        timeout=UI_TIMEOUT_MS)
    assert len(seen) == 1
    spk = seen[0]["speakers"]
    assert spk["sat_left"]["limiter_ceiling_override_dbfs"] == -30
    assert spk["sat_right"]["limiter_ceiling_override_dbfs"] == -30
    assert "limiter_ceiling_override_dbfs" not in spk["sub1"]


def test_set_limiter_above_the_cap_is_capped_visibly(page):
    seen = []
    _route_active(page, "2way-200hz-markaudio-ultimax")
    _route_put(page, seen)
    _open_config(page)
    page.locator(f'#spk-profile-list [data-name="{S218}"]').click()
    box = _box(page)
    expect(box).to_have_count(1, timeout=UI_TIMEOUT_MS)
    cap = float(box.locator('[data-testid="spk-limiter-input"]').get_attribute("max"))
    box.locator('[data-testid="spk-limiter-input"]').fill("0")
    box.locator('[data-testid="spk-limiter-set"]').click()
    expect(page.locator('[data-testid="spk-limiter-saved"]')).to_contain_text(
        f"Set to the amp limit, {cap:.2f} dBFS.", timeout=UI_TIMEOUT_MS)
    assert seen[0]["speakers"]["sat_left"]["limiter_ceiling_override_dbfs"] == cap


def test_set_limiter_on_the_active_profile_publishes_with_the_restart_prompt(page):
    """team-lead: Set limiter on the active profile publishes like Activate,
    with the existing "Amps off? + restart" prompt (no restart-skip)."""
    seen, activations = [], []
    _route_active(page, S218)
    _route_put(page, seen)

    def activate(route):
        activations.append(1)
        route.fulfill(status=200, content_type="application/json", body=json.dumps({
            "activated": True, "profile": S218, "display_name": "PA S218",
            "generation": "g8", "restart_required": True, "gate": "closed",
            "reload_warning": "Amps off?", "limiter_notices": []}))
    page.route("**/api/v1/speakers/profiles/*/activate", activate)
    _open_config(page)
    box = _box(page)
    expect(box).to_have_count(1, timeout=UI_TIMEOUT_MS)
    box.locator('[data-testid="spk-limiter-input"]').fill("-30")
    box.locator('[data-testid="spk-limiter-set"]').click()
    expect(page.locator('[data-testid="spk-limiter-saved"]')).to_have_text(
        "Stored PA S218 as g8. It takes effect after the audio engine restart (see "
        "Filters below). Outputs are muted.", timeout=UI_TIMEOUT_MS)
    assert len(seen) == 1 and len(activations) == 1
    expect(page.locator("#fir-reload-section")).not_to_have_class(
        re.compile(r"\bhidden\b"), timeout=UI_TIMEOUT_MS)


def test_user_set_line_with_change(page):
    _route_active(page, S218)
    text = ("Limiter for Wideband Self-Built v1 (Left, Right) set by you: -30.00 dBFS. "
            "Your value, not checked against this speaker.")
    page.route(f"**/api/v1/speakers/profiles/{S218}/limiter-preview", lambda route: route.fulfill(
        status=200, content_type="application/json", body=json.dumps({
            "profile": S218, "slots": {}, "findings": [], "notices": [{
                "kind": "user_set", "speaker": "Wideband Self-Built v1",
                "speaker_keys": ["sat_left", "sat_right"], "chips": ["L", "R"],
                "dbfs": -30.0, "override_dbfs": -30.0, "data_dbfs": None, "cap_dbfs": -4.2,
                "clamped": False, "text": text,
                "field_note": "No power data for this speaker, so this value is not checked "
                              "against it — only capped at the amp limit (-4.20 dBFS)."}]})))
    _open_config(page)
    line = page.locator('[data-testid="spk-userset-line"]')
    expect(line).to_contain_text("✎ " + text, timeout=UI_TIMEOUT_MS)
    expect(line.locator('[data-testid="spk-limiter-input"]')).to_be_hidden()
    line.locator('[data-testid="spk-limiter-change"]').click()
    expect(line.locator('[data-testid="spk-limiter-input"]')).to_have_value("-30.00")
    expect(_box(page)).to_have_count(0)


def test_identity_without_power_data_shows_the_warning(page):
    _route_active(page, None)
    _open_config(page)
    page.locator('#spk-identity-list [data-name="wideband-selfbuilt-v1"]').click()
    expect(page.locator('[data-testid="identity-nodata-banner"]')).to_have_text(
        "⚠ No power data for Wideband Self-Built v1: this speaker stays silent until "
        "you set its limiter or enter its power data.", timeout=UI_TIMEOUT_MS)


def test_identity_form_power_and_impedance_labels(page):
    _route_active(page, None)
    _open_config(page)
    page.locator('#spk-identity-list [data-name="wideband-selfbuilt-v1"]').click()
    page.locator("#spk-edit-btn").click()
    expect(page.locator('label[for="spk-f-max-power"]')).to_have_text(
        "Power (W, continuous) ?", timeout=UI_TIMEOUT_MS)
    expect(page.locator('label[for="spk-f-max-power"] .spk-help')).to_have_attribute(
        "data-tip", "From the data sheet: continuous (RMS/AES) power, not peak or program.")
    expect(page.locator('label[for="spk-f-impedance"]')).to_have_text("Impedance (Ω, nominal) ?")
    expect(page.locator("#spk-f-min-impedance")).to_have_count(0)


def test_activate_result_lists_the_no_data_speakers(page):
    _route_active(page, None)
    notices = [
        {"kind": "no_power_data", "text": NODATA_TEXT, "chips": ["L", "R"]},
        {"kind": "user_set", "text": "Limiter for S218 (Sub 1) set by you: -20.00 dBFS. "
                                     "Your value, not checked against this speaker.",
         "chips": ["S1"]}]
    page.route("**/api/v1/speakers/profiles/*/activate", lambda route: route.fulfill(
        status=200, content_type="application/json", body=json.dumps({
            "activated": True, "profile": "p", "display_name": "P", "generation": "g9",
            "restart_required": True, "gate": "closed", "reload_warning": "Amps off?",
            "limiter_notices": notices})))
    _open_config(page)
    page.locator(f'#spk-profile-list [data-name="{S218}"]').click()
    btn = page.locator("#spk-activate-btn")
    expect(btn).to_be_visible(timeout=UI_TIMEOUT_MS)
    btn.click()
    lines = page.locator('[data-testid="activate-limiter-notice"]')
    expect(lines).to_have_count(1, timeout=UI_TIMEOUT_MS)     # UX r4 §3: no-data only
    expect(lines).to_have_text("⚠ " + NODATA_TEXT)
    expect(page.locator("#fir-reload-section")).not_to_have_class(
        re.compile(r"\bhidden\b"), timeout=UI_TIMEOUT_MS)


def test_pending_restart_note(page):
    """F-637 (Arch): when the published generation differs from the one
    PipeWire runs, the Speakers tab says the values apply after the restart."""
    page.route("**/api/v1/speakers/active-profile", lambda route: route.fulfill(
        status=200, content_type="application/json", body=json.dumps({
            "profile": S218, "generation": "g8", "loaded_generation": "g7",
            "pending": True})))
    _open_config(page)
    note = page.locator('[data-testid="spk-pending-restart"]')
    expect(note).to_have_text(       # UX's final wording, verbatim
        "These values apply after the next audio engine restart; until then the "
        "previous set (g7) is still playing.", timeout=UI_TIMEOUT_MS)
    expect(note).to_have_class(re.compile(r"\bc-warning\b"))     # amber
    expect(_box(page)).to_have_count(1)


def test_no_pending_note_when_running_the_published_set(page):
    _route_active(page, S218)          # no "pending" key: running = published
    _open_config(page)
    expect(_box(page)).to_have_count(1, timeout=UI_TIMEOUT_MS)
    expect(page.locator('[data-testid="spk-pending-restart"]')).to_have_count(0)
