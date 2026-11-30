"""Browser test: F-637, the wizard preselects the ACTIVE profile.

UX (via the CM): preselect the active profile in the Speaker Profile list and
mark it "(active)"; picking another stays possible; with no active profile and
nothing chosen, the sentence "Choose a speaker profile first: no profile is
active, so there's nothing to measure for." stands next to the select. (The
server's 409 carries the UX's server text, F-631.)

The active profile is routed (the mock server has no loaded generation).
"""

import json
import re

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.browser

UI_TIMEOUT_MS = 5_000
NOTE = ("Choose a speaker profile first: no profile is active, so there's "
        "nothing to measure for.")


def _route_active(page, profile):
    page.route("**/api/v1/measurement/active-profile", lambda route: route.fulfill(
        status=200, content_type="application/json",
        body=json.dumps({"profile": profile})))


def _open_measure(page):
    page.locator('.nav-tab[data-view="measure"]').click()


def test_active_profile_is_preselected_and_marked(page):
    _route_active(page, "2way-80hz-sealed")
    _open_measure(page)
    sel = page.locator("#mw-setup-profile")
    expect(sel).to_have_value("2way-80hz-sealed", timeout=UI_TIMEOUT_MS)
    expect(sel.locator('option[value="2way-80hz-sealed"]')).to_have_text(
        "2way-80hz-sealed (active)")
    expect(page.locator('[data-testid="mw-setup-profile-note"]')).to_be_hidden()


def _start(page):
    return page.locator('[data-testid="start-measurement"]')


def test_the_choice_is_visible_above_start_on_the_idle_screen(page):
    """UX: the profile list sits on the IDLE screen, above START."""
    _route_active(page, "2way-80hz-sealed")
    _open_measure(page)
    sel = page.locator("#mw-idle #mw-setup-profile")
    expect(sel).to_be_visible(timeout=UI_TIMEOUT_MS)
    expect(sel).to_have_value("2way-80hz-sealed")
    assert sel.bounding_box()["y"] < _start(page).bounding_box()["y"]
    expect(_start(page)).to_be_enabled()


def test_another_profile_can_be_picked(page):
    _route_active(page, "2way-80hz-sealed")
    _open_measure(page)
    sel = page.locator("#mw-setup-profile")
    expect(sel).to_have_value("2way-80hz-sealed", timeout=UI_TIMEOUT_MS)
    other = sel.locator("option").nth(2).get_attribute("value")
    if other == "2way-80hz-sealed":
        other = sel.locator("option").nth(1).get_attribute("value")
    sel.select_option(other)
    expect(sel).to_have_value(other)
    # A re-fill (the next Measure tab show) keeps the choice.
    page.locator('.nav-tab[data-view="dashboard"]').click()
    _open_measure(page)
    page.wait_for_timeout(500)
    expect(sel).to_have_value(other)


def test_no_active_profile_disables_start_until_one_is_chosen(page):
    """UX: no active profile and no choice -> START is disabled and the
    sentence stands next to the select (the server's 409 is the backstop)."""
    _route_active(page, None)
    _open_measure(page)
    sel = page.locator("#mw-setup-profile")
    expect(sel.locator("option").nth(1)).to_be_attached(timeout=UI_TIMEOUT_MS)
    expect(sel).to_have_value("")
    note = page.locator('[data-testid="mw-setup-profile-note"]')
    expect(note).to_have_text(NOTE)
    expect(note).to_be_visible()
    expect(_start(page)).to_be_disabled()
    assert "(active)" not in (sel.text_content() or "")
    sel.select_option("2way-80hz-sealed")
    expect(note).to_be_hidden()
    expect(_start(page)).to_be_enabled()
