"""F-348: "Activate profile" through the store; GM applies its limits at Open.

Architect brief r2 406d8e82 §6 (the local-demo E2E), add-3 054073b5:
activate a second profile whose ceilings are <= the shipped ones (here
bose-home-chn50p: mains -33.85 dBFS, subs -26.72 dBFS) -> the web UI
publishes g<N+1> with its own limiter.json/delays.json and writes NO
PipeWire config -> "restart" the filter chain (a separate
``pipewire -c filter-chain.conf`` client with the stack's own conf, and the
loaded marker = the new generation, as the unit's ExecStartPre does) ->
Open Gate -> the limiters read back the SECOND profile's th, the clamps
th + 0.5 dB (pw-cli enum-params, never GM or web-UI state). Before the
Open every limiter and clamp boots at the SHIPPED record's own per-pair
value (D-124, owner rule #99; configs/pipewire/limiter-record.json), a
silent slot's clamp at 0.

The recreated chain is left running at the end (later tests in this
directory need a convolver); it is stopped at session end.
"""

import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

from fixtures.backend import (  # noqa: F401
    BACKEND_TYPE,
    GM_PORT,
    VENUE,
    _api_get,
    _api_post,
    _pw_dump,
    _rpc_call,
    virtual_stack_refusal,
)

pytestmark = [pytest.mark.service_integration, pytest.mark.destructive,
              pytest.mark.needs_pw]

PROFILE = "bose-home-chn50p"
CONVOLVER = "pi4audio-convolver"
CONVOLVER_OUT = "pi4audio-convolver-out"
NODES_TIMEOUT_S = 10.0
OPEN_TIMEOUT_S = 10.0
TOL_DB = 0.01
# The shipped record: the conf's boot values (limiter_ceilings.py writes both).
SHIPPED_RECORD = Path(__file__).resolve().parents[4] / "configs" / "pipewire" / "limiter-record.json"


def _gm(cmd: str, **fields) -> dict:
    return _rpc_call("127.0.0.1", GM_PORT, {"cmd": cmd, **fields})


def _wait(predicate, timeout: float):
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value or time.monotonic() >= deadline:
            return value
        time.sleep(0.1)


def _node_ids(name: str) -> list[int]:
    return [o["id"] for o in _pw_dump()
            if o.get("type") == "PipeWire:Interface:Node"
            and ((o.get("info") or {}).get("props") or {}).get("node.name") == name]


def _props(keys: list[str]) -> dict[str, float]:
    """The named Float controls of the convolver, from pw-cli enum-params."""
    ids = _node_ids(CONVOLVER)
    assert len(ids) == 1, f"expected one {CONVOLVER}, found {ids}"
    out = subprocess.run(["pw-cli", "enum-params", str(ids[0]), "Props"],
                         capture_output=True, text=True, timeout=10)
    assert out.returncode == 0, out.stderr
    values, pending = {}, None
    for line in out.stdout.splitlines():
        m = re.search(r'String\s+"([^"]+)"', line)
        if m and m.group(1) in keys:
            pending = m.group(1)
            continue
        if pending:
            f = re.search(r"Float\s+(-?[0-9.]+(?:e-?\d+)?)", line)
            if f:
                values[pending] = float(f.group(1))
        pending = None
    missing = set(keys) - set(values)
    assert not missing, f"not readable from pw-cli: {sorted(missing)}"
    return values


def _db(x: float) -> float:
    return 20 * math.log10(abs(x))


@pytest.fixture(scope="session")
def filter_chain_clients():
    procs = []
    yield procs
    for p in procs:
        p.terminate()
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            p.kill()


@pytest.fixture(scope="module", autouse=True)
def _virtual_stack_only():
    refusal = virtual_stack_refusal(BACKEND_TYPE, _pw_dump())
    if refusal:
        pytest.fail(f"Refusing to replace the filter chain: {refusal}", pytrace=False)


def _restart_filter_chain(procs, store: Path, marker: Path) -> None:
    """The unit's restart: the loaded marker = current, a fresh chain."""
    conf = Path(os.environ["PI4AUDIO_PW_CONF_DIR"]) / "30-convolver.conf"
    assert conf.is_file(), f"stack convolver config missing: {conf}"
    marker.write_text(os.readlink(store / "current") + "\n")
    for name in (CONVOLVER_OUT, CONVOLVER):
        for node in _node_ids(name):
            subprocess.run(["pw-cli", "destroy", str(node)], capture_output=True, timeout=5)
    assert _wait(lambda: not _node_ids(CONVOLVER) and not _node_ids(CONVOLVER_OUT),
                 NODES_TIMEOUT_S), "old convolver nodes still in the graph"
    tmp = Path(tempfile.mkdtemp(prefix="f348-filter-chain-"))
    (tmp / "pipewire" / "filter-chain.conf.d").mkdir(parents=True)
    shutil.copy(conf, tmp / "pipewire" / "filter-chain.conf.d" / "30-convolver.conf")
    log = open(tmp / "filter-chain.log", "w")
    procs.append(subprocess.Popen(["pipewire", "-c", "filter-chain.conf"],
                                  env={**os.environ, "XDG_CONFIG_HOME": str(tmp)},
                                  stdout=log, stderr=subprocess.STDOUT))
    ok = _wait(lambda: len(_node_ids(CONVOLVER)) == 1 and len(_node_ids(CONVOLVER_OUT)) == 1,
               NODES_TIMEOUT_S)
    assert ok, f"chain not recreated: {(tmp / 'filter-chain.log').read_text()[-2000:]}"


def test_activate_second_profile_then_open_applies_its_limits(local_demo_url,
                                                             filter_chain_clients):
    store = Path(os.environ["MUGGE_COEFFS_DIR"])
    marker = Path(os.environ["MUGGE_COEFFS_LOADED"])
    conf_dir = Path(os.environ["PI4AUDIO_PW_CONF_DIR"])
    confs_before = sorted(p.name for p in conf_dir.iterdir())
    before = os.readlink(store / "current")

    # Activate: a new generation, its records, no PipeWire config.
    status, body = _api_post(local_demo_url, f"/api/v1/speakers/profiles/{PROFILE}/activate")
    assert status == 200 and body.get("activated") is True, (status, body)
    gen = body["generation"]
    assert gen != before and os.readlink(store / "current") == gen
    assert sorted(p.name for p in conf_dir.iterdir()) == confs_before, "activation wrote a conf"
    rec = json.loads((store / gen / "limiter.json").read_text())
    assert json.loads((store / gen / "meta.json").read_text())["profile"] == PROFILE
    want_th = {i: rec["instances"][i]["th"] for i in ("limiter_mains", "limiter_sub1", "limiter_sub2")}
    print(f"F-348: {PROFILE} -> {gen}: th dBFS { {k: round(_db(v), 2) for k, v in want_th.items()} }")

    # Restart the chain on the new generation; every limiter and clamp boots
    # at the shipped record's own value for its speaker + amp pair (D-124).
    _restart_filter_chain(filter_chain_clients, store, marker)
    keys = [f"{i}:th" for i in want_th] + [f"clamp_{n}:{m}" for n in
            ("left_hp", "right_hp", "sub1_lp", "sub2_lp") for m in ("Min", "Max")]
    boot = _props(keys)
    shipped = json.loads(SHIPPED_RECORD.read_text())
    for i in want_th:
        th0 = shipped["instances"][i]["th"]
        assert abs(_db(boot[f"{i}:th"]) - _db(th0)) < TOL_DB, (
            f"{i} does not boot at its shipped th {th0}: {boot}")
    for node, c0 in ((k.removeprefix("clamp_"), v) for k, v in shipped["backstop"].items()):
        if c0 == 0.0:
            assert boot[f"clamp_{node}:Max"] == 0.0 and boot[f"clamp_{node}:Min"] == 0.0, (
                f"silent clamp_{node} does not boot at 0: {boot}")
        else:
            assert abs(_db(boot[f"clamp_{node}:Max"]) - _db(c0)) < TOL_DB, (node, boot)

    # The chain removal latched the watchdog; unlatch (writes no gain), then
    # open the gate through the web UI.
    if _gm("watchdog_status").get("watchdog", {}).get("latched"):
        assert _gm("watchdog_unlatch").get("ok"), "watchdog_unlatch failed"
    assert _api_post(local_demo_url, "/api/v1/venue/select", {"venue": VENUE})[0] == 200
    status, body = _api_post(local_demo_url, "/api/v1/venue/gate/open")
    try:
        assert status == 200 and body.get("ok") is True, f"Open Gate failed: {status} {body}"
        got = _props(keys)
        for i, th in want_th.items():
            assert abs(_db(got[f"{i}:th"]) - _db(th)) < TOL_DB, (i, got[f"{i}:th"], th)
        inst_of = {"left_hp": "limiter_mains", "right_hp": "limiter_mains",
                   "sub1_lp": "limiter_sub1", "sub2_lp": "limiter_sub2"}
        for node, inst in inst_of.items():
            clamp = rec["backstop"][f"clamp_{node}"]
            if clamp == 0.0:
                # D-124: a slot without its own speaker + amp data stays silent.
                assert got[f"clamp_{node}:Max"] == 0.0 and got[f"clamp_{node}:Min"] == 0.0, (node, got)
                continue
            assert abs(_db(got[f"clamp_{node}:Max"]) - _db(clamp)) < TOL_DB, (node, got)
            assert got[f"clamp_{node}:Min"] < 0 and abs(_db(got[f"clamp_{node}:Min"]) - _db(clamp)) < TOL_DB
            assert abs(_db(clamp) - _db(want_th[inst]) - 0.5) < TOL_DB
    finally:
        _api_post(local_demo_url, "/api/v1/venue/gate/close")
