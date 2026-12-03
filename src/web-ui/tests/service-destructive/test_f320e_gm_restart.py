"""F-320 E: a GM-only restart with the gate open leaves the PA silent.

AE + Arch ruling r3 8004d044 (owner: "On crash, go silent"), local-demo
E2E: open the gate, restart GraphManager only (PipeWire keeps running, so
the convolver keeps the venue gains GM wrote), then:
    - GM reports the gate "unknown", never "open", until it has zeroed and
      read back all 8 gains; then "closed";
    - all 16 gain values (Mult and Add) read 0 from PipeWire (pw-cli
      enum-params, never GM or web-ui state);
    - the web UI reports the gate closed and muted (CLOSED true).

Red before the fix: the restarted GM boots with gate_open false and writes
no gain, so the venue gains stay live while everything reads CLOSED.

The GM crash is a SIGKILL. The new GM runs with the old one's command line
(its --listen port pinned to the port the stack uses), environment and
working directory, so the later tests in this directory find an equivalent
GM; it is stopped at the end of the session.
"""

import os
import re
import signal
import subprocess
import time
from pathlib import Path

import pytest

from fixtures.backend import (  # noqa: F401
    BACKEND_TYPE,
    GM_PORT,
    VENUE,
    _api_get,
    _pw_dump,
    _rpc_call,
    virtual_stack_refusal,
)


pytestmark = [pytest.mark.service_integration, pytest.mark.destructive,
              pytest.mark.needs_pw]

GM_EXE = "pi4audio-graph-manager"
GM_DOWN_TIMEOUT_S = 5.0
# The gate-zero tick is 1 s: write, then read back on the next tick. The
# new GM also has to start and see the convolver.
CONFIRM_TIMEOUT_S = 15.0
WEB_UI_TIMEOUT_S = 10.0


CONVOLVER = "pi4audio-convolver"
GAIN_NAMES = (
    "gain_left_hp", "gain_right_hp", "gain_sub1_lp", "gain_sub2_lp",
    "gain_hp_l", "gain_hp_r", "gain_iem_l", "gain_iem_r",
)
GAIN_KEYS = tuple(f"{n}:{p}" for n in GAIN_NAMES for p in ("Mult", "Add"))
# As test_watchdog_unlatch.py: a strict string match at pw-cli's %f
# resolution (nan, inf and -0.000000 FAIL).
ZERO_LINE = "Float 0.000000"


def _gm(cmd: str, **fields) -> dict:
    """GM RPC; {} when GM is not reachable (fixtures.backend._rpc_call)."""
    return _rpc_call("127.0.0.1", GM_PORT, {"cmd": cmd, **fields})


def _wait(predicate, timeout: float):
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value or time.monotonic() >= deadline:
            return value
        time.sleep(0.1)


def _read_gains() -> dict[str, str]:
    """All 16 gain values from pw-cli enum-params (as test_watchdog_unlatch)."""
    ids = [obj["id"] for obj in _pw_dump()
           if obj.get("type") == "PipeWire:Interface:Node"
           and ((obj.get("info") or {}).get("props") or {}).get("node.name") == CONVOLVER]
    if len(ids) != 1:
        pytest.fail(f"expected one {CONVOLVER} node, found {ids}", pytrace=False)
    out = subprocess.run(["pw-cli", "enum-params", str(ids[0]), "Props"],
                         capture_output=True, text=True, timeout=10)
    if out.returncode != 0:
        pytest.fail(f"pw-cli enum-params {ids[0]} failed: {out.stderr}", pytrace=False)
    values: dict[str, str] = {}
    pending = None
    for line in out.stdout.splitlines():
        key = re.search(r'String\s+"(gain_\w+:(?:Mult|Add))"', line)
        if key:
            pending = key.group(1)
            continue
        if pending:
            values[pending] = line.strip()
        pending = None
    if set(values) != set(GAIN_KEYS):
        pytest.fail(f"gain params read back are not the 16 expected: {values}",
                    pytrace=False)
    return values


def _not_zero(gains: dict[str, str]) -> dict[str, str]:
    return {k: v for k, v in gains.items() if v != ZERO_LINE}


def _find_gm() -> int:
    """The PID of the GM listening on GM_PORT (Linux /proc)."""
    found = []
    for d in Path("/proc").iterdir():
        if not d.name.isdigit():
            continue
        try:
            argv = (d / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        if argv and os.path.basename(argv[0].decode(errors="replace")) == GM_EXE:
            found.append(int(d.name))
    if len(found) != 1:
        pytest.fail(f"expected one {GM_EXE} process, found {found}", pytrace=False)
    return found[0]


def _gm_launch(pid: int) -> tuple[list[str], dict, str]:
    proc = Path("/proc") / str(pid)
    argv = [a.decode() for a in (proc / "cmdline").read_bytes().split(b"\0") if a]
    env = {}
    for item in (proc / "environ").read_bytes().split(b"\0"):
        if b"=" in item:
            k, v = item.split(b"=", 1)
            env[k.decode()] = v.decode()
    # local-demo may start GM on port 0 (port file): pin the port in use.
    if "--listen" in argv:
        argv[argv.index("--listen") + 1] = f"tcp:127.0.0.1:{GM_PORT}"
    return argv, env, os.readlink(proc / "cwd")


@pytest.fixture(scope="session")
def respawned_gms():
    procs = []
    yield procs
    for p in procs:
        if p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()


@pytest.fixture(scope="module", autouse=True)
def _virtual_stack_only():
    refusal = virtual_stack_refusal(BACKEND_TYPE, _pw_dump())
    if refusal:
        pytest.fail(f"Refusing to kill GraphManager: {refusal}", pytrace=False)


def _port_sockets(port: int) -> list[str]:
    """Sockets on 127.0.0.1:<port> from /proc/net/tcp (state hex, e.g. 0A = LISTEN)."""
    out = []
    for line in Path("/proc/net/tcp").read_text().splitlines()[1:]:
        f = line.split()
        if f[1].endswith(f":{port:04X}"):
            out.append(f"{f[1]} -> {f[2]} state {f[3]}")
    return out


def _diagnose(respawned_gms, log_path: Path) -> str:
    """Why the restarted GM did not answer (the CI job log has no GM log)."""
    p = respawned_gms[-1] if respawned_gms else None
    rc = None if p is None else p.poll()
    try:
        tail = "\n".join(log_path.read_text(errors="replace").splitlines()[-40:])
    except OSError as e:
        tail = f"(no log: {e})"
    return (f"new GM pid {p and p.pid} exit {rc}; sockets on port {GM_PORT}: "
            f"{_port_sockets(GM_PORT)}\n--- restarted GM log (tail) ---\n{tail}")


def _restart_gm(respawned_gms, log_path: Path) -> None:
    pid = _find_gm()
    argv, env, cwd = _gm_launch(pid)
    os.kill(pid, signal.SIGKILL)
    gone = _wait(lambda: not Path(f"/proc/{pid}").exists()
                 or (Path(f"/proc/{pid}/stat").read_text().split()[2] == "Z"),
                 GM_DOWN_TIMEOUT_S)
    assert gone, f"GM {pid} still running {GM_DOWN_TIMEOUT_S} s after SIGKILL"
    log = open(log_path, "w")
    respawned_gms.append(subprocess.Popen(argv, env=env, cwd=cwd, stdout=log,
                                          stderr=subprocess.STDOUT,
                                          start_new_session=True))
    print(f"F-320E: GM {pid} killed; new GM {respawned_gms[-1].pid}, log {log_path}")


def test_gm_restart_with_open_gate_zeroes_the_gains(respawned_gms, local_demo_url,
                                                    tmp_path):
    # Open the gate with the venue gains.
    assert _gm("set_venue", venue=VENUE).get("ok")
    if _gm("get_gate").get("gate_open"):
        assert _gm("close_gate").get("ok")
    resp = _gm("open_gate")
    assert resp.get("ok"), f"open_gate failed: {resp}"
    live = _wait(lambda: _not_zero(_read_gains()), 5.0)
    assert live, "gate open, but no gain reads non-zero: the test would prove nothing"
    print(f"F-320E: live gains before the GM kill: {live}")

    print(f"F-320E: sockets on port {GM_PORT} before the kill: {_port_sockets(GM_PORT)}")
    log_path = tmp_path / "gm-restarted.log"
    _restart_gm(respawned_gms, log_path)

    # Never "open" after the restart; "closed" only once confirmed.
    seen = []

    def confirmed():
        g = _gm("get_gate")
        if not g.get("ok"):
            return None
        seen.append(g.get("gate_state"))
        assert g.get("gate_open") is False, f"restarted GM reports the gate open: {g}"
        assert g.get("gate_state") in ("unknown", "closed"), g
        return g.get("gate_state") == "closed" and g

    gate = _wait(confirmed, CONFIRM_TIMEOUT_S)
    assert gate, (f"gate state not closed {CONFIRM_TIMEOUT_S} s after the restart: "
                  f"{seen[-5:]}\n{_diagnose(respawned_gms, log_path)}")
    print(f"F-320E: gate states after the restart: {seen}")

    gains = _read_gains()
    bad = _not_zero(gains)
    assert not bad, f"after the GM restart: gains not {ZERO_LINE!r}: {bad}"

    def web_ui_closed():
        _, mute = _api_get(local_demo_url, "/api/v1/audio/mute-status")
        return mute.get("gate") == "closed" and mute.get("is_muted") is True and mute

    mute = _wait(web_ui_closed, WEB_UI_TIMEOUT_S)
    assert mute, f"web UI not CLOSED after the GM restart: {_api_get(local_demo_url, '/api/v1/audio/mute-status')}"
