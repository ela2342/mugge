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
    T6  the latch: "unknown" after T5 until an ok mute; Open Gate is
        refused while it is set (Arch e0ed61b9, AE M4-ii).
    A1  discovery: pw-dump plus enum-params; either side alone is not
        enough, and a failed enum-params call is unverified.
    A2  one read-back: exactly 0.0, no tolerance; a gain_* that discovery
        missed must read 0 too; the parser (exact key, next line only).
    A4  lapsed (Arch e0ed61b9 1): Open Gate never clears the latch.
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
    M11 lapsed with A4; its test became
                                   test_M4_open_gate_refused_whatever_gm_would_reply
    M12 activation continues       test_T5_activation_aborts
    M13 gate/close skips mute_all  test_B1_close_zeroes_every_gain[CLOSE]
                                   (test_f439_b1_repro.py), and every
                                   route-parametrized test here
    M14 error precedence           test_T3_close_gate_failure_wins_over_unverified

In flight (worker-9 Q1 68396859; Arch 7baa0e59 + e0ed61b9; AE 129f8924):
    F1  MUTED during the sweep     test_F1_never_closed_while_the_sweep_runs
        (latch set only at the end; RED at 0ffa9010)
    M4i Open Gate during a sweep   test_M4_open_gate_refused_during_the_sweep
    M4ii Open Gate while latched   test_T6_open_gate_refused_while_latched
    M5  a second parallel sweep    test_M5_a_second_mute_joins_the_sweep
    F2  sweep tied to the caller   test_F2_client_abort_does_not_stop_the_sweep
    M1  latch set from the result  test_F2_cancelled_sweep_leaves_the_latch_set,
        only (not up front)        test_sweep_exception_leaves_the_latch_set
    M2  read-back not logged       test_ok_lists_every_zeroed_gain
"""

import asyncio
import subprocess
import threading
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
def test_ok_lists_every_zeroed_gain(gm, fake_pw, client, route, caplog):
    gm("open")
    caplog.set_level("INFO", logger="app.gain_guard")
    resp = client.post(route)
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "gate_open": False, "zeroed": NAMES}
    assert not gain_guard.mute_unverified()
    assert not gain_guard.mute_in_progress()
    # AE M2: the outcome is logged with every gain's read-back.
    read_back = [r.getMessage() for r in caplog.records
                 if r.getMessage().startswith("Mute read-back:")]
    assert len(read_back) == 1
    assert all(f"{n}=0.0" in read_back[0] for n in NAMES)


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


def test_T6_open_gate_refused_while_latched(gm, fake_pw, client):
    """Inverted (Arch e0ed61b9 4, AE M4-ii): Open Gate after a failed mute
    is refused before any GM call, and the latch stays set."""
    fake = _fail_once(gm, fake_pw, client)
    fake.commands.clear()
    resp = client.post("/api/v1/venue/gate/open")
    assert resp.status_code == 409
    assert resp.json()["error"] == "mute_unverified"
    assert resp.json()["ok"] is False
    assert fake.commands == []  # nothing sent to GM
    assert fake.gate == "closed"
    assert gain_guard.mute_unverified()
    assert client.get("/api/v1/audio/mute-status").json()["gate"] == "unknown"


def test_T6_open_gate_after_a_verified_mute(gm, fake_pw, client):
    """Recovery (AE 1e5ef4ea): MUTE until verified, then Open Gate works."""
    fake = _fail_once(gm, fake_pw, client)
    fake_pw.stuck = set()
    assert client.post(MUTE).status_code == 200
    assert client.post("/api/v1/venue/gate/open").status_code == 200
    assert fake.gate == "open"


@pytest.mark.parametrize("reply", ["no_key", "error"])
def test_M4_open_gate_refused_whatever_gm_would_reply(gm, fake_pw, client,
                                                      reply):
    """Was the A4 test (lapsed, Arch e0ed61b9 1): the refusal comes before
    GM, so its get_gate reply can no longer clear the latch."""
    fake = _fail_once(gm, fake_pw, client)
    fake.get_gate_after_open = reply
    assert client.post("/api/v1/venue/gate/open").status_code == 409
    assert fake.gate == "closed"
    assert "open_gate" not in fake.commands
    assert gain_guard.mute_unverified()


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


# ---------------------------------------------------------------------------
# In flight (worker-9 Q1; Arch 7baa0e59 D1-D5 + e0ed61b9; AE 129f8924 M1-M5)
# ---------------------------------------------------------------------------

# The sweep writes in sorted name order; the first name is N-way, so at
# the hold every other N-way gain is still live.
HOLD_AT = NAMES[0]
assert HOLD_AT in N_WAY


class _Hold:
    """Holds the sweep right after its first zero write lands (a worker
    thread), while the other N-way gains are still live."""

    def __init__(self, fake_pw, name):
        self.reached = threading.Event()
        self.release = threading.Event()
        self.name = name
        fake_pw.on_write = self._on_write

    def _on_write(self, name, raw):
        if name == self.name and not self.release.is_set():
            self.reached.set()
            assert self.release.wait(10), "hold never released"

    def wait(self):
        assert self.reached.wait(10), "sweep never reached the hold"


def _post_in_thread(client, route, out):
    t = threading.Thread(target=lambda: out.append(client.post(route)))
    t.start()
    return t


def test_F1_never_closed_while_the_sweep_runs(gm, fake_pw, client):
    """GM reads closed after step 1, but a gain is still live: the state is
    unknown and is_muted false until the read-back (V4, RED at 0ffa9010)."""
    fake = gm("open")
    hold = _Hold(fake_pw, HOLD_AT)
    out = []
    t = _post_in_thread(client, MUTE, out)
    try:
        hold.wait()
        assert fake.gate == "closed" and _live(fake_pw.mults)
        assert client.get("/api/v1/audio/mute-status").json() == {
            "is_muted": False, "gate": "unknown"}
        section = _gate_section(_closed_collector())
        assert (section["state"], section["mute_in_progress"]) == (
            "unknown", True)
        gate = _ws_gate(client)
        assert gate["state"] != "closed" and gate["mute_in_progress"] is True
        assert gain_guard.mute_unverified()  # pessimistic latch (M1)
    finally:
        hold.release.set()
        t.join(10)
    assert out[0].status_code == 200
    assert _live(fake_pw.mults) == {}
    assert not gain_guard.mute_in_progress()
    assert _gate_section(_closed_collector())["state"] == "closed"


def test_M4_open_gate_refused_during_the_sweep(gm, fake_pw, client):
    """Open Gate during a held sweep: 409 mute_in_progress, no GM call, and
    every gain still ends at 0 (AE M4-i, Arch D4)."""
    fake = gm("open")
    hold = _Hold(fake_pw, HOLD_AT)
    out = []
    t = _post_in_thread(client, MUTE, out)
    try:
        hold.wait()
        fake.commands.clear()
        resp = client.post("/api/v1/venue/gate/open")
        assert resp.status_code == 409
        assert resp.json() == {"ok": False, "error": "mute_in_progress",
                               "detail": "a mute is still running"}
        assert fake.commands == []
    finally:
        hold.release.set()
        t.join(10)
    assert out[0].status_code == 200
    assert fake.gate == "closed"
    assert _live(fake_pw.mults) == {}
    assert fake_pw.nonzero_writes() == []


@pytest.mark.parametrize("second", [MUTE, CLOSE])
def test_M5_a_second_mute_joins_the_sweep(gm, fake_pw, client, second):
    """Two MUTEs at once run ONE sweep, and both get its result (Arch D3)."""
    gm("open")
    hold = _Hold(fake_pw, HOLD_AT)
    out1, out2 = [], []
    t1 = _post_in_thread(client, MUTE, out1)
    try:
        hold.wait()
        t2 = _post_in_thread(client, second, out2)
        time.sleep(0.3)  # let the second request reach mute_all
        assert not out2, "the second mute returned before the sweep ended"
    finally:
        hold.release.set()
        t1.join(10)
    t2.join(10)
    assert out1[0].status_code == out2[0].status_code == 200
    assert out1[0].json()["zeroed"] == out2[0].json()["zeroed"] == NAMES
    assert sorted(n for n, _ in fake_pw.writes) == NAMES  # one zero-writer
    assert not gain_guard.mute_unverified()


def _run_held(gm, fake_pw, cancel):
    """Start mute_all in a fresh loop, hold it, cancel ``cancel`` (the
    waiting caller or the sweep task), release, and let the sweep end."""
    gm("open")
    hold = _Hold(fake_pw, HOLD_AT)

    async def scenario():
        caller = asyncio.ensure_future(gain_guard.mute_all())
        while not hold.reached.is_set():
            await asyncio.sleep(0.01)
        sweep = gain_guard._sweep_task
        (caller if cancel == "caller" else sweep).cancel()
        hold.release.set()
        with pytest.raises(asyncio.CancelledError):
            await caller
        try:
            return await sweep
        except asyncio.CancelledError:
            return None

    return asyncio.run(scenario())


def test_F2_client_abort_does_not_stop_the_sweep(gm, fake_pw):
    """The waiting handler is cancelled mid-sweep: the sweep still zeroes
    every gain and sets the latch from its own result (AE M2)."""
    result = _run_held(gm, fake_pw, "caller")
    assert result is not None and result.ok
    assert _live(fake_pw.mults) == {}
    assert not gain_guard.mute_unverified()
    assert not gain_guard.mute_in_progress()


def test_F2_cancelled_sweep_leaves_the_latch_set(gm, fake_pw, caplog):
    """The sweep task itself is cancelled: no result, the latch stays set
    and the cancel is logged (AE M1, Arch D1)."""
    result = _run_held(gm, fake_pw, "sweep")
    assert result is None
    assert gain_guard.mute_unverified()
    assert not gain_guard.mute_in_progress()
    assert "Mute sweep cancelled; latch stays set" in caplog.text


def test_sweep_exception_leaves_the_latch_set(monkeypatch, gm, fake_pw, client,
                                               caplog):
    """An exception in the sweep body: 502 mute_unverified, the latch stays
    set, and it is logged (Arch 7baa0e59 tests)."""
    gm("open")

    async def boom():
        raise RuntimeError("pw-dump exploded")

    monkeypatch.setattr(pw_helpers, "pw_dump", boom)
    resp = client.post(MUTE)
    assert resp.status_code == 502
    assert resp.json()["error"] == "mute_unverified"
    assert "RuntimeError: pw-dump exploded" in resp.json()["detail"]
    assert gain_guard.mute_unverified()
    assert "Mute sweep raised; latch stays set" in caplog.text
