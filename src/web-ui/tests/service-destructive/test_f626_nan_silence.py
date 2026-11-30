"""F-626 (AE (b)): a NaN sample reaches the output as 0, never full scale.

PipeWire 1.6.2 converted a NaN f32 sample to S32_MIN (negative full scale)
in its f32 -> s32 conversion (audioconvert fmt-ops.h FTOI: fmaxf(NaN, min)
= min). Our patch (nix/patches/pipewire-ftoi-nan.patch) maps NaN to 0.

The test, on the local-demo stack (a new destructive file, outside F-614):
1. a pw-record stream is linked to the convolver's 8 outputs and asks for
   s32, so every sample goes through the patched f32 -> s32 conversion
   (libpipewire's audioconvert). Both ends are hand-linked streams
   (fixtures/chain_io.py): WirePlumber links no playback stream (F-318) and
   GM keeps only stream links on its nodes (F-164); the earlier null-sink
   capture got 0 frames (CI 46376312734);
2. positive control: with the gate open and the stack's tone playing, the
   speaker channels carry a non-zero signal (the path is live);
3. NaN is injected into all 8 convolver inputs (an f32 stream of NaN);
   the convolver, gain and clamp pass it on as NaN; the sink must read
   EXACTLY 0 on ALL 8 channels (unpatched: -2147483648).
The NaN leaves the convolver's filter state poisoned, so the chain is
recreated afterwards (a separate filter-chain client, as the other tests in
this directory do) and the watchdog latch that causes is cleared.
"""

import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import numpy as np
import pytest

from fixtures.backend import (  # noqa: F401
    BACKEND_TYPE,
    GM_PORT,
    VENUE,
    _api_post,
    _pw_dump,
    _rpc_call,
    virtual_stack_refusal,
)
from fixtures.chain_io import (
    CH, CONVOLVER, CONVOLVER_OUT, RATE, TIMEOUT_S, Capture, Source, node_ids, wait,
)

pytestmark = [pytest.mark.service_integration, pytest.mark.destructive,
              pytest.mark.needs_pw]

NODES_TIMEOUT_S = TIMEOUT_S
S32_MIN = -2147483648
_node_ids, _wait = node_ids, wait


def _gm(cmd: str, **fields) -> dict:
    return _rpc_call("127.0.0.1", GM_PORT, {"cmd": cmd, **fields})


@pytest.fixture(scope="module", autouse=True)
def _virtual_stack_only():
    refusal = virtual_stack_refusal(BACKEND_TYPE, _pw_dump())
    if refusal:
        pytest.fail(f"Refusing to inject NaN: {refusal}", pytrace=False)


def _recreate_chain():
    """The NaN poisons the convolver state: a fresh chain (separate client)."""
    conf = Path(os.environ["PI4AUDIO_PW_CONF_DIR"]) / "30-convolver.conf"
    for name in (CONVOLVER_OUT, CONVOLVER):
        for node in _node_ids(name):
            subprocess.run(["pw-cli", "destroy", str(node)], capture_output=True, timeout=5)
    _wait(lambda: not _node_ids(CONVOLVER) and not _node_ids(CONVOLVER_OUT), NODES_TIMEOUT_S)
    tmp = Path(tempfile.mkdtemp(prefix="f626-chain-"))
    (tmp / "pipewire" / "filter-chain.conf.d").mkdir(parents=True)
    shutil.copy(conf, tmp / "pipewire" / "filter-chain.conf.d" / "30-convolver.conf")
    subprocess.Popen(["pipewire", "-c", "filter-chain.conf"],
                     env={**os.environ, "XDG_CONFIG_HOME": str(tmp)},
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    assert _wait(lambda: len(_node_ids(CONVOLVER)) == 1 and len(_node_ids(CONVOLVER_OUT)) == 1,
                 NODES_TIMEOUT_S), "chain not recreated after the NaN test"
    if _wait(lambda: (_gm("watchdog_status").get("watchdog") or {}).get("latched"), 3.0):
        assert _gm("watchdog_unlatch").get("ok"), "watchdog_unlatch failed"


def _dbfs(v: int) -> str:
    return "0" if v == 0 else f"{20 * np.log10(abs(v) / 2**31):.1f} dBFS"


@pytest.mark.parametrize("gate", ["open", "closed"])
def test_nan_reaches_the_sink_as_exactly_zero(local_demo_url, gate):
    """H1 (AD; Arch 2d6cbf4f, AE): NaN into all 8 inputs -> exactly 0 on all 8
    outputs. Gate OPEN: the builtin clamp turned a NaN into its lower limit
    (sustained DC at -(th + 0.5 dB)) before the clamp fix, so this case is
    the negative control on an unpatched build. Gate CLOSED: linear Mult 0
    clears the buffer."""
    try:
        # Positive control: the gate open, the stack's tone -> non-zero.
        assert _api_post(local_demo_url, "/api/v1/venue/select", {"venue": VENUE})[0] == 200
        status, body = _api_post(local_demo_url, "/api/v1/venue/gate/open")
        assert status == 200 and body.get("ok") is True, f"Open Gate failed: {status} {body}"
        with Capture("f626-cap-live", fmt="s32") as cap:
            time.sleep(1.0)
            live = cap.read(min_frames=RATE // 4)
        peak = np.abs(live.astype(np.int64)).max(axis=0)
        print(f"F-626 control peaks per channel: {peak.tolist()}")
        assert peak[:2].max() > 0, f"no signal on the mains with the gate open: {peak}"
        if gate == "closed":
            _api_post(local_demo_url, "/api/v1/venue/gate/close")
            time.sleep(0.5)

        # NaN into all 8 inputs: exactly 0 on all 8 outputs.
        with Capture("f626-cap-nan", fmt="s32") as cap:
            time.sleep(0.5)
            with Source("f626-nan", np.nan, 3.0):
                time.sleep(1.5)
            data = cap.read(min_frames=RATE)
        tail = data[-RATE // 2:]                # while the NaN plays
        bad = {ch: int(np.count_nonzero(tail[:, ch])) for ch in range(CH)}
        lo = {ch: _dbfs(int(tail[:, ch].min())) for ch in range(CH)}
        hi = {ch: _dbfs(int(tail[:, ch].max())) for ch in range(CH)}
        print(f"F-626 gate {gate}: non-zero samples per channel during NaN: {bad}, "
              f"min {lo}, max {hi}")
        assert all(n == 0 for n in bad.values()), (
            f"gate {gate}: NaN did not reach the outputs as exactly 0: non-zero {bad}, "
            f"min {lo}, max {hi} (a negative DC on the speakers = the clamp's lower "
            f"limit; {S32_MIN} = the unpatched f32 -> s32 conversion)")
    finally:
        _api_post(local_demo_url, "/api/v1/venue/gate/close")
        _recreate_chain()
