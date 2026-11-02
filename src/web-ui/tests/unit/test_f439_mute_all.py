"""gain_guard.mute_all failure paths and the mute_unverified latch (F-439 B1).

Arch 2aee0f77 R1-R4 and AE e5933338 G1; the closers T1/T2/T7 are in
test_f439_b1_repro.py.  The same 3-way fake (``f439_fakes``) throughout.

    T3  GM unreachable or erroring: every gain still zeroed, 502
        close_gate_failed, and the status bar does not read closed.
    T4  no convolver, or no gain_* on it: 502 mute_unverified, and no
        write to GM's fixed 8 (no fallback).
    T5  a write fails or a read-back stays non-zero: 502 naming that
        channel; activation gives mute_failed and writes no config.
    T6  the latch: "unknown" after T5 until an ok mute or a confirmed
        Open Gate.
    Q1  a gain that pw-dump leaves out is still found via pw-cli.
    MOCK_MODE: close_gate on the mock only, no PipeWire command.
"""

import subprocess
import time
import types

import pytest
from starlette.testclient import TestClient

from app import gain_guard, pw_helpers, venue_routes
from app.collectors.filterchain_collector import FilterChainCollector
from app.main import app
from app.ws_system import _gate_section

from .f439_fakes import GAIN_NAMES, FakeGM, FakePipeWire, closed_port, three_way_gains
from .test_speaker_routes import _patch_pw_gen, activate_dir  # noqa: F401

NAMES = sorted(three_way_gains())
N_WAY = [n for n in NAMES if n not in GAIN_NAMES]  # beyond GM's fixed 8
MUTE = "/api/v1/audio/mute"
CLOSE = "/api/v1/venue/gate/close"


@pytest.fixture()
def fake_pw(monkeypatch):
    pw = FakePipeWire()
    pw.mults = three_way_gains()
    monkeypatch.setattr(pw_helpers, "subprocess", types.SimpleNamespace(
        run=pw.run, TimeoutExpired=subprocess.TimeoutExpired,
        CompletedProcess=subprocess.CompletedProcess))
    return pw


@pytest.fixture()
def gm(monkeypatch, fake_pw):
    """Factory: a started FakeGM in the given mode, wired into venue_routes."""
    started = []

    def _start(gate="open"):
        fake = FakeGM(gate=gate, pw=fake_pw).__enter__()
        started.append(fake)
        monkeypatch.setattr(venue_routes, "MOCK_MODE", False)
        monkeypatch.setattr(venue_routes, "GM_HOST", "127.0.0.1")
        monkeypatch.setattr(venue_routes, "GM_PORT", fake.port)
        return fake

    yield _start
    for fake in started:
        fake.__exit__(None, None, None)


def _gm_down(monkeypatch):
    monkeypatch.setattr(venue_routes, "MOCK_MODE", False)
    monkeypatch.setattr(venue_routes, "GM_PORT", closed_port())


def _closed_collector():
    """FilterChainCollector with a fresh closed reading from GM."""
    fc = FilterChainCollector()
    fc._state = {"gate_open": False}
    fc._connected = True
    fc._state_time = time.monotonic()
    return fc


def _ws_gate(client):
    with client.websocket_connect("/ws/system") as ws:
        return ws.receive_json()["gate"]


def _live(mults):
    return {n: m for n, m in mults.items() if m != 0.0}


# ---------------------------------------------------------------------------
# ok path and response shape
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("route", [MUTE, CLOSE])
def test_ok_lists_every_zeroed_gain(gm, fake_pw, client, route):
    gm("open")
    resp = client.post(route)
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "gate_open": False, "zeroed": NAMES}
    assert not gain_guard.mute_unverified()


def test_every_gain_written_through_the_guard(gm, fake_pw, client):
    """Zero to every discovered name, then one read-back per name (R1 3-4)."""
    gm("open")
    client.post(MUTE)
    assert sorted(n for n, _ in fake_pw.writes) == NAMES
    assert all(float(raw) == 0.0 for _, raw in fake_pw.writes)
    enum = [c for c in fake_pw.calls if c[:2] == ["pw-cli", "enum-params"]]
    assert len(enum) == 1 + len(NAMES)  # discovery + one read_mult per name


# ---------------------------------------------------------------------------
# T3: close_gate fails, the sweep still runs
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("route", [MUTE, CLOSE])
@pytest.mark.parametrize("mode", ["unreachable", "error"])
def test_T3_close_gate_failure_still_zeroes(monkeypatch, gm, fake_pw, client,
                                            route, mode):
    if mode == "unreachable":
        _gm_down(monkeypatch)
    else:
        gm("error")
    resp = client.post(route)
    assert _live(fake_pw.mults) == {}, f"left playing: {_live(fake_pw.mults)}"
    assert resp.status_code == 502
    body = resp.json()
    assert (body["ok"], body["error"]) == (False, "close_gate_failed")
    assert body["zeroed"] == NAMES and body["channels"] == []
    assert gain_guard.mute_unverified()
    assert _gate_section(_closed_collector())["state"] == "unknown"
    assert _ws_gate(client)["state"] != "closed"
    assert client.get("/api/v1/audio/mute-status").json() == {
        "is_muted": False, "gate": "unknown"}


def test_T3_close_gate_failure_wins_over_unverified(monkeypatch, fake_pw, client):
    """Both conditions: error close_gate_failed, channels still filled (R2)."""
    _gm_down(monkeypatch)
    fake_pw.stuck = {N_WAY[0]}
    body = client.post(MUTE).json()
    assert body["error"] == "close_gate_failed"
    assert body["channels"] == [N_WAY[0]]


# ---------------------------------------------------------------------------
# T4: nothing to verify against
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("route", [MUTE, CLOSE])
@pytest.mark.parametrize("case", ["no_convolver", "no_gains"])
def test_T4_no_fallback_to_the_fixed_8(gm, fake_pw, client, route, case):
    gm("open")
    if case == "no_convolver":
        fake_pw.convolver = False
    else:
        fake_pw.mults = {}
    resp = client.post(route)
    assert resp.status_code == 502
    body = resp.json()
    assert body["error"] == "mute_unverified"
    assert (body["channels"], body["zeroed"]) == ([], [])
    assert fake_pw.writes == [], f"fallback writes: {fake_pw.writes}"
    assert gain_guard.mute_unverified()


# ---------------------------------------------------------------------------
# T5: one channel fails
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("route", [MUTE, CLOSE])
@pytest.mark.parametrize("case", ["write_fails", "read_back_nonzero"])
def test_T5_failed_channel_is_named(gm, fake_pw, client, route, case):
    gm("open")
    bad = N_WAY[0]
    if case == "write_fails":
        fake_pw.fail_writes = {bad}
    else:
        fake_pw.stuck = {bad}
    resp = client.post(route)
    assert resp.status_code == 502
    body = resp.json()
    assert body["error"] == "mute_unverified"
    assert body["channels"] == [bad]
    expected = NAMES if case == "read_back_nonzero" else [n for n in NAMES if n != bad]
    assert body["zeroed"] == expected
    assert bad in body["detail"]
    assert _live(fake_pw.mults) == {bad: 0.001}


def test_T5_activation_aborts(monkeypatch, gm, fake_pw, activate_dir):  # noqa: F811
    gm("open")
    fake_pw.stuck = {N_WAY[0]}
    monkeypatch.setenv("PI_AUDIO_MOCK", "0")
    with _patch_pw_gen("# mock PW config\n"):
        resp = TestClient(app).post("/api/v1/speakers/profiles/test-2way/activate")
    assert resp.status_code == 500
    body = resp.json()
    assert (body["activated"], body["error"]) == (False, "mute_failed")
    assert body["mute_error"] == "mute_unverified"
    assert body["channels"] == [N_WAY[0]]
    assert not any(activate_dir["pw_conf"].iterdir()), "config written"
    assert not (activate_dir["state"] / "active-profile.yml").exists()


# ---------------------------------------------------------------------------
# T6: the latch
# ---------------------------------------------------------------------------

def _fail_once(gm, fake_pw, client):
    fake = gm("open")
    fake_pw.stuck = {N_WAY[0]}
    assert client.post(MUTE).status_code == 502
    return fake


def test_T6_latch_reads_unknown_whatever_gm_says(gm, fake_pw, client):
    fake = _fail_once(gm, fake_pw, client)
    assert fake.gate == "closed"  # GM says closed, but a gain still plays
    assert client.get("/api/v1/audio/mute-status").json() == {
        "is_muted": False, "gate": "unknown"}
    assert _gate_section(_closed_collector())["state"] == "unknown"
    gate = _ws_gate(client)
    assert (gate["state"], gate["gate_open"]) == ("unknown", False)


def test_T6_ok_mute_clears_the_latch(gm, fake_pw, client):
    _fail_once(gm, fake_pw, client)
    fake_pw.stuck = set()
    assert client.post(MUTE).status_code == 200
    assert not gain_guard.mute_unverified()
    assert client.get("/api/v1/audio/mute-status").json() == {
        "is_muted": True, "gate": "closed"}
    assert _gate_section(_closed_collector())["state"] == "closed"


def test_T6_confirmed_open_gate_clears_the_latch(gm, fake_pw, client):
    fake = _fail_once(gm, fake_pw, client)
    assert client.post("/api/v1/venue/gate/open").status_code == 200
    assert fake.gate == "open"
    assert not gain_guard.mute_unverified()


def test_T6_failed_open_gate_keeps_the_latch(monkeypatch, gm, fake_pw, client):
    _fail_once(gm, fake_pw, client)
    _gm_down(monkeypatch)
    assert client.post("/api/v1/venue/gate/open").status_code == 502
    assert gain_guard.mute_unverified()


# ---------------------------------------------------------------------------
# Q1 discovery and MOCK_MODE
# ---------------------------------------------------------------------------

def test_Q1_gain_missing_from_pw_dump_is_still_zeroed(gm, fake_pw, client):
    """Discovery = pw-dump gain_* keys plus the pw-cli enum-params names."""
    gm("open")
    fake_pw.dump_omits = {N_WAY[0]}
    resp = client.post(MUTE)
    assert resp.status_code == 200
    assert N_WAY[0] in resp.json()["zeroed"]
    assert fake_pw.mults[N_WAY[0]] == 0.0


@pytest.mark.parametrize("route", [MUTE, CLOSE])
def test_mock_mode_is_close_gate_only(fake_pw, client, route):
    assert venue_routes.MOCK_MODE  # unit tests run in mock mode
    resp = client.post(route)
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "gate_open": False, "zeroed": []}
    assert fake_pw.calls == []
