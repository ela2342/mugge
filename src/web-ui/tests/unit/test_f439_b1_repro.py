"""Defect repros for F-439 B1 (AD 58c0c7ec, Arch 2aee0f77 R4, AE e5933338 G1).

GM's CloseGate zeroes only its fixed 8 names (watchdog.rs
GAIN_PARAM_NAMES).  On an N-way convolver the other gain_* params keep
playing after MUTE, the D-043 activation mute and Close Gate.  Each test
is red at base 8c23f93f and green at the fix.  They use only interfaces
that exist at base (the three HTTP routes), with the ``f439_fakes`` at
the process boundary, so they run unchanged on both.

    T1  POST /api/v1/audio/mute on a 3-way convolver.
    T2  POST /api/v1/speakers/profiles/{name}/activate: the D-043 mute
        leaves every gain at 0 before the config is generated.
    T7  POST /api/v1/venue/gate/close on the same convolver (AE G1.2).
"""

import subprocess
import types

import pytest

from app import pw_helpers, venue_routes

from .f439_fakes import GAIN_NAMES, FakeGM, FakePipeWire, three_way_gains
from .test_speaker_routes import _patch_pw_gen, activate_dir  # noqa: F401


@pytest.fixture()
def fake_pw(monkeypatch):
    """A 3-way convolver: 6 speaker + 4 monitor gains, distinct, non-zero."""
    pw = FakePipeWire()
    pw.mults = three_way_gains()
    monkeypatch.setattr(pw_helpers, "subprocess", types.SimpleNamespace(
        run=pw.run, TimeoutExpired=subprocess.TimeoutExpired,
        CompletedProcess=subprocess.CompletedProcess))
    return pw


@pytest.fixture()
def gm(monkeypatch, fake_pw):
    """A started FakeGM, gate open, wired into venue_routes."""
    with FakeGM(gate="open", pw=fake_pw) as fake:
        monkeypatch.setattr(venue_routes, "MOCK_MODE", False)
        monkeypatch.setattr(venue_routes, "GM_HOST", "127.0.0.1")
        monkeypatch.setattr(venue_routes, "GM_PORT", fake.port)
        yield fake


def _live(mults: dict) -> dict:
    return {n: m for n, m in mults.items() if m != 0.0}


def test_three_way_fake_shape(fake_pw):
    """R4 + QE C2: 10 generated names, 6 beyond GM's 8, distinct non-zero."""
    names = set(fake_pw.mults)
    assert len(names) == 10, sorted(names)
    assert len(names - set(GAIN_NAMES)) == 6, sorted(names - set(GAIN_NAMES))
    assert all(m != 0.0 for m in fake_pw.mults.values())
    assert len(set(fake_pw.mults.values())) == 10


@pytest.mark.parametrize("route", [
    "/api/v1/audio/mute",          # T1
    "/api/v1/venue/gate/close",    # T7
])
def test_B1_close_zeroes_every_gain(gm, fake_pw, client, route):
    """T1 / T7: after MUTE or Close Gate every gain_* reads 0, and 200."""
    resp = client.post(route)
    assert _live(fake_pw.mults) == {}, (
        f"{route} left gains playing: {_live(fake_pw.mults)}")
    assert gm.gate == "closed"
    assert resp.status_code == 200, resp.text
    assert resp.json()["ok"] is True


def test_B1_activation_mutes_every_gain(monkeypatch, gm, fake_pw,
                                        activate_dir):  # noqa: F811
    """T2: the D-043 mute leaves all 10 at 0 before the new filters are
    published (F-348: a coefficient generation, no config write)."""
    from starlette.testclient import TestClient

    import app.speaker_routes as mod
    from app.main import app

    monkeypatch.setenv("PI_AUDIO_MOCK", "0")
    at_generation = {}

    def publish(name):
        at_generation.update(fake_pw.mults)
        return {"deployed": True, "generation": "g7", "reload_warning": "Amps off?"}

    monkeypatch.setattr(mod, "_publish_profile", publish)
    resp = TestClient(app).post("/api/v1/speakers/profiles/test-2way/activate")
    assert at_generation, f"the filters were never published: {resp.text}"
    assert _live(at_generation) == {}, (
        f"gains playing when the config was generated: {_live(at_generation)}")
    assert resp.status_code == 200, resp.text
    assert resp.json()["activated"] is True
