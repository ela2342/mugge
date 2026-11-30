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


# ---------------------------------------------------------------------------
# AE (1)-(3) + Arch: the conditions on fix A
# ---------------------------------------------------------------------------

def test_AE1_close_gate_failure_never_refreshes(gm, fake_pw, monkeypatch):  # noqa: F811
    """AE (1): only a FULLY verified mute (close_gate ok + every gain_* read
    back at 0) triggers the refresh; a close_gate failure never does (the
    read-back failure case: test_R1_no_hook_after_a_failed_mute)."""
    gm("error")
    calls = []

    async def hook():
        calls.append(1)

    monkeypatch.setattr(gain_guard, "_verified_mute_hooks", [hook])
    result = asyncio.run(gain_guard.mute_all())
    assert not result.ok and result.error == gain_guard.CLOSE_GATE_FAILED
    assert calls == []
    assert gain_guard.mute_unverified()


def test_AE2_level_raise_marks_every_older_reading_stale():
    """AE (2): a level-raising action ends a "closed" at once: the gate reads
    unknown until a reading REQUESTED after the action arrives."""
    fc = _stale_open_collector()
    fc._state = {"ok": True, "gate_open": False}   # a fresh "closed" reading
    fc._state_sent = fc._state_time - 1.0          # requested 1 s ago
    assert fc.gate_state() == "closed"
    fc.mark_stale()
    assert fc.gate_state() == "unknown"
    # An answer to a request sent after that reading but before the action
    # is stored (newer than the stored one), yet the gate stays unknown.
    late = fc._stale_before - 0.001
    assert fc._state_sent < late
    assert fc._store_state(late, {"ok": True, "gate_open": False}) is True
    assert fc.gate_state() == "unknown"
    # A reading requested after it: the normal rule again.
    assert fc._store_state(time.monotonic(), {"ok": True, "gate_open": True})
    assert fc.gate_state() == "open"


def test_AE2_open_gate_route_notes_the_raise_before_gm(gm, fake_pw, client, monkeypatch):  # noqa: F811
    fake = gm("open")
    assert client.post("/api/v1/audio/mute").status_code == 200
    order = []
    monkeypatch.setattr(gain_guard, "_level_raise_hooks",
                        [lambda: order.append(("raise", list(fake.commands)))])
    fake.commands.clear()
    assert client.post("/api/v1/venue/gate/open").status_code == 200
    assert order == [("raise", [])]              # before any GM command
    assert "open_gate" in fake.commands


def test_AE2_nonzero_gain_write_notes_the_raise(gm, fake_pw, monkeypatch):  # noqa: F811
    gm("open")
    raises, writes = [], []
    monkeypatch.setattr(gain_guard, "_level_raise_hooks", [lambda: raises.append(1)])

    async def write(node_id, name, mult):
        writes.append((name, mult, len(raises)))
        return True

    async def scenario():
        await gain_guard.guarded_set_mult(1, "gain_left_hp", 0.0, write=write)
        await gain_guard.guarded_set_mult(1, "gain_left_hp", 0.1, write=write)

    asyncio.run(scenario())
    # The zero write raises nothing; the non-zero one is noted before it runs.
    assert writes == [("gain_left_hp", 0.0, 0), ("gain_left_hp", 0.1, 1)]


def test_AE3_refreshed_closed_expires_into_unknown():
    """AE (3) + Arch: the "closed" after a mute is a real reading and ages
    like any other: no reading within GATE_STATE_MAX_AGE_S -> "unknown",
    never a lasting "closed" (a dead or stalled GM)."""
    from app.collectors import filterchain_collector as fcm
    fc = _stale_open_collector()
    now = time.monotonic()
    assert fc._store_state(now, {"ok": True, "gate_open": False})
    assert fc.gate_state() == "closed"
    fc._state_time = now - fcm.GATE_STATE_MAX_AGE_S - 0.01
    assert fc.gate_state() == "unknown"
    assert fcm.GATE_STATE_MAX_AGE_S == 2.0      # the Arch's constant


def test_AE3_failed_refresh_leaves_the_normal_rule(gm, fake_pw, monkeypatch):  # noqa: F811
    """A refresh that fails stores nothing: the frame follows the normal
    rule on the older reading, which then expires; no "closed" is made up."""
    gm("open")
    fc = _stale_open_collector()

    async def failing_refresh():
        return False

    monkeypatch.setattr(gain_guard, "_verified_mute_hooks", [failing_refresh])
    assert asyncio.run(gain_guard.mute_all()).ok
    assert fc._state["gate_open"] is True     # nothing invented
    fc._state_time = time.monotonic() - 2.01
    assert _gate_section(fc)["state"] == "unknown"


# ---------------------------------------------------------------------------
# AE lock ruling: MUTE never waits on the poll; the stream stays in step
# ---------------------------------------------------------------------------

def test_AE_lock_close_gate_within_100ms_while_the_poll_is_stalled(gm, fake_pw, monkeypatch):  # noqa: F811
    """AE: with a poll stalled at its timeout (the collector's RPC lock held),
    a MUTE's close_gate is sent within 100 ms of the press. close_gate and
    the zero writes use their own GM connection / pw-cli, never the lock."""
    fake = gm("open")
    fc = FilterChainCollector(host="127.0.0.1", port=fake.port)
    monkeypatch.setattr(gain_guard, "_verified_mute_hooks", [fc.refresh_state])
    sent_at = {}
    real_reply = fake._reply

    def reply(cmd):
        if cmd == "close_gate" and "close_gate" not in sent_at:
            sent_at["close_gate"] = time.monotonic()
        return real_reply(cmd)

    monkeypatch.setattr(fake, "_reply", reply)

    async def scenario():
        await fc._ensure_connected()
        lock = fc._lock()
        await lock.acquire()          # a poll RPC stalled at its 2-s timeout
        release = asyncio.get_running_loop().call_later(2.0, lock.release)
        pressed = time.monotonic()
        result = await gain_guard.mute_all()
        release.cancel()
        if lock.locked():
            lock.release()
        fc._disconnect()
        return pressed, result

    pressed, result = asyncio.run(scenario())
    assert "close_gate" in sent_at
    assert sent_at["close_gate"] - pressed < 0.100
    assert result.ok                  # the refresh gave up at its cap; the mute stands


def test_cancelled_rpc_drops_the_stream(monkeypatch):
    """A refresh cancelled mid-RPC (its 2-s cap) must not leave its answer on
    the stream for the next command: the stream is dropped."""
    fc = FilterChainCollector()
    fc._connected = True

    class Writer:
        def write(self, data):
            pass

        async def drain(self):
            pass

        def close(self):
            pass

    class Reader:
        async def readline(self):
            await asyncio.sleep(10)

    fc._writer, fc._reader = Writer(), Reader()

    async def scenario():
        task = asyncio.ensure_future(fc.refresh_state())
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert fc._connected is False and fc._writer is None and fc._reader is None
