"""gain_guard.mute_all failure paths and the mute_unverified latch (F-439 B1).

Arch 2aee0f77 R1-R4, AE e5933338 G1, addendum e5d95d8b A1-A5 (AE
c9fce2ee); the closers T1/T2/T7 are in test_f439_b1_repro.py.  The same
3-way fake (``f439_fakes``) throughout, every gain at a distinct non-zero
Mult (QE 86666782 C2).

    T3  GM unreachable or erroring: every gain still zeroed, 502
        close_gate_failed, and the status bar does not read closed.
    T4  no convolver, or no gain_* on it: 502 mute_unverified, and no
        write to GM's fixed 8 (no fallback).
    T5  a write fails or a read-back stays non-zero: 502 naming that
        channel; activation gives mute_failed and writes no config.
    T6  the latch: "unknown" after T5 until an ok mute or a confirmed
        Open Gate.
    A1  discovery: pw-dump plus enum-params; either side alone is not
        enough, and a failed enum-params call is unverified.
    A2  one read-back: exactly 0.0, no tolerance; a gain_* that discovery
        missed must read 0 too; the parser (exact key, next line only).
    A4  the latch clears only on a literal gate_open true.
    A5  MOCK_MODE: close_gate on the mock only, no PipeWire command, and
        the latch is left alone.

QE 86666782 C1, mutant -> killing test(s):
    M1  fallback to the 8          test_T4_no_fallback_to_the_fixed_8
    M2  return after close fails   test_T3_close_gate_failure_still_zeroes
    M3  tolerance in the verify    test_A2_no_tolerance (0.000001)
    M4  verify removed             test_A2_read_back_nonzero (0.5)
    M5  pw-dump names only         test_A1_enum_only_gain_is_zeroed
    M6  enum-params names only     test_A1_dump_only_gain_is_written
    M7  discovery enum ignored     test_A1_enum_failure_at_discovery
    M8  verify only N              test_A2_new_gain_at_read_back
    M9  parser prefix match        test_parse_* (test_f439_parser.py)
    M10 latch not set              test_T6_latch_reads_unknown_whatever_gm_says
    M11 latch on the .get default  test_A4_open_gate_without_a_literal_true
    M12 activation continues       test_T5_activation_aborts
    M13 gate/close skips mute_all  test_B1_close_zeroes_every_gain[CLOSE]
                                   (test_f439_b1_repro.py), and every
                                   route-parametrized test here
    M14 error precedence           test_T3_close_gate_failure_wins_over_unverified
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

START = three_way_gains()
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
    """Zero to every discovered name, then ONE enum-params read-back (A2)."""
    gm("open")
    client.post(MUTE)
    assert sorted(n for n, _ in fake_pw.writes) == NAMES
    assert all(float(raw) == 0.0 for _, raw in fake_pw.writes)
    enum = [c for c in fake_pw.calls if c[:2] == ["pw-cli", "enum-params"]]
    assert len(enum) == 2  # discovery + one read-back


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
    assert body["zeroed"] == [n for n in NAMES if n != bad]  # confirmed at 0
    assert bad in body["detail"]
    assert _live(fake_pw.mults) == {bad: START[bad]}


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
    assert gate["mute_unverified"] is True  # banner: MUTE FAILED (W2)
    assert _gate_section(_closed_collector())["mute_unverified"] is True


def test_T6_ok_mute_clears_the_latch(gm, fake_pw, client):
    _fail_once(gm, fake_pw, client)
    fake_pw.stuck = set()
    assert client.post(MUTE).status_code == 200
    assert not gain_guard.mute_unverified()
    assert client.get("/api/v1/audio/mute-status").json() == {
        "is_muted": True, "gate": "closed"}
    assert _gate_section(_closed_collector())["state"] == "closed"
    assert _gate_section(_closed_collector())["mute_unverified"] is False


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


@pytest.mark.parametrize("reply", ["no_key", "error"])
def test_A4_open_gate_without_a_literal_true(gm, fake_pw, client, reply):
    """get_gate after open_gate lacks gate_open, or fails: the latch stays."""
    fake = _fail_once(gm, fake_pw, client)
    fake.get_gate_after_open = reply
    client.post("/api/v1/venue/gate/open")
    assert fake.gate == "open"
    assert gain_guard.mute_unverified()
    assert client.get("/api/v1/audio/mute-status").json()["gate"] == "unknown"


# ---------------------------------------------------------------------------
# A1 discovery
# ---------------------------------------------------------------------------

def test_A1_enum_only_gain_is_zeroed(gm, fake_pw, client):
    """A gain that pw-dump leaves out is found via enum-params (Q1, M5)."""
    gm("open")
    fake_pw.dump_omits = {N_WAY[0]}
    resp = client.post(MUTE)
    assert resp.status_code == 200
    assert N_WAY[0] in resp.json()["zeroed"]
    assert fake_pw.mults[N_WAY[0]] == 0.0


def test_A1_dump_only_gain_is_written(gm, fake_pw, client):
    """A pw-dump-only gain is zeroed, but the read-back lacks it (M6)."""
    gm("open")
    only = N_WAY[0]
    fake_pw.enum_omits = {only}
    resp = client.post(MUTE)
    assert (only, "0") in fake_pw.writes
    assert fake_pw.mults[only] == 0.0
    assert resp.status_code == 502
    body = resp.json()
    assert (body["error"], body["channels"]) == ("mute_unverified", [only])
    assert f"{only} (missing)" in body["detail"]


@pytest.mark.parametrize("route", [MUTE, CLOSE])
def test_A1_enum_failure_at_discovery(gm, fake_pw, client, route):
    """enum-params fails at discovery: unverified, even if all read 0 (M7)."""
    gm("open")
    fake_pw.enum_fail = {0}
    resp = client.post(route)
    assert resp.status_code == 502
    body = resp.json()
    assert body["error"] == "mute_unverified"
    assert "enum-params failed at discovery" in body["detail"]
    assert _live(fake_pw.mults) == {}  # the pw-dump names were still zeroed
    assert gain_guard.mute_unverified()


# ---------------------------------------------------------------------------
# A2 read-back
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("route", [MUTE, CLOSE])
@pytest.mark.parametrize("raw,why", [
    ("0.000001", "reads 1e-06"),      # M3: no tolerance
    ("0.500000", "reads 0.5"),        # M4: the read-back is checked
    ("nan", "unparsable"),
    ("inf", "unparsable"),
])
def test_A2_read_back_not_exactly_zero(gm, fake_pw, client, route, raw, why):
    gm("open")
    bad = N_WAY[1]
    fake_pw.enum_raw = {bad: raw}
    resp = client.post(route)
    assert resp.status_code == 502
    body = resp.json()
    assert (body["error"], body["channels"]) == ("mute_unverified", [bad])
    assert bad not in body["zeroed"]
    assert f"{bad} ({why})" in body["detail"]
    assert gain_guard.mute_unverified()


def test_A2_no_tolerance(gm, fake_pw, client):
    """M3 by name: 0.000001 is not 0."""
    gm("open")
    fake_pw.enum_raw = {N_WAY[0]: "0.000001"}
    assert client.post(MUTE).json()["channels"] == [N_WAY[0]]


def test_A2_read_back_nonzero(gm, fake_pw, client):
    """M4 by name: 0.5 at read-back fails the mute."""
    gm("open")
    fake_pw.enum_raw = {N_WAY[0]: "0.500000"}
    assert client.post(MUTE).status_code == 502


def _appears_at_read_back(fake_pw, name, mult):
    def appear(call):
        if call == 1:
            fake_pw.mults[name] = mult
    fake_pw.on_enum = appear


def test_A2_new_gain_at_read_back(gm, fake_pw, client):
    """A non-zero gain_* that discovery did not see is listed (M8)."""
    gm("open")
    _appears_at_read_back(fake_pw, "gain_late_x", 0.002)
    resp = client.post(MUTE)
    assert resp.status_code == 502
    body = resp.json()
    assert (body["error"], body["channels"]) == ("mute_unverified", ["gain_late_x"])
    assert body["zeroed"] == NAMES
    assert all(n != "gain_late_x" for n, _ in fake_pw.writes)


def test_A2_new_gain_at_zero_is_fine(gm, fake_pw, client):
    gm("open")
    _appears_at_read_back(fake_pw, "gain_late_x", 0.0)
    assert client.post(MUTE).status_code == 200


def test_A2_read_back_call_fails(gm, fake_pw, client):
    gm("open")
    fake_pw.enum_fail = {1}
    resp = client.post(MUTE)
    assert resp.status_code == 502
    body = resp.json()
    assert (body["channels"], body["zeroed"]) == (NAMES, [])
    assert "read-back failed" in body["detail"]


# ---------------------------------------------------------------------------
# A5 MOCK_MODE
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("route", [MUTE, CLOSE])
@pytest.mark.parametrize("latched", [False, True])
def test_mock_mode_is_close_gate_only(fake_pw, client, route, latched):
    assert venue_routes.MOCK_MODE  # unit tests run in mock mode
    gain_guard._mute_unverified = latched
    resp = client.post(route)
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "gate_open": False, "zeroed": []}
    assert fake_pw.calls == []
    assert gain_guard.mute_unverified() is latched  # A5: latch untouched
