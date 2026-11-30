"""F-626 (AE (b)): a NaN sample reaches the output as 0, never full scale.

PipeWire 1.6.2 converted a NaN f32 sample to S32_MIN (negative full scale)
in its f32 -> s32 conversion (audioconvert fmt-ops.h FTOI: fmaxf(NaN, min)
= min). Our patch (nix/patches/pipewire-ftoi-nan.patch) maps NaN to 0.

The test, on the local-demo stack (a new destructive file, outside F-614):
1. an 8-channel S32 test sink is linked to the convolver's 8 outputs; the
   capture asks for s32, so every sample goes through the patched f32 ->
   s32 conversion;
2. positive control: with the gate open and the stack's tone playing, the
   speaker channels carry a non-zero signal (the path is live);
3. NaN is injected into all 8 convolver inputs (an f32 stream of NaN);
   the convolver, gain and clamp pass it on as NaN; the sink must read
   EXACTLY 0 on ALL 8 channels (unpatched: -2147483648).
The NaN leaves the convolver's filter state poisoned, so the chain is
recreated afterwards (a separate filter-chain client, as the other tests in
this directory do) and the watchdog latch that causes is cleared.
"""

import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

from fixtures.backend import (  # noqa: F401
    BACKEND_TYPE,
    GM_PORT,
    VENUE,
    _api_post,
    _pw_dump,
    _rpc_call,
    virtual_stack_refusal,
)

pytestmark = [pytest.mark.service_integration, pytest.mark.destructive,
              pytest.mark.needs_pw]

CONVOLVER = "pi4audio-convolver"
CONVOLVER_OUT = "pi4audio-convolver-out"
SINK = "f626-s32-sink"
CH = 8
RATE = 48000
NODES_TIMEOUT_S = 10.0
S32_MIN = -2147483648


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


def _run(*args, timeout=10):
    out = subprocess.run(list(args), capture_output=True, text=True, timeout=timeout)
    assert out.returncode == 0, f"{args}: {out.stderr}"
    return out.stdout


@pytest.fixture(scope="module", autouse=True)
def _virtual_stack_only():
    refusal = virtual_stack_refusal(BACKEND_TYPE, _pw_dump())
    if refusal:
        pytest.fail(f"Refusing to inject NaN: {refusal}", pytrace=False)


@pytest.fixture()
def s32_sink():
    """An 8-channel S32 null sink fed by the convolver's 8 outputs."""
    positions = ",".join(f"AUX{i}" for i in range(CH))
    _run("pw-cli", "create-node", "adapter",
         "{ factory.name = support.null-audio-sink node.name = " + SINK
         + " media.class = Audio/Sink audio.format = S32LE audio.rate = 48000"
         + f" audio.channels = {CH} audio.position = [ {positions} ] object.linger = true"
         + " monitor.passthrough = true }")
    assert _wait(lambda: _node_ids(SINK), NODES_TIMEOUT_S), "test sink not created"
    for i in range(CH):
        _run("pw-link", f"{CONVOLVER_OUT}:output_AUX{i}", f"{SINK}:playback_AUX{i}")
    yield
    for node in _node_ids(SINK):
        subprocess.run(["pw-cli", "destroy", str(node)], capture_output=True, timeout=5)


def _capture(seconds: float, during=None) -> np.ndarray:
    """Record the sink as s32 (the patched f32 -> s32 conversion)."""
    out = Path(tempfile.mkdtemp(prefix="f626-")) / "cap.wav"
    rec = subprocess.Popen(["pw-record", "--target", SINK, "-P", "{ stream.capture.sink = true }",
                            "--format", "s32", "--rate", str(RATE), "--channels", str(CH), str(out)],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    time.sleep(0.5)
    if during:
        during()
    time.sleep(seconds)
    rec.terminate()
    _, err = rec.communicate(timeout=5)
    diag = (f"pw-record rc={rec.returncode}, stderr: "
            f"{err.decode(errors='replace')[-1500:]!r}; "
            f"file {out.stat().st_size if out.exists() else 'missing'} bytes")
    assert out.exists(), f"no capture file: {diag}"
    data, sr = sf.read(str(out), dtype="int32", always_2d=True)
    assert sr == RATE and data.shape[1] == CH, (sr, data.shape, diag)
    assert len(data) > RATE // 4, f"capture too short: {len(data)} frames; {diag}"
    return data


def _play_nan(seconds: float) -> subprocess.Popen:
    src = Path(tempfile.mkdtemp(prefix="f626-nan-")) / "nan.wav"
    sf.write(str(src), np.full((int(RATE * seconds), CH), np.nan, dtype=np.float32),
             RATE, subtype="FLOAT")
    return subprocess.Popen(["pw-play", "--target", CONVOLVER, str(src)],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)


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


def test_nan_reaches_the_sink_as_exactly_zero(s32_sink, local_demo_url):
    try:
        # Positive control: the gate open, the stack's tone -> non-zero.
        assert _api_post(local_demo_url, "/api/v1/venue/select", {"venue": VENUE})[0] == 200
        status, body = _api_post(local_demo_url, "/api/v1/venue/gate/open")
        assert status == 200 and body.get("ok") is True, f"Open Gate failed: {status} {body}"
        live = _capture(1.0)
        peak = np.abs(live.astype(np.int64)).max(axis=0)
        print(f"F-626 control peaks per channel: {peak.tolist()}")
        assert peak[:2].max() > 0, f"no signal on the mains with the gate open: {peak}"

        # NaN into all 8 inputs: exactly 0 on all 8 outputs.
        player = []
        data = _capture(1.5, during=lambda: (player.append(_play_nan(3.0)), time.sleep(0.5)))
        tail = data[len(data) // 2:]            # while the NaN plays
        bad = {ch: int(np.count_nonzero(tail[:, ch])) for ch in range(CH)}
        mins = {ch: int(tail[:, ch].min()) for ch in range(CH)}
        print(f"F-626 non-zero samples per channel during NaN: {bad}, minimum {mins}")
        assert all(n == 0 for n in bad.values()), (
            f"NaN did not reach the sink as 0 (unpatched it is {S32_MIN}): "
            f"non-zero {bad}, minimum {mins}")
        for p in player:
            p.terminate()
    finally:
        _api_post(local_demo_url, "/api/v1/venue/gate/close")
        _recreate_chain()
