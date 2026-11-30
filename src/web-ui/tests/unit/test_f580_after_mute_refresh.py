"""F-580: no pre-close GM reading in /ws/system after a verified mute.

The flake test_mute_click_closes_gate: after a verified mute the next
/ws/system frame took its gate state from FilterChainCollector's cached GM
reading, which could be one requested BEFORE the mute's close_gate ("open"),
so the status bar showed MUTE again and the next press muted again instead
of acting on MUTED (worker-6 diagnosis F580-diagnosis-r1 d214606a).

The fix (CM / team-lead: "the server refreshes GM state on a verified
mute"):
    R1  a sweep that ends ok awaits the verified-mute hooks BEFORE it ends,
        so the sweep still counts as in progress (frames: unknown/MUTING)
        until a fresh reading is stored;
    R2  the collector's refresh_state reads GM now (a real get_state);
    R3  an answer to an OLDER get_state never replaces a newer reading
        (the collector keeps the send time);
    R4  one RPC at a time on the collector's shared stream;
    R5  a failed or slow refresh never fails the mute (the result stands).
"""

import asyncio
import time

import pytest

from app import gain_guard
from app.collectors.filterchain_collector import FilterChainCollector
from app.ws_system import _gate_section

from .test_f439_mute_all import fake_pw, gm  # noqa: F401  (fixtures)


def _stale_open_collector():
    """A connected collector whose last reading was taken before the close."""
    fc = FilterChainCollector()
    fc._state = {"ok": True, "gate_open": True}
    fc._connected = True
    fc._state_time = time.monotonic()
    fc._state_sent = fc._state_time
    return fc


# -- R1 / R5: the hook inside the sweep ----------------------------------------

def test_R1_hook_runs_while_the_sweep_is_in_progress(gm, fake_pw, monkeypatch):  # noqa: F811
    gm("open")
    seen = []

    async def hook():
        seen.append((gain_guard.mute_in_progress(), gain_guard.mute_unverified()))

    monkeypatch.setattr(gain_guard, "_verified_mute_hooks", [hook])
    result = asyncio.run(gain_guard.mute_all())
    assert result.ok
    assert seen == [(True, True)]   # still MUTING, the latch not yet cleared
    assert not gain_guard.mute_unverified()


def test_R1_stale_open_reading_is_replaced_before_the_mute_ends(gm, fake_pw, monkeypatch):  # noqa: F811
    """The race itself: without the refresh the first frame after the mute
    reads "open"; with it, "closed"."""
    fake = gm("open")
    fc = FilterChainCollector(host="127.0.0.1", port=fake.port)
    fc._state = {"ok": True, "gate_open": True}

    async def scenario(hooks):
        await fc._ensure_connected()
        fc._state, fc._state_time = {"ok": True, "gate_open": True}, time.monotonic()
        fc._state_sent = time.monotonic()
        monkeypatch.setattr(gain_guard, "_verified_mute_hooks", hooks)
        assert (await gain_guard.mute_all()).ok
        state = _gate_section(fc)["state"]
        fc._disconnect()
        return state

    assert asyncio.run(scenario([])) == "open"          # the F-580 race
    gain_guard._reset_for_tests()
    fake.gate = "open"
    assert asyncio.run(scenario([fc.refresh_state])) == "closed"


def test_R5_failed_refresh_keeps_the_mute_ok(gm, fake_pw, monkeypatch, caplog):  # noqa: F811
    gm("open")

    async def boom():
        raise ConnectionError("GM went away")

    monkeypatch.setattr(gain_guard, "_verified_mute_hooks", [boom])
    assert asyncio.run(gain_guard.mute_all()).ok
    assert not gain_guard.mute_unverified()
    assert "After-mute state refresh failed (ConnectionError: GM went away)" in caplog.text


def test_R5_slow_refresh_is_cut_at_the_timeout(gm, fake_pw, monkeypatch):  # noqa: F811
    gm("open")
    monkeypatch.setattr(gain_guard, "VERIFIED_MUTE_HOOK_TIMEOUT_S", 0.05)

    async def slow():
        await asyncio.sleep(5)

    monkeypatch.setattr(gain_guard, "_verified_mute_hooks", [slow])
    t0 = time.monotonic()
    assert asyncio.run(gain_guard.mute_all()).ok
    assert time.monotonic() - t0 < 2.0


def test_R1_no_hook_after_a_failed_mute(gm, fake_pw, monkeypatch):  # noqa: F811
    gm("open")
    fake_pw.stuck = {sorted(fake_pw.mults)[0]}
    calls = []

    async def hook():
        calls.append(1)

    monkeypatch.setattr(gain_guard, "_verified_mute_hooks", [hook])
    assert not asyncio.run(gain_guard.mute_all()).ok
    assert calls == []
    assert gain_guard.mute_unverified()


def test_register_is_idempotent(monkeypatch):
    monkeypatch.setattr(gain_guard, "_verified_mute_hooks", [])

    async def hook():
        return None

    gain_guard.register_verified_mute_hook(hook)
    gain_guard.register_verified_mute_hook(hook)
    assert gain_guard._verified_mute_hooks == [hook]


# -- R2: refresh_state reads GM now ---------------------------------------------

def test_R2_refresh_state_reads_gm(gm, fake_pw):  # noqa: F811
    fake = gm("closed")
    fc = FilterChainCollector(host="127.0.0.1", port=fake.port)

    async def scenario():
        await fc._ensure_connected()
        ok = await fc.refresh_state()
        fc._disconnect()
        return ok

    assert asyncio.run(scenario()) is True
    assert fake.commands[-1] == "get_state"
    assert fc.gate_state() == "unknown"     # disconnected now: never "closed"
    assert fc._state["gate_open"] is False


def test_R2_refresh_when_disconnected_does_nothing():
    fc = FilterChainCollector()
    assert asyncio.run(fc.refresh_state()) is False
    assert fc._state is None


# -- R3: an older answer never replaces a newer reading ---------------------------

def test_R3_older_request_does_not_replace_a_newer_reading():
    fc = _stale_open_collector()
    newer = fc._state_sent
    assert fc._store_state(newer + 1.0, {"ok": True, "gate_open": False})
    assert fc._state["gate_open"] is False
    # An answer to a get_state sent before that one arrives late: ignored.
    assert not fc._store_state(newer + 0.5, {"ok": True, "gate_open": True})
    assert fc._state["gate_open"] is False
    assert fc.gate_state() == "closed"


def test_R3_failed_answer_is_not_stored():
    fc = _stale_open_collector()
    assert not fc._store_state(fc._state_sent + 1.0, {"ok": False})
    assert not fc._store_state(fc._state_sent + 1.0, None)
    assert fc._state["gate_open"] is True


# -- R4: one RPC at a time ------------------------------------------------------------

def test_R4_rpcs_do_not_interleave(monkeypatch):
    fc = FilterChainCollector()
    active, overlaps = [0], []

    async def fake_unlocked(cmd):
        active[0] += 1
        overlaps.append(active[0])
        await asyncio.sleep(0.01)
        active[0] -= 1
        return {"ok": True, "cmd": cmd["cmd"]}

    monkeypatch.setattr(fc, "_send_command_unlocked", fake_unlocked)

    async def scenario():
        await asyncio.gather(fc._send_command({"cmd": "get_links"}),
                             fc._get_state_stamped(),
                             fc._send_command({"cmd": "watchdog_status"}))

    asyncio.run(scenario())
    assert max(overlaps) == 1
