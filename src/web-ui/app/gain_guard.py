"""The one web UI Mult writer, guarded by the D-063 gate (F-320 F, F-439).

Every gain write in ``src/web-ui/app`` goes through ``guarded_set_mult``
(PO r3 §3; a unit test fails on any other ``set_mult`` call):

    - The value must pass G3 (``pw_helpers.validate_mult``): finite,
      0 <= Mult <= 1.0, no subnormal.  Invalid values are refused, never
      clamped (F-352).
    - Zero is always allowed.
    - A non-zero write needs a FRESH ``get_gate`` from GraphManager reading
      open.  A closed gate refuses (``gate_closed``); an RPC error or
      timeout refuses too (``gate_unknown``, fail closed).
    - After every non-zero write the gate is read again.  If it is no longer
      open, or the read fails, the Mult is written back to 0 and a WARNING
      is logged (AE 00e6f49a B).

A gate close between the read and the write is still possible (TOCTOU);
the re-read narrows it and the close zeroes the gains.  US-159 D1
(GM as the sole writer) replaces this module.

MUTE (``mute_all``, F-439 B1, Arch 2aee0f77 + AE e5933338): GM's close
zeroes only its fixed 8 names, so after the close every ``gain_*`` on
the convolver (pw-dump plus pw-cli enum-params, addendum e5d95d8b A1) is
zeroed here and read back with one enum-params call (A2).  Only an
all-zero read-back with a closed gate is a mute; anything else leaves the
``mute_unverified`` latch set, and the status bar shows the gate as
unknown, never MUTED.

In flight (worker-9 Q1, Arch 7baa0e59 + addendum e0ed61b9, AE 129f8924
M1-M5): the sweep is ONE module-held task.  Its first step sets the latch
and its last step sets it from the result, so a sweep that raises or is
cancelled leaves it set.  Callers await it through ``asyncio.shield``: a
client that gives up never stops the sweep halfway.  A MUTE during a
sweep joins it (one zero-writer at a time).  While it runs the gate reads
unknown, and Open Gate is refused (venue_routes, 409).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Awaitable, Callable, Optional

from . import pw_helpers

log = logging.getLogger(__name__)

# Upper bound for one get_gate round trip (the client's socket timeout is 2 s).
GATE_READ_TIMEOUT_S = 3.0

GATE_CLOSED = "gate_closed"
GATE_UNKNOWN = "gate_unknown"
INVALID_VALUE = "invalid_value"
WRITE_FAILED = "write_failed"

CLOSE_GATE_FAILED = "close_gate_failed"
MUTE_UNVERIFIED = "mute_unverified"

Writer = Callable[[int, str, float], Awaitable[bool]]


@dataclass(frozen=True)
class GuardResult:
    """Outcome of one guarded write.  ``reason`` is None when ``ok``."""
    ok: bool
    reason: Optional[str] = None
    detail: str = ""


def _read_gate_open_sync() -> bool:
    """One get_gate RPC on a fresh connection; True only for gate_open true."""
    # Same client factory as the venue/gate routes (real or MOCK_MODE mock).
    from .venue_routes import _gm_client

    gm = _gm_client()
    try:
        return gm.get_gate().get("gate_open") is True
    finally:
        gm.close()


async def read_gate_open() -> bool:
    """Fresh gate read.  Raises on any RPC error or timeout."""
    return await asyncio.wait_for(
        asyncio.to_thread(_read_gate_open_sync), GATE_READ_TIMEOUT_S)


def _close_gate_sync() -> None:
    """One close_gate RPC on a fresh connection.  Raises on any failure."""
    from .venue_routes import _gm_client

    gm = _gm_client()
    try:
        gm.close_gate()
    finally:
        gm.close()


async def close_gate() -> None:
    """Close the D-063 gate (MUTE, F-439).  Raises on any RPC error/timeout."""
    await asyncio.wait_for(
        asyncio.to_thread(_close_gate_sync), GATE_READ_TIMEOUT_S)


@dataclass(frozen=True)
class MuteResult:
    """Outcome of ``mute_all``.  ``channels``: gains not confirmed at 0."""
    ok: bool
    error: Optional[str] = None
    channels: tuple[str, ...] = ()
    zeroed: tuple[str, ...] = ()
    detail: str = ""

    def fields(self) -> dict:
        return {"channels": list(self.channels), "zeroed": list(self.zeroed)}


# Set at the start of every sweep; cleared ONLY by a sweep that ends ok
# (Arch 2aee0f77 R3 as amended by e0ed61b9; AE 129f8924 M1).
_mute_unverified = False

# The one running sweep.  A strong reference: asyncio keeps only weak ones,
# and a task awaited only through shield() could be collected (Arch D2).
_sweep_task: Optional[asyncio.Task] = None


# F-580: called (awaited) at the end of a sweep that ended ok, while the
# sweep still counts as in progress: the collector re-reads GM's state, so
# the first frame after the mute carries a reading taken after the close.
_verified_mute_hooks: list[Callable[[], Awaitable[object]]] = []
VERIFIED_MUTE_HOOK_TIMEOUT_S = 2.0


# F-580 (AE 2): called (sync) right BEFORE any level-raising action through
# the server (Open Gate / Apply venue levels, a non-zero gain write), so no
# reading taken before it can keep showing the gate closed.
_level_raise_hooks: list[Callable[[], object]] = []


def register_level_raise_hook(fn: Callable[[], object]) -> None:
    if fn not in _level_raise_hooks:
        _level_raise_hooks.append(fn)


def note_level_raise() -> None:
    for fn in list(_level_raise_hooks):
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            log.warning("Level-raise hook failed (%s: %s)", type(exc).__name__, exc)


def register_verified_mute_hook(fn: Callable[[], Awaitable[object]]) -> None:
    if fn not in _verified_mute_hooks:
        _verified_mute_hooks.append(fn)


async def _run_verified_mute_hooks() -> None:
    for fn in list(_verified_mute_hooks):
        try:
            await asyncio.wait_for(fn(), VERIFIED_MUTE_HOOK_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 — the mute result stands
            log.warning("After-mute state refresh failed (%s: %s)",
                        type(exc).__name__, exc)


def mute_unverified() -> bool:
    return _mute_unverified


def mute_in_progress() -> bool:
    return _sweep_task is not None and not _sweep_task.done()


def _reset_for_tests() -> None:
    """Test isolation only; never called from a route (Arch e0ed61b9 1)."""
    global _mute_unverified, _sweep_task
    _mute_unverified = False
    _sweep_task = None


async def _discover_gains() -> tuple[Optional[int], list[str], str]:
    """Convolver id and every gain_* name, from pw-dump and pw-cli (A1).

    N = the pw-dump names plus the ``enum-params`` names.  No fallback to
    a fixed list.  ``problem`` is set (the mute is unverified) if pw-dump
    fails, there is no convolver, ``enum-params`` fails, or N is empty.
    """
    pw_data = await pw_helpers.pw_dump()
    if pw_data is None:
        return None, [], "pw-dump failed"
    node_id, params = pw_helpers.find_convolver_node(pw_data)
    if node_id is None:
        return None, [], "convolver not found"
    from_dump = {n for n in params if n.startswith("gain_")}
    from_enum = await pw_helpers.read_gain_mults(node_id)
    problem = ""
    if from_enum is None:
        problem = "pw-cli enum-params failed at discovery"
        from_enum = {}
    else:
        for name in sorted(from_dump - from_enum.keys()):
            log.warning("Mute: %s is in pw-dump but not in enum-params", name)
        for name in sorted(from_enum.keys() - from_dump):
            log.warning("Mute: %s is in enum-params but not in pw-dump", name)
    names = sorted(from_dump | from_enum.keys())
    if not names and not problem:
        problem = "no gain_* params on the convolver"
    return node_id, names, problem


def _verify(names: list[str],
            mults: Optional[dict[str, Optional[float]]]) -> dict[str, str]:
    """Read-back check (A2): channel -> why it is not confirmed at 0.

    Every name in ``names`` must read exactly 0.0, and any other gain_*
    in the read-back must read 0.0 too.
    """
    if mults is None:
        return {name: "read-back failed" for name in names}
    bad = {}
    for name in sorted(set(names) | mults.keys()):
        if name not in mults:
            bad[name] = "missing"
        elif mults[name] is None:
            bad[name] = "unparsable"
        elif mults[name] != 0.0:
            bad[name] = f"reads {mults[name]!r}"
    return bad


async def _mute_all() -> MuteResult:
    close_error = ""
    try:
        await close_gate()
    except Exception as exc:  # noqa: BLE001 — still zero (AE a4)
        close_error = f"close_gate: {type(exc).__name__}: {exc}"
        log.error("Mute: %s; zeroing anyway", close_error)

    node_id, names, problem = await _discover_gains()
    bad: dict[str, str] = {}
    if node_id is not None:
        for name in names:
            if not (await guarded_set_mult(node_id, name, 0.0)).ok:
                log.error("Mute: writing %s = 0 failed", name)
        read_back = await pw_helpers.read_gain_mults(node_id)
        log.info("Mute read-back: %s", "failed" if read_back is None else
                 ", ".join(f"{n}={v!r}" for n, v in sorted(read_back.items())))
        bad = _verify(names, read_back)
    zeroed = tuple(n for n in names if n not in bad)
    if bad:
        bad_text = "not confirmed at 0: " + ", ".join(
            f"{n} ({why})" for n, why in bad.items())
        problem = "; ".join(p for p in (problem, bad_text) if p)

    error = (CLOSE_GATE_FAILED if close_error else
             MUTE_UNVERIFIED if problem else None)
    if error is None:
        return MuteResult(True, zeroed=zeroed)
    return MuteResult(False, error, tuple(bad), zeroed,
                      "; ".join(d for d in (close_error, problem) if d))


async def _sweep() -> MuteResult:
    """The sweep task body.  The latch is set first and set from the result
    last (Arch D1); an exception or a cancel leaves it set (AE M1)."""
    global _mute_unverified
    _mute_unverified = True
    try:
        result = await _mute_all()
    except Exception as exc:  # noqa: BLE001 — not verified: latch stays set
        log.exception("Mute sweep raised; latch stays set")
        return MuteResult(False, MUTE_UNVERIFIED,
                          detail=f"sweep: {type(exc).__name__}: {exc}")
    if result.ok:
        await _run_verified_mute_hooks()
    _mute_unverified = not result.ok
    if result.ok:
        log.info("Muted: gate closed, %d gains at 0", len(result.zeroed))
    else:
        log.error("Mute not verified (%s): %s", result.error, result.detail)
    return result


def _sweep_done(task: asyncio.Task) -> None:
    if task.cancelled():
        log.error("Mute sweep cancelled; latch stays set")
    elif task.exception() is not None:
        log.error("Mute sweep failed: %r; latch stays set", task.exception())


async def mute_all() -> MuteResult:
    """MUTE: close the gate, zero every gain_* and read them all back.

    Every step runs even if an earlier one failed.  The result is ok only
    if the gate closed and the read-back shows every gain_* at exactly 0.
    ``zeroed`` lists the gains confirmed at 0, ``channels`` the others.
    A call during a running sweep joins it; the sweep runs to the end even
    if the caller is cancelled (Arch D2/D3).

    MOCK_MODE (A5): the mock GM has no PipeWire, so only the gate is
    closed and the latch is left alone.
    """
    global _sweep_task
    from .venue_routes import MOCK_MODE

    if MOCK_MODE:
        try:
            await close_gate()
        except Exception as exc:  # noqa: BLE001
            return MuteResult(False, CLOSE_GATE_FAILED,
                              detail=f"close_gate: {type(exc).__name__}: {exc}")
        return MuteResult(True)

    if mute_in_progress():
        log.info("Mute: a sweep is running; joining it")
    else:
        _sweep_task = asyncio.get_running_loop().create_task(_sweep())
        _sweep_task.add_done_callback(_sweep_done)
    return await asyncio.shield(_sweep_task)


async def read_gate_state() -> str:
    """Fresh gate reading: ``open``, ``closed`` or ``unknown`` (RPC failed)."""
    try:
        return "open" if await read_gate_open() else "closed"
    except Exception as exc:  # noqa: BLE001 — unknown, never "open"
        log.warning("Gate read failed (%s: %s)", type(exc).__name__, exc)
        return "unknown"


async def _gate_refusal() -> Optional[str]:
    """None if the gate reads open now, else the refusal reason."""
    try:
        is_open = await read_gate_open()
    except Exception as exc:  # noqa: BLE001 — every failure fails closed
        log.warning("Gate read failed (%s: %s): refusing gain write",
                    type(exc).__name__, exc)
        return GATE_UNKNOWN
    return None if is_open else GATE_CLOSED


async def guarded_set_mult(node_id: int, node_name: str, mult,
                           *, write: Optional[Writer] = None) -> GuardResult:
    """Write ``<node_name>:Mult`` only if G3 and the gate rule allow it.

    ``write`` replaces the pw-cli writer (MOCK_MODE gain store); the gate
    rule is the same either way.
    """
    if write is None:
        write = pw_helpers.set_mult
    try:
        mult = pw_helpers.validate_mult(mult)
    except ValueError as exc:
        return GuardResult(False, INVALID_VALUE, str(exc))

    if mult == 0.0:
        if await write(node_id, node_name, 0.0):
            return GuardResult(True)
        return GuardResult(False, WRITE_FAILED, f"write failed for '{node_name}'")

    reason = await _gate_refusal()
    if reason is not None:
        return GuardResult(False, reason, f"gate not open: {reason}")

    note_level_raise()   # F-580 (AE 2)
    if not await write(node_id, node_name, mult):
        return GuardResult(False, WRITE_FAILED, f"write failed for '{node_name}'")

    # AE B: the gate may have closed while we wrote.
    reason = await _gate_refusal()
    if reason is None:
        return GuardResult(True)
    log.warning("Gate not open after writing %s Mult=%s (%s): writing 0",
                node_name, pw_helpers.format_mult(mult), reason)
    if not await write(node_id, node_name, 0.0):
        log.error("Could not write %s back to 0 after the gate closed",
                  node_name)
    return GuardResult(False, reason, f"gate not open after write: {reason}")
