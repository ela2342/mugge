"""Browser test: F-580, the MUTE title follows the gate state.

CI scratch 47172676667 (5 of 15 rounds): the first /ws/system frame after the
page loaded said "unknown" (the gate had just been opened), the next ones
"open", yet the status bar kept "Output state not confirmed: press to mute."
output-control.js notified the status bar only when the button's kind or
label changed; "MUTE" is the same label for open and unknown, only the title
differs. It now notifies on a title change too.
"""

import pytest
from playwright.sync_api import expect

from .test_f609_output_control_ui import _panic, _set, open_page  # noqa: F401

pytestmark = pytest.mark.browser

UI_TIMEOUT_MS = 5_000
TITLE_OPEN = "Mute all outputs now"
TITLE_UNKNOWN = "Output state not confirmed: press to mute."


def test_title_follows_unknown_to_open(open_page):  # noqa: F811
    pg = open_page(state="unknown")
    expect(_panic(pg)).to_have_attribute("title", TITLE_UNKNOWN, timeout=UI_TIMEOUT_MS)
    _set(pg, state="open")
    expect(_panic(pg)).to_have_attribute("title", TITLE_OPEN, timeout=UI_TIMEOUT_MS)
    expect(_panic(pg)).to_have_text("MUTE")


def test_title_follows_open_to_unknown(open_page):  # noqa: F811
    pg = open_page(state="open")
    expect(_panic(pg)).to_have_attribute("title", TITLE_OPEN, timeout=UI_TIMEOUT_MS)
    _set(pg, state="unknown")
    expect(_panic(pg)).to_have_attribute("title", TITLE_UNKNOWN, timeout=UI_TIMEOUT_MS)
