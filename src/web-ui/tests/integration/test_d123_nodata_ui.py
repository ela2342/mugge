"""Browser tests: D-123, speakers without power data and user overrides.

Owner, verbatim: "For speakers without data, I want a fat warning and a way
to adjust the settings." The fat warning shows on the Speakers tab (limiter
preview of a profile, and an identity without power data), in the Activate
result, and in the status bar; the profile editor has a per-speaker ceiling
override with the AE's risk line next to it.

The Speakers-tab preview runs the real server code against the repo's
profiles (pa-2way-80hz-s218: its mains identity has no power data). The
Activate response is routed (the mock has no store). The status bar's
notices come from /ws/system ``limiter.notices``; the mock has no GM limiter
status, so an init script injects the section (as test_limiter_chips_ui.py).
"""

import json
import re

import pytest
from playwright.sync_api import expect

from app import limiter_notices as ln

from .test_limiter_chips_ui import WS_LIMITER_OVERRIDE

pytestmark = pytest.mark.browser

UI_TIMEOUT_MS = 5_000
NODATA_TEXT = ("No power data for Wideband Self-Built v1 (Left, Right): limiter held at "
               "the safe floor (-33.85 dBFS), PA will be quieter than it can be.")


def _open_config(page):
    page.locator('.nav-tab[data-view="config"]').click()


def test_profile_without_power_data_shows_the_fat_warning(page):
    _open_config(page)
    page.locator('#spk-profile-list [data-name="pa-2way-80hz-s218"]').click()
    notice = page.locator('[data-testid="profile-limiter-notice"][data-kind="no_power_data"]')
    expect(notice).to_have_text(NODATA_TEXT, timeout=UI_TIMEOUT_MS)
    expect(notice).to_have_class(re.compile(r"\blim-notice-banner\b"))
    expect(page.locator('[data-testid="profile-limiter-preview"]')).to_contain_text("fail-safe")


def test_profile_with_power_data_shows_no_warning(page):
    _open_config(page)
    page.locator('#spk-profile-list [data-name="2way-200hz-markaudio-ultimax"]').click()
    expect(page.locator('[data-testid="profile-limiter-preview"]')).to_contain_text(
        "Limiter ceilings", timeout=UI_TIMEOUT_MS)
    expect(page.locator('[data-testid="profile-limiter-notice"]')).to_have_count(0)


def test_identity_without_power_data_shows_the_warning(page):
    _open_config(page)
    page.locator('#spk-identity-list [data-name="wideband-selfbuilt-v1"]').click()
    expect(page.locator('[data-testid="identity-nodata-banner"]')).to_contain_text(
        "No power data for Wideband Self-Built v1", timeout=UI_TIMEOUT_MS)


def test_activate_result_shows_the_fat_warning(page):
    notice = ln.notices({
        "combined_left_hp.wav": {"speaker": "sat_left", "dbfs": -33.85, "limit": "fail-safe"},
        "combined_right_hp.wav": {"speaker": "sat_right", "dbfs": -33.85, "limit": "fail-safe"}},
        {"speakers": {"sat_left": {"identity": "wb", "channel": 0},
                      "sat_right": {"identity": "wb", "channel": 1}}},
        {"wb": {"name": "Wideband Self-Built v1"}})
    page.route("**/api/v1/speakers/profiles/*/activate", lambda route: route.fulfill(
        status=200, content_type="application/json", body=json.dumps({
            "activated": True, "profile": "p", "display_name": "P", "generation": "g9",
            "restart_required": True, "gate": "closed", "reload_warning": "Amps off?",
            "limiter_notices": notice})))
    _open_config(page)
    page.locator('#spk-profile-list [data-name="pa-2way-80hz-s218"]').click()
    btn = page.locator("#spk-activate-btn")
    expect(btn).to_be_visible(timeout=UI_TIMEOUT_MS)
    btn.click()
    expect(page.locator('[data-testid="activate-limiter-notice"]')).to_have_text(
        NODATA_TEXT, timeout=UI_TIMEOUT_MS)


def test_profile_editor_has_the_override_and_the_risk_line(page):
    _open_config(page)
    page.locator('#spk-profile-list [data-name="pa-2way-80hz-s218"]').click()
    page.locator("#spk-edit-btn").click()
    expect(page.locator('[data-testid="spk-override-risk"]')).to_be_visible(timeout=UI_TIMEOUT_MS)
    inputs = page.locator('[data-testid="spk-override-input"]')
    expect(inputs.first).to_have_value("")          # empty = computed (auto)


@pytest.fixture()
def status_page(browser, mock_server):
    contexts, errors = [], []

    def _open(limiter):
        context = browser.new_context()
        contexts.append(context)
        context.add_init_script(script=f"({WS_LIMITER_OVERRIDE})({json.dumps(limiter)});")
        pg = context.new_page()
        pg.on("pageerror", lambda exc: errors.append(str(exc)))
        pg.goto(mock_server)
        return pg

    yield _open
    for c in contexts:
        c.close()
    assert not errors, f"uncaught page errors: {errors}"


def test_status_bar_shows_the_fat_warning(status_page):
    notices = ln.notices(
        {"combined_left_hp.wav": {"speaker": "sat_left", "dbfs": -33.85, "limit": "fail-safe"},
         "combined_right_hp.wav": {"speaker": "sat_right", "dbfs": -33.85, "limit": "fail-safe"}},
        {"speakers": {"sat_left": {"identity": "wb", "channel": 0},
                      "sat_right": {"identity": "wb", "channel": 1}}},
        {"wb": {"name": "Wideband Self-Built v1"}})
    pg = status_page({"chips": {}, "notices": notices})
    el = pg.locator('[data-testid="sb-lim-notice"]')
    expect(el).to_be_visible(timeout=UI_TIMEOUT_MS)
    expect(el).to_contain_text("NO POWER DATA: Wideband Self-Built v1 (L R)")
    expect(el).to_have_attribute("title", NODATA_TEXT)


def test_status_bar_hides_the_warning_without_notices(status_page):
    pg = status_page({"chips": {}, "notices": []})
    pg.wait_for_function("document.getElementById('sb-dsp-state').textContent !== '--'",
                         timeout=UI_TIMEOUT_MS)
    expect(pg.locator('[data-testid="sb-lim-notice"]')).to_be_hidden()
