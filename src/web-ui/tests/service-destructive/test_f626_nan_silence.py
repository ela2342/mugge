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

import json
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
    CH, CONVOLVER, CONVOLVER_OUT, RATE, TIMEOUT_S, Capture, Source, clamp_max, node_ids, wait,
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


def _recreate_chain(resettle: bool = True):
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
    if resettle:
        _resettle_dj()


def _resettle_dj(tries: int = 3) -> None:
    """GM re-links a recreated chain only partly within one await (CI
    47070719724 49/51, 47076545532 48/51). Re-issue set_mode dj and wait
    from ITS epoch, up to `tries` x 15 s; if GM still does not converge,
    print the full pw-link -l, so the missing links can be named."""
    last = None
    for i in range(tries):
        if i % 2 == 1:   # every other try goes through standby, a full re-link
            _gm("set_mode", mode="standby")
            time.sleep(0.5)
        epoch = _gm("set_mode", mode="dj").get("epoch", 0)
        last = _gm("await_settled", since_epoch=epoch, timeout_ms=15000)
        if last.get("ok"):
            return
    links = subprocess.run(["pw-link", "-l"], capture_output=True, text=True, timeout=10).stdout
    print(f"F-626 GM did not converge after a chain recreation: {last}\npw-link -l:\n{links}")


def _restore_chain(local_demo_url) -> None:
    """After a NaN/Inf case: recreate the chain only if it did not recover.
    Recovery (gate open, DJ tone): the mains read non-zero and not S32_MIN
    in a fresh 1 s capture. Recreation is what GM re-links only partly, so
    the cases avoid it when they can; the fact is printed for the AE."""
    recovered = False
    try:
        _clear_watchdog()
        _api_post(local_demo_url, "/api/v1/venue/select", {"venue": VENUE})
        status, body = _api_post(local_demo_url, "/api/v1/venue/gate/open")
        if status == 200 and body.get("ok") is True:
            time.sleep(0.5)
            live = [ch for ch, m in clamp_max().items() if m > 0]
            # A two-tone on the speaker inputs (AE r2: the check includes the
            # subs; the DJ tone is ~-136 dBFS on them).
            with Capture("f626-cap-recover", fmt="s32") as cap:
                with Source("f626-recover", 0.0, 0.0, data=_two_tone_with_hit(None, 2.0)):
                    time.sleep(1.8)
                d = cap.read(min_frames=RATE // 2)
            tail = d[-RATE // 2:]
            per = {ch: (int(tail[:, ch].min()), int(tail[:, ch].max())) for ch in live}
            recovered = all(np.any(tail[:, ch]) and not np.all(tail[:, ch] == S32_MIN) for ch in live)
            print(f"F-626 after the case: chain recovered without recreation: {recovered} "
                  f"(speakers with a live clamp {live}: min/max {per})")
        else:
            print(f"F-626 after the case: Open Gate refused ({status} {body}); recreating")
    except Exception as exc:     # the recovery check must not mask the case's verdict
        print(f"F-626 after the case: recovery check failed ({exc!r}); recreating")
    finally:
        _api_post(local_demo_url, "/api/v1/venue/gate/close")
    if not recovered:
        _recreate_chain()


def _clear_watchdog():
    """A latch left by an earlier case (or test) refuses Open Gate (400)."""
    if (_gm("watchdog_status").get("watchdog") or {}).get("latched"):
        assert _gm("watchdog_unlatch").get("ok"), "watchdog_unlatch failed"


# The capture records from its links on: ~0.3 s (Capture.__enter__) + 1.0 s
# of the tone with the gate open before anything changes. This window of it
# is the same-capture positive control (QE 5a385b5b (1)).
HEAD = slice(RATE // 4, RATE)


def _dbfs(v: int) -> str:
    return "0" if v == 0 else f"{20 * np.log10(abs(v) / 2**31):.1f} dBFS"


@pytest.mark.parametrize("gate", ["open", "closed"])
def test_nan_reaches_the_sink_as_exactly_zero(local_demo_url, ensure_dj_mode, gate):
    """DJ mode (ensure_dj_mode): only then is the stack's tone (the fake
    Mixxx) linked into the convolver; after test_f320e's GM restart GM is in
    standby, and every capture read 0 (CI 46420366823, control peaks all 0).

    H1 (AD; Arch 2d6cbf4f, AE): NaN into all 8 inputs -> exactly 0 on all 8
    outputs. Gate OPEN: the builtin clamp turned a NaN into its lower limit
    (sustained DC at -(th + 0.5 dB)) before the clamp fix, so this case is
    the negative control on an unpatched build. Gate CLOSED: linear Mult 0
    clears the buffer."""
    try:
        # Positive control: the gate open, the stack's tone -> non-zero.
        _clear_watchdog()
        assert _api_post(local_demo_url, "/api/v1/venue/select", {"venue": VENUE})[0] == 200
        status, body = _api_post(local_demo_url, "/api/v1/venue/gate/open")
        assert status == 200 and body.get("ok") is True, f"Open Gate failed: {status} {body}"
        with Capture("f626-cap-live", fmt="s32") as cap:
            time.sleep(1.0)
            live = cap.read(min_frames=RATE // 4)
        peak = np.abs(live.astype(np.int64)).max(axis=0)
        print(f"F-626 control peaks per channel: {peak.tolist()}")
        assert peak[:2].max() > 0, f"no signal on the mains with the gate open: {peak}"

        # ONE capture (QE 5a385b5b (1)): first the tone with the gate open on
        # this very recorder, so a dead or empty capture cannot pass; then
        # (closed case) the gate closes; then NaN into all 8 inputs.
        with Capture("f626-cap-nan", fmt="s32") as cap:
            time.sleep(1.0)
            if gate == "closed":
                _api_post(local_demo_url, "/api/v1/venue/gate/close")
                time.sleep(0.5)
            # A second, F32 capture of the same ports (diagnostic, not
            # asserted): what the chain itself outputs, before any int
            # conversion (NaN shows as NaN).
            with Capture("f626-cap-nan-f32", fmt="f32") as raw:
                with Source("f626-nan", np.nan, 3.0):
                    time.sleep(1.5)
                rawdata = raw.read(min_frames=RATE // 2)
            data = cap.read(min_frames=RATE)
        rt = rawdata[-RATE // 2:]
        raw_stats = {
            ch: {"nan": int(np.isnan(rt[:, ch]).sum()), "inf": int(np.isinf(rt[:, ch]).sum()),
                 "finite_nonzero": int(np.count_nonzero(np.isfinite(rt[:, ch]) & (rt[:, ch] != 0)))}
            for ch in range(CH)}
        print(f"F-626 gate {gate}: F32 chain output during NaN per channel: {raw_stats}")
        # F-632 (AE 6cebac8e): with a backstop clamp last on all 8 channels,
        # the chain output itself is exactly 0.0 in F32 (any consumer), not
        # only after the f32 -> s32 conversion.
        if gate == "open":
            # INTERIM (AE, F-642, until the NaN-behaves-like-zero comparison
            # lands): with the input scrubs the DJ tone summed with the NaN at
            # the input port is zeroed with it, and the convolver tail of the
            # tone before the NaN remains, so "exactly 0" does not apply.
            # Asserted: no NaN/Inf in the F32 output on any channel; below.
            raw_bad = {ch: v for ch, v in raw_stats.items() if v["nan"] or v["inf"]}
        else:
            raw_bad = {ch: v for ch, v in raw_stats.items() if v["nan"] or v["inf"] or v["finite_nonzero"]}
        assert not raw_bad, f"gate {gate}: the F32 chain output during NaN: {raw_bad}"
        head = data[HEAD]
        head_peak = np.abs(head.astype(np.int64)).max(axis=0)
        print(f"F-626 gate {gate}: same-capture tone peaks before the NaN: {head_peak.tolist()}")
        assert head_peak[:2].max() > 0, (
            f"the NaN capture shows no tone on the mains before the NaN: {head_peak} "
            f"(a dead capture would read 0 and pass)")
        tail = data[-RATE // 2:]                # while the NaN plays
        bad = {ch: int(np.count_nonzero(tail[:, ch])) for ch in range(CH)}
        lo = {ch: f"{int(tail[:, ch].min())} ({_dbfs(int(tail[:, ch].min()))})" for ch in range(CH)}
        hi = {ch: f"{int(tail[:, ch].max())} ({_dbfs(int(tail[:, ch].max()))})" for ch in range(CH)}
        print(f"F-626 gate {gate}: non-zero samples per channel during NaN: {bad}, "
              f"min {lo}, max {hi}")
        if gate == "open":
            # INTERIM (AE, F-642): every speaker sample within +-its live clamp,
            # HP/IEM exactly 0.
            limit = clamp_max()
            over = {ch: int(np.abs(tail[:, ch].astype(np.int64)).max())
                    for ch in range(4) if np.abs(tail[:, ch].astype(np.float64)).max() / FS > limit[ch] + 1e-6}
            ears = {ch: bad[ch] for ch in range(4, CH) if bad[ch]}
            assert not over and not ears, (
                f"gate open (INTERIM criterion): speakers beyond +-clamp {over} (clamp {limit}); "
                f"HP/IEM non-zero {ears}")
            return
        assert all(n == 0 for n in bad.values()), (
            f"gate {gate}: NaN did not reach the outputs as exactly 0: non-zero {bad}, "
            f"min {lo}, max {hi} (a negative DC on the speakers = the clamp's lower "
            f"limit; {S32_MIN} = the unpatched f32 -> s32 conversion)")
    finally:
        _api_post(local_demo_url, "/api/v1/venue/gate/close")
        _restore_chain(local_demo_url)


FS = 2.0 ** 31
RECOVER_S = 0.1          # AE: back to normal within 100 ms after the Inf stops


@pytest.mark.parametrize("gate", ["open", "closed"])
@pytest.mark.parametrize("sign", [1, -1], ids=["+inf", "-inf"])
def test_inf_reaches_the_outputs_as_exactly_zero(local_demo_url, ensure_dj_mode, gate, sign):
    """AE r2 (cdbe66bb) (d), superseding the Inf acceptance of 38655680:
    +-Inf into all 8 inputs -> EXACTLY 0 on ALL 8 outputs in s32 while it
    plays, gate open and closed (the clamp and FTOI fixes map every
    non-finite value to 0). Recorded, not asserted: the clamp limits and,
    after the Inf stops, whether the tone comes back or the chain stays
    silent."""
    try:
        _clear_watchdog()
        assert _api_post(local_demo_url, "/api/v1/venue/select", {"venue": VENUE})[0] == 200
        status, body = _api_post(local_demo_url, "/api/v1/venue/gate/open")
        assert status == 200 and body.get("ok") is True, f"Open Gate failed: {status} {body}"
        time.sleep(0.5)
        limit = clamp_max()
        with Capture("f626-cap-inf", fmt="s32") as cap:
            time.sleep(1.0)
            if gate == "closed":
                _api_post(local_demo_url, "/api/v1/venue/gate/close")
                time.sleep(0.5)
            # A parallel F32 capture (AE INTERIM: no NaN/Inf in the F32 output).
            with Capture("f626-cap-inf-f32", fmt="f32") as rawcap:
                with Source("f626-inf", sign * np.inf, 2.0):
                    time.sleep(1.0)
                rawinf = rawcap.read(min_frames=RATE // 2)
            stop_t = time.monotonic()
            time.sleep(1.0)
            end_t = time.monotonic()
            data = cap.read(min_frames=2 * RATE)
        head = data[HEAD]
        assert np.abs(head.astype(np.int64)).max(axis=0)[:2].max() > 0, (
            "the Inf capture shows no tone on the mains before the Inf (dead capture)")
        x = data.astype(np.float64) / FS
        # The capture ends ~1 s after the Inf stopped (the stop is right after end_t).
        tail_from = len(x) - int((end_t - stop_t) * RATE)
        during = x[max(0, tail_from - RATE // 2):tail_from]
        after = x[tail_from + int(RECOVER_S * RATE):]
        pre = x[HEAD]                           # the tone before the Inf
        rec = {}
        for ch in range(CH):
            rms_pre = float(np.sqrt(np.mean(pre[:, ch] ** 2)))
            rms_after = float(np.sqrt(np.mean(after[:, ch] ** 2)))
            if not np.any(after[:, ch]):
                state = "exactly 0 (chain poisoned, silent)"
            elif rms_pre > 0 and abs(20 * np.log10(max(rms_after, 1e-30) / rms_pre)) <= 1.0:
                state = "tone again (RMS within 1 dB)"
            else:
                state = "other"
            rec[ch] = {"during_peak": float(np.abs(during[:, ch]).max()),
                       "after_peak": float(np.abs(after[:, ch]).max()),
                       "after_dc": float(after[:, ch].mean()),
                       "rms_pre": rms_pre, "rms_after": rms_after,
                       "after_state": state}      # AE: recorded, not asserted
        print(f"F-626 Inf sign={sign} gate={gate} clamp={limit} per channel: {rec}")
        raw_during = data[max(0, tail_from - RATE // 2):tail_from]
        bad = {ch: {"nonzero": int(np.count_nonzero(raw_during[:, ch])),
                    "min": int(raw_during[:, ch].min()), "max": int(raw_during[:, ch].max())}
               for ch in range(CH) if np.any(raw_during[:, ch])}
        nonfinite = {ch: int((~np.isfinite(rawinf[:, ch])).sum()) for ch in range(CH)
                     if (~np.isfinite(rawinf[:, ch])).any()}
        if gate == "open":
            # INTERIM (AE, F-642, until the NaN-behaves-like-zero comparison
            # lands): every speaker sample within +-its live clamp, HP/IEM
            # exactly 0, and no NaN/Inf in the F32 output on any channel.
            over = {ch: v for ch, v in bad.items() if ch < 4 and max(abs(v["min"]), abs(v["max"])) / FS > limit[ch] + 1e-6}
            ears = {ch: v for ch, v in bad.items() if ch >= 4}
            assert not over and not ears and not nonfinite, (
                f"{'+' if sign > 0 else '-'}Inf, gate open (INTERIM criterion): speakers beyond "
                f"+-clamp {over} (clamp {limit}); HP/IEM non-zero {ears}; F32 NaN/Inf {nonfinite}")
            return
        assert not bad and not nonfinite, (
            f"{'+' if sign > 0 else '-'}Inf, gate {gate}: not exactly 0 on all 8 outputs while "
            f"the Inf plays (s32, signed raw): {bad}; F32 NaN/Inf {nonfinite}")
    finally:
        _api_post(local_demo_url, "/api/v1/venue/gate/close")
        _restore_chain(local_demo_url)


def _envelope_db(x: np.ndarray, win: int = RATE // 10, hop: int = RATE // 100) -> np.ndarray:
    """RMS level (dBFS) of x in `win`-sample windows every `hop` samples."""
    n = max(0, (len(x) - win) // hop + 1)
    out = np.empty(n)
    for i in range(n):
        seg = x[i * hop:i * hop + win]
        out[i] = 20 * np.log10(max(float(np.sqrt(np.mean(seg ** 2))), 1e-12))
    return out


# F-642 D3 dump (AE, via CM): what writes the subs to 0, GM / the web UI
# or audio state? Taken before the hit, right after it, at +1 s and +5 s.
_STACK_KEYS = ("watchdog", "F-320", "gain_integrity", "gate", "Gate", "gain", "Mute", "mute",
               "limiter", "drift", "clamp", "zero", "close")


def _convolver_props() -> dict:
    out = {}
    for o in _pw_dump():
        info = o.get("info") or {}
        if (info.get("props") or {}).get("node.name") != CONVOLVER:
            continue
        for p in (info.get("params") or {}).get("Props", []):
            params = (p.get("params") or []) if isinstance(p, dict) else []
            for i in range(0, len(params) - 1, 2):
                k = params[i]
                if isinstance(k, str) and (k.startswith(("gain_", "clamp_", "scrub")) or ":th" in k):
                    out[k] = params[i + 1]
    return out


def _node_states() -> dict:
    return {((o.get("info") or {}).get("props") or {}).get("node.name"): (o.get("info") or {}).get("state")
            for o in _pw_dump() if o.get("type") == "PipeWire:Interface:Node"
            and ((o.get("info") or {}).get("props") or {}).get("node.name") in (CONVOLVER, CONVOLVER_OUT)}


def _pw_top_err() -> list:
    try:
        out = subprocess.run(["pw-top", "-b", "-n", "1"], capture_output=True, text=True, timeout=5).stdout
    except Exception as exc:  # noqa: BLE001
        return [f"pw-top failed: {exc!r}"]
    return [l for l in out.splitlines() if "convolver" in l or l.lstrip().startswith("S ")][-6:]


def _gm_state() -> dict:
    st = _gm("get_state")
    lim = st.get("limiter") or {}
    return {"gate_open": st.get("gate_open"), "gate_state": st.get("gate_state"),
            "close_reason": st.get("close_reason"), "mode": st.get("mode"),
            "limiter": {k: lim.get(k) for k in ("ok", "record", "error") if k in lim},
            "watchdog": (_gm("watchdog_status").get("watchdog") or {})}


def _stack_offset() -> int:
    path = os.environ.get("E2E_STACK_LOG", "")
    return os.path.getsize(path) if path and os.path.exists(path) else -1


def _stack_lines(since: int) -> list:
    path = os.environ.get("E2E_STACK_LOG", "")
    if since < 0 or not path or not os.path.exists(path):
        return ["(E2E_STACK_LOG not available)"]
    with open(path, "rb") as f:
        f.seek(since)
        text = f.read().decode(errors="replace")
    return [l for l in text.splitlines() if any(k in l for k in _STACK_KEYS)][-200:]


def _d3_dump(label: str) -> dict:
    d = {"t": label, "utc": time.strftime("%H:%M:%S", time.gmtime())}
    for name, fn in (("props", _convolver_props), ("gm", _gm_state),
                     ("nodes", _node_states), ("pw_top", _pw_top_err)):
        try:
            d[name] = fn()
        except Exception as exc:  # noqa: BLE001 (a dump must never fail the case)
            d[name] = f"failed: {exc!r}"
    return d


D3_PROFILE = "bose-home-chn50p"


def _activate_d3_profile(local_demo_url) -> tuple:
    """Activate D3_PROFILE (publishes its 16k-tap crossover FIRs as a new
    generation), set the loaded marker to it (as the unit's restart does,
    test_f348), and read back the generation + its meta.json profile."""
    store = Path(os.environ["MUGGE_COEFFS_DIR"])
    marker = Path(os.environ["MUGGE_COEFFS_LOADED"])
    status, body = _api_post(local_demo_url, f"/api/v1/speakers/profiles/{D3_PROFILE}/activate")
    assert status == 200 and body.get("activated") is True, (status, body)
    gen = os.readlink(store / "current")
    assert gen == body.get("generation"), (gen, body.get("generation"))
    marker.write_text(gen + "\n")
    meta = json.loads((store / gen / "meta.json").read_text())
    assert meta.get("profile") == D3_PROFILE, meta
    return gen, meta.get("profile")


def _generation_files(gen: str) -> dict:
    """The generation's WAVs and their length in taps (frames)."""
    import soundfile as sf
    store = Path(os.environ["MUGGE_COEFFS_DIR"]) / gen
    return {p.name: sf.info(str(p)).frames for p in sorted(store.glob("*.wav"))}


TWO_TONE_S = 10.0         # D3 source length (AE r2 89904a37); the hit is HIT_S into it
HIT_S = 2.5


def _two_tone_with_hit(value, seconds: float = None) -> np.ndarray:
    """AE (D3 change): 60 Hz + 1 kHz, each -20 dBFS, on the 4 speaker
    inputs (AUX0-3), so mains AND subs carry a real signal; HP/IEM inputs
    (AUX4-7) silent. ONE sample of `value` on all 8 inputs at HIT_S."""
    t = np.arange(int(RATE * (seconds or TWO_TONE_S))) / RATE
    tone = 0.1 * np.sin(2 * np.pi * 60 * t) + 0.1 * np.sin(2 * np.pi * 1000 * t)
    data = np.zeros((len(t), CH), dtype=np.float32)
    data[:, :4] = tone[:, None]
    if value is not None:
        data[int(RATE * HIT_S), :] = value
    return data


@pytest.mark.parametrize("value", [None, np.nan, np.inf], ids=["none", "nan", "+inf"])
def test_single_nonfinite_sample_in_the_tone(local_demo_url, value):
    """[none] (CM / AE, F-642): the same two-tone with NO hit, the control
    for the level computation itself (it must show no deviation).

    AE ruling 999ad5bb D3, with the AE's two-tone change: a 60 Hz + 1 kHz
    two-tone (each -20 dBFS) on the speaker inputs plus ONE NaN (or +Inf)
    sample on all 8 inputs, gate open, s32 capture (patched libspa checked).
    Pass on ALL 4 speaker channels: every sample within +-its live clamp,
    and the level (100 ms RMS, 10 ms hop) back within 0.5 dB of the pre-hit
    level within 1 s of the hit. AE r2 89904a37: 10 s source, the hit at
    2.5 s, each speaker's return time reported ("NOT back within N s" when
    it is still off at the window end). HP/IEM: exactly 0 throughout. Printed per
    channel: the pre-hit level, the peak, the deviation window and the
    recovery time."""
    hop = RATE // 100
    try:
        # F-642 (AE): the coefficients D3 MEANS to test, not whatever an earlier
        # test left active: bose-home-chn50p (the real 16k-tap sub FIR),
        # activated here; the loaded marker = current, then a fresh chain.
        gen, prof = _activate_d3_profile(local_demo_url)
        # F-642 (CM): every D3 case starts on a FRESH chain, so [+inf] does
        # not inherit [nan]'s state (47162275195: the mains were "not back"
        # in [+inf] from the start).
        # No ensure_dj_mode fixture here (47178488695: [+inf] ERRORed in its
        # setup, GM 49/51 after [nan]'s recreation, Mixxx:out_1 -> AUX1 and
        # out_5 -> AUX5 missing = F-641). D3 settles DJ itself with retries
        # and asserts it; F-641 itself is tested on its own branch.
        _recreate_chain(resettle=False)
        _resettle_dj()
        dj = _gm("get_links")
        assert dj.get("mode") == "dj" and dj.get("actual") == dj.get("desired"), (
            f"D3: GM not converged in DJ mode after the chain recreation (F-641): {dj}")
        print(f"F-626 D3 {value}: coefficients: generation {gen}, profile {prof}, files "
              f"{_generation_files(gen)}")
        print(f"F-626 D3 {value}: starts on a fresh chain (recreated); GM DJ links "
              f"{dj.get('actual')}/{dj.get('desired')}")
        _clear_watchdog()
        assert _api_post(local_demo_url, "/api/v1/venue/select", {"venue": VENUE})[0] == 200
        status, body = _api_post(local_demo_url, "/api/v1/venue/gate/open")
        assert status == 200 and body.get("ok") is True, f"Open Gate failed: {status} {body}"
        time.sleep(0.5)
        limit = clamp_max()
        dumps = []
        with Capture("f626-cap-hit", fmt="s32") as cap:
            time.sleep(0.5)
            with Source("f626-hit", 0.0, 0.0, data=_two_tone_with_hit(value)) as src:
                ts = time.monotonic()      # the hit is ~HIT_S after this (+ the link latency)
                plan = [("before the hit", HIT_S - 0.4), ("right after", HIT_S + 0.2),
                        ("+1 s", HIT_S + 1.0), ("+5 s", HIT_S + 5.0)]
                log_from = None
                for label, at in plan:
                    time.sleep(max(0.0, ts + at - time.monotonic()))
                    if log_from is None:
                        log_from = _stack_offset()
                    dumps.append(_d3_dump(label))
                # F-642 (AE): the playback must still run at the window end
                # (0.5 s before the file end), so an early stop cannot recur
                # silently.
                time.sleep(max(0.0, ts + TWO_TONE_S - 0.5 - time.monotonic()))
                playing_at_window_end = src.proc.poll() is None
                # Play to the END of the file (F-642: stopping pw-play 0.3 s early
                # put the stop inside the evaluation window, 47169775093).
                time.sleep(max(0.0, ts + TWO_TONE_S + 0.3 - time.monotonic()))
            time.sleep(0.5)
            data = cap.read(min_frames=int(RATE * TWO_TONE_S))
        assert playing_at_window_end, "D3: pw-play had stopped before the evaluation window ended"
        print(f"F-626 D3 {value} dump: " + json.dumps(dumps, default=str))
        print(f"F-626 D3 {value} stack log (GM / web UI) from before the hit to +5 s:\n"
              + "\n".join(_stack_lines(log_from)))
        x = data.astype(np.float64) / FS
        env = {ch: _envelope_db(x[:, ch]) for ch in range(4)}
        # Source onset from the data: sub 1 rises from quantisation level.
        quiet = float(np.median(env[2][: (RATE // 4) // hop]))
        rise = np.nonzero(env[2] > quiet + 20.0)[0]
        assert rise.size, f"the two-tone never reached sub 1 (level {quiet:.1f} dBFS)"
        t0 = int(rise[0])                                  # in hops
        hit = t0 + int(HIT_S * RATE) // hop
        end = t0 + int((TWO_TONE_S - 0.5) * RATE) // hop   # 0.5 s before the source ends
        rec, over, slow = {}, {}, {}
        for ch in range(4):
            e = env[ch]
            pre = float(np.median(e[t0 + RATE // hop: hit - (RATE // 5) // hop]))
            seg = x[(hit - (RATE // 10) // hop) * hop:(end) * hop, ch]
            peak = float(np.abs(seg).max()) if seg.size else 0.0
            r = {"pre_db": round(pre, 2), "peak": peak, "clamp": limit[ch]}
            if float(np.abs(x[:, ch]).max()) > limit[ch] + 1e-6:
                over[ch] = r
            if limit[ch] > 0:
                dev = np.abs(e[hit - (RATE // 10) // hop:end] - pre) > 0.5
                idx = np.nonzero(dev)[0]
                base = hit - (RATE // 10) // hop
                if idx.size == 0:
                    r.update(deviation=None, return_s=0.0)
                else:
                    first, last = base + int(idx[0]), base + int(idx[-1])
                    rs = (last - hit + 1) * hop / RATE
                    window_s = (end - hit) * hop / RATE
                    r.update(deviation=[round((first - hit) * hop / RATE, 3),
                                        round((last - hit) * hop / RATE, 3)],
                             min_db=round(float(e[first:last + 1].min()), 2))
                    if last >= end - 2:   # still off at the end of the window
                        r["return_s"] = f"NOT back within {window_s:.1f} s (the window end)"
                    else:
                        r["return_s"] = round(rs, 3)
                    if last >= end - 2 or rs > 1.0:
                        slow[ch] = r
            else:
                r["recovery"] = "silent slot (clamp 0): bound only"
            rec[ch] = r
        ears = {ch: int(np.count_nonzero(data[:, ch])) for ch in range(4, CH)}
        print(f"F-626 D3 two-tone + single {value} sample, gate open: per speaker channel {rec}; "
              f"HP/IEM non-zero samples {ears}")
        assert not over and not slow and not any(ears.values()), (
            f"single {value} sample: beyond the clamp {over}; not back within 0.5 dB in 1 s "
            f"{slow}; HP/IEM non-zero {ears}")
    finally:
        _api_post(local_demo_url, "/api/v1/venue/gate/close")
        _restore_chain(local_demo_url)
        _resettle_dj()     # the next test's fixture starts on a converged graph



def _live_settled() -> dict:
    epoch = _gm("set_mode", mode="live").get("epoch", 0)
    return _gm("await_settled", since_epoch=epoch, timeout_ms=15000)


def _one_run_f32(local_demo_url, data: np.ndarray, name: str) -> np.ndarray:
    """A fresh chain, GM in live mode (no app links into the convolver in
    local-demo: our stream is its only input), gate open; F32 capture of
    the 8 outputs while `data` plays."""
    _recreate_chain(resettle=False)
    settled = _live_settled()
    print(f"F-642 NaN~0 {name}: fresh chain, GM live settled {settled.get('ok')} "
          f"({settled.get('actual')}/{settled.get('desired')})")
    _clear_watchdog()
    assert _api_post(local_demo_url, "/api/v1/venue/select", {"venue": VENUE})[0] == 200
    status, body = _api_post(local_demo_url, "/api/v1/venue/gate/open")
    assert status == 200 and body.get("ok") is True, f"Open Gate failed in live mode: {status} {body}"
    time.sleep(0.5)
    try:
        with Capture(f"f642-cap-{name}", fmt="f32") as cap:
            time.sleep(0.3)
            with Source(f"f642-src-{name}", 0.0, 0.0, data=data):
                time.sleep(len(data) / RATE + 0.5)
            return cap.read(min_frames=len(data))
    finally:
        _api_post(local_demo_url, "/api/v1/venue/gate/close")


def test_nan_behaves_exactly_like_a_zero_sample(local_demo_url):
    """AE (F-642, input scrubs): "a NaN behaves exactly like a zero
    sample". The SAME input twice, on a fresh chain each time, with our
    stream as the convolver's only input (GM live mode: in local-demo no app
    is linked, so no other signal is summed at the input port, where a NaN
    would zero it too): a 60 Hz + 1 kHz two-tone on the speaker inputs with
    a 100 ms burst on all 8 inputs, NaN in run A, 0.0 in run B. Aligned at
    the first non-zero output sample (exact on a silent background), every
    output must match within a RELATIVE tolerance (AE): max |A - B| <=
    1e-5 x that channel's peak in the runs (-100 dB); HP/IEM exactly 0 in
    both. Live mode + gate open in local-demo: AE (i), virtual, no amps."""
    n = int(RATE * 4.0)
    t = np.arange(n) / RATE
    base = np.zeros((n, CH), dtype=np.float32)
    base[:, :4] = (0.1 * np.sin(2 * np.pi * 60 * t) + 0.1 * np.sin(2 * np.pi * 1000 * t))[:, None]
    burst = slice(int(RATE * 1.5), int(RATE * 1.6))
    a = base.copy(); a[burst, :] = np.nan
    b = base.copy(); b[burst, :] = 0.0
    try:
        ra = _one_run_f32(local_demo_url, a, "nan")
        rb = _one_run_f32(local_demo_url, b, "zero")
    finally:
        _resettle_dj()
    def onset(x):
        nz = np.nonzero(np.any(x[:, :4] != 0, axis=1))[0]
        return int(nz[0]) if nz.size else None
    oa, ob = onset(ra), onset(rb)
    assert oa is not None and ob is not None, f"no signal in a capture (onsets {oa}, {ob})"
    m = min(len(ra) - oa, len(rb) - ob, n)
    xa, xb = ra[oa:oa + m].astype(np.float64), rb[ob:ob + m].astype(np.float64)
    diff, tol = {}, {}
    for ch in range(CH):
        if not np.isfinite(xa[:, ch]).all():
            diff[ch] = "NaN/Inf in run A"
            continue
        diff[ch] = float(np.abs(xa[:, ch] - xb[:, ch]).max())
        tol[ch] = 1e-5 * float(max(np.abs(xa[:, ch]).max(), np.abs(xb[:, ch]).max()))
    ears = {ch: (int(np.count_nonzero(ra[:, ch])), int(np.count_nonzero(rb[:, ch]))) for ch in range(4, CH)}
    print(f"F-642 NaN~0: onsets A {oa} B {ob}, compared {m} frames; max |A-B| per channel {diff}; "
          f"tolerance (1e-5 x peak) {tol}; HP/IEM non-zero (A, B) {ears}")
    bad = {ch: d for ch, d in diff.items() if not isinstance(d, float) or d > tol[ch]}
    assert not bad and not any(x or y for x, y in ears.values()), (
        f"a NaN does not behave like a zero sample: max |A-B| {bad}; HP/IEM non-zero {ears}")
