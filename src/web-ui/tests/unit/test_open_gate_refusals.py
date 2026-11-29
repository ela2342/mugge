"""Open Gate refusals from GM, mapped to codes the browser keys its text on.

- F-320 E (UX r1 74edd8a7): GM's ``gate_state_unknown`` code while it
  confirms every gain at 0 after its start -> 409 ``gate_state_unknown``.
- UX r2 b8717e63 states 2/3: a limiter-guard refusal -> 409
  ``limiter_missing`` / ``limiter_mismatch`` with the UX words.
- Anything else keeps the existing 400 ``open_gate_failed`` with GM's text.
"""

import pytest
from starlette.testclient import TestClient

from app import venue_routes
from app.main import app
from graph_manager_client import GraphManagerError  # tests/conftest.py path


class _GM:
    def __init__(self, error):
        self.error = error

    def open_gate(self):
        raise GraphManagerError(f"GraphManager command 'open_gate' failed: {self.error}")

    def get_gate(self):
        return {"gate_open": False}

    def close(self):
        pass


@pytest.fixture()
def refuse(monkeypatch):
    def _set(error):
        monkeypatch.setattr(venue_routes, "_gm_client", lambda: _GM(error))
        return TestClient(app).post("/api/v1/venue/gate/open")
    return _set


def test_gate_state_unknown_code(refuse):
    resp = refuse("gate_state_unknown: GraphManager has not yet read all gains back at 0")
    assert resp.status_code == 409
    body = resp.json()
    assert body["error"] == "gate_state_unknown"
    assert body["detail"].startswith("gate_state_unknown: ")


def test_limiter_missing(refuse):
    resp = refuse("limiter missing: limiter_sub2 (not in the running convolver)")
    assert resp.status_code == 409
    assert resp.json()["error"] == "limiter_missing"
    assert resp.json()["detail"] == (
        "Gate not opened: the Sub 2 limiter is missing, so Sub 2 is not protected.")


def test_other_error_keeps_gm_text(refuse):
    resp = refuse("watchdog latched: x")
    assert resp.status_code == 400
    assert resp.json()["error"] == "open_gate_failed"
    assert "watchdog latched" in resp.json()["detail"]


def test_text_mentioning_the_code_is_not_the_code(refuse):
    """Keyed on the leading code, not on a match anywhere in the text."""
    resp = refuse("no venue loaded (gate_state_unknown: not this)")
    assert resp.status_code == 400
