"""Browser test: after Activate, the existing "Amps off? + restart" prompt.

F-348 (team-lead default): an activated profile is a new coefficient
generation that takes effect at the audio-engine restart; the Config tab
shows the SAME prompt as Filters > Deploy (fir-reload-section), no new UI
element. The activation response is routed (the mock has no store).
"""

import json
import re

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.browser

UI_TIMEOUT_MS = 5_000


def test_activate_shows_the_restart_prompt(page):
    page.route("**/api/v1/speakers/profiles/*/activate", lambda route: route.fulfill(
        status=200, content_type="application/json", body=json.dumps({
            "activated": True, "profile": "p", "display_name": "P", "generation": "g9",
            "restart_required": True, "gate": "closed", "reload_warning": "Amps off?"})))
    page.locator('.nav-tab[data-view="config"]').click()
    expect(page.locator("#fir-reload-section")).to_have_class(re.compile(r"\bhidden\b"))
    page.locator("#spk-profile-list [data-name]").first.click()
    btn = page.locator("#spk-activate-btn")
    expect(btn).to_be_visible(timeout=UI_TIMEOUT_MS)
    btn.click()
    status = page.locator("#spk-detail-status")
    expect(status).to_have_text(       # UX F1 (#99), verbatim
        "Stored P as g9. It takes effect after the audio engine restart (see Filters "
        "below). The gate is closed.", timeout=UI_TIMEOUT_MS)
    expect(status).to_have_class(re.compile(r"\bc-warning\b"))
    section = page.locator("#fir-reload-section")
    expect(section).not_to_have_class(re.compile(r"\bhidden\b"), timeout=UI_TIMEOUT_MS)
    expect(section).to_contain_text("Amps off? New filters take effect when the audio engine restarts.")
    expect(page.locator("#fir-reload-confirm-cb")).not_to_be_checked()
    expect(page.locator("#fir-reload-btn")).to_be_disabled()
