"""F-641 regression guard: GM restores every DJ link after convolver recreations.

The bug (the Architect, arch-F641 r1): GM's link-proxy map kept a key after
PipeWire removed the link / port / node, and PipeWire reuses freed ids, so a
desired link on a reused port pair was skipped forever ("SKIP (already
created)"). Fixed in reconcile::prune_link_proxies (186fb28b); its Rust
id-reuse test is the deterministic proof. This test is the Architect's
plain (no xfail) loop on the local-demo stack:

    10 x [ recreate the convolver;
           set_mode standby -> await_settled;
           set_mode dj      -> await_settled on dj's epoch (taken AFTER the
                               recreation) ]
    after each cycle: every desired DJ link whose endpoints are present
    exists (missing == 0, actual == desired).

Whether a cycle actually hits a reused id depends on PipeWire's allocator,
so a pass is not proof of the mechanism; a failure is a real F-641. Each
cycle records whether a new convolver port got an old port's id (real
reuse) and how many "F-641: dropped" lines GM logged; the end prints "id
reuse seen in N of 10 cycles" (also as a warning, so a pass shows it). On a
failure the test prints GM's reply (with missing_endpoints) and pw-link -l;
the [stack] log in the job output carries GM's "F-641: dropped ... stale
link proxy" lines. The helpers are copied from worker-9's F-626 harness
(fix/F-626-nan-harness 0a472f07), not imported across branches.
"""

import json
import os
import shutil
import subprocess
import tempfile
import time
import warnings
from pathlib import Path

import pytest

from fixtures.backend import (  # noqa: F401
    BACKEND_TYPE,
    GM_PORT,
    _pw_dump,
    _rpc_call,
    virtual_stack_refusal,
)

pytestmark = [pytest.mark.service_integration, pytest.mark.destructive,
              pytest.mark.needs_pw]

CONVOLVER = "pi4audio-convolver"
CONVOLVER_OUT = "pi4audio-convolver-out"
CYCLES = 10
NODES_TIMEOUT_S = 15.0
SETTLE_TIMEOUT_MS = 15000


def _gm(cmd: str, timeout: float = 20.0, **fields) -> dict:
    return _rpc_call("127.0.0.1", GM_PORT, {"cmd": cmd, **fields}, timeout=timeout)


def _node_ids(name: str) -> list:
    return [o["id"] for o in _pw_dump()
            if o.get("type") == "PipeWire:Interface:Node"
            and ((o.get("info") or {}).get("props") or {}).get("node.name") == name]


def _port_ids(node_names) -> set:
    """Ids of every port on the nodes with these names."""
    objs = _pw_dump()
    nodes = {o["id"] for o in objs if o.get("type") == "PipeWire:Interface:Node"
             and ((o.get("info") or {}).get("props") or {}).get("node.name") in node_names}
    return {o["id"] for o in objs if o.get("type") == "PipeWire:Interface:Port"
            and ((o.get("info") or {}).get("props") or {}).get("node.id") in nodes}


def _wait(pred, timeout: float, step: float = 0.2) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(step)
    return bool(pred())


@pytest.fixture(scope="module", autouse=True)
def _virtual_stack_only():
    refusal = virtual_stack_refusal(BACKEND_TYPE, _pw_dump())
    if refusal:
        pytest.fail(f"Refusing to recreate the convolver: {refusal}", pytrace=False)


class _Chain:
    """Recreates the filter-chain as a separate client (as the F-626 tests do).
    Each recreation stops the chain process this test started before, so
    no stray client stays behind; the last one keeps running for the tests
    after this file."""

    def __init__(self):
        self.proc = None
        self.tmp = []

    def recreate(self):
        conf = Path(os.environ["PI4AUDIO_PW_CONF_DIR"]) / "30-convolver.conf"
        for name in (CONVOLVER_OUT, CONVOLVER):
            for node in _node_ids(name):
                subprocess.run(["pw-cli", "destroy", str(node)], capture_output=True, timeout=5)
        assert _wait(lambda: not _node_ids(CONVOLVER) and not _node_ids(CONVOLVER_OUT),
                     NODES_TIMEOUT_S), "the convolver nodes did not go away"
        if self.proc is not None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        tmp = Path(tempfile.mkdtemp(prefix="f641-chain-"))
        self.tmp.append(tmp)
        (tmp / "pipewire" / "filter-chain.conf.d").mkdir(parents=True)
        shutil.copy(conf, tmp / "pipewire" / "filter-chain.conf.d" / "30-convolver.conf")
        self.proc = subprocess.Popen(
            ["pipewire", "-c", "filter-chain.conf"],
            env={**os.environ, "XDG_CONFIG_HOME": str(tmp)},
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        assert _wait(lambda: len(_node_ids(CONVOLVER)) == 1 and len(_node_ids(CONVOLVER_OUT)) == 1,
                     NODES_TIMEOUT_S), "the convolver was not recreated"
        # Removing a monitored node latches the watchdog; clear it.
        if _wait(lambda: (_gm("watchdog_status").get("watchdog") or {}).get("latched"), 3.0):
            assert _gm("watchdog_unlatch").get("ok"), "watchdog_unlatch failed"


DROP_MARK = "F-641: dropped"


def _gm_log_path():
    """GM's log file (its stderr/stdout redirect), found through /proc, or
    None (no Linux /proc, or GM logs to a pipe). The local-demo stack sends
    GM's output into the runner's start log."""
    proc = Path("/proc")
    if not proc.is_dir():
        return None
    for pid in proc.iterdir():
        if not pid.name.isdigit():
            continue
        try:
            argv0 = (pid / "cmdline").read_bytes().split(b"\0")[0]
        except OSError:
            continue
        if not argv0.endswith(b"pi4audio-graph-manager"):
            continue
        for fd in ("2", "1"):
            try:
                target = os.readlink(pid / "fd" / fd)
            except OSError:
                continue
            if os.path.isfile(target):
                return target
    return None


def _drops_since(path, offset):
    """(GM's "F-641: dropped" lines after ``offset``, the new offset)."""
    if path is None:
        return 0, offset
    with open(path, "rb") as fh:
        fh.seek(offset)
        text = fh.read()
    return text.count(DROP_MARK.encode()), offset + len(text)


def _settle(mode: str) -> dict:
    epoch = _gm("set_mode", mode=mode).get("epoch", 0)
    return _gm("await_settled", since_epoch=epoch, timeout_ms=SETTLE_TIMEOUT_MS,
               timeout=SETTLE_TIMEOUT_MS / 1000 + 5)


def test_f641_every_dj_link_after_repeated_convolver_recreations(ensure_dj_mode):
    chain = _Chain()
    log_path = _gm_log_path()
    log_offset = os.path.getsize(log_path) if log_path else 0
    reuse_cycles = []
    first = _settle("dj")
    assert first.get("missing") == 0, f"DJ links incomplete before any recreation: {first}"
    desired = first.get("desired")
    assert desired, f"no desired DJ links: {first}"
    for cycle in range(1, CYCLES + 1):
        old_ports = _port_ids((CONVOLVER, CONVOLVER_OUT))
        chain.recreate()
        standby = _settle("standby")
        assert standby.get("cmd") == "await_settled", f"cycle {cycle}: standby: {standby}"
        after = _settle("dj")
        # The Arch / CM: record per cycle whether this run actually hit
        # PipeWire id REUSE (a new convolver port got an old port's id); not
        # asserted, since reuse is not guaranteed per run. GM's "F-641:
        # dropped" lines come on every cycle (each removed link drops its
        # own key), so they show the cleanup, not the reuse.
        new_ports = _port_ids((CONVOLVER, CONVOLVER_OUT))
        reused = sorted(old_ports & new_ports)
        if reused:
            reuse_cycles.append(cycle)
        drops, log_offset = _drops_since(log_path, log_offset)
        print(f"F-641 cycle {cycle}: reused port ids {reused}; {drops} stale-proxy "
              f"drop line(s); DJ links {after.get('actual')}/{after.get('desired')}")
        if after.get("missing") != 0 or after.get("actual") != after.get("desired"):
            links = subprocess.run(["pw-link", "-l"], capture_output=True, text=True,
                                   timeout=10).stdout
            print(f"F-641 cycle {cycle}: GM reply {json.dumps(after)}\n"
                  "(see the [stack] log for GM's \"F-641: dropped ... stale link proxy\" lines)\n"
                  f"pw-link -l:\n{links}")
        assert after.get("missing") == 0, (
            f"F-641 cycle {cycle}/{CYCLES}: GM left {after.get('missing')} DJ link(s) missing "
            f"after a convolver recreation (actual {after.get('actual')}/{after.get('desired')}; "
            f"missing_endpoints {after.get('missing_endpoints')})")
        assert after.get("actual") == after.get("desired") == desired, (
            f"F-641 cycle {cycle}/{CYCLES}: {after}")
    summary = (f"F-641: id reuse seen in {len(reuse_cycles)} of {CYCLES} cycles "
               f"(cycles {reuse_cycles}; GM log {'unknown' if log_path is None else log_path})")
    print(summary)
    # A passing test's prints are hidden in CI; the warnings summary is not.
    warnings.warn(UserWarning(summary))
