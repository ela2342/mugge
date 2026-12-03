"""F-642 T1 (Arch 06948380, CM): which stage of the sub 1 chain holds the
level offset after ONE non-finite sample?

D3 (CI 47169775093, with the input scrubs): after one NaN/+Inf sample the
subs stay ~7 dB off their pre-hit level for > 7 s while the mains recover at
once, with every gain Mult and limiter th unchanged (no GM/UI write).

This builds the sub 1 chain as separate PipeWire filter-chain clients, one
per VARIANT, each a 1-channel copy of the installed conf's sub 1 nodes (the
same coefficient file, delay, limiter plugin), with the live gate-open
control values read from the running convolver. Into each: the D3 two-tone
(60 Hz + 1 kHz, -20 dBFS each), 10 s, with ONE NaN at 2.5 s, captured as
F32 at the variant's output (no int conversion, no scrub after it):

  (i)   conv
  (ii)  conv -> delay
  (iii) conv -> delay -> gain
  (iv)  conv -> delay -> gain -> scrub -> limiter      (full minus backstop)
  (v)   conv -> delay -> gain -> scrub -> limiter -> clamp   (the full chain)
  (vi)  scrub_in -> (v)                                 (as shipped, with the input scrub)
  (ctl) (v) with NO hit                                 (is the offset there without a NaN?)

Per variant: the pre-hit SUB-BAND level (20-200 Hz, 100 ms = 6 whole 60 Hz
periods RMS, 10 ms hop), the longest run of exact digital zeros after the
hit, the largest
deviation later than 1 s after the hit, NaN/Inf counts. The first variant
off by > 0.5 dB beyond 1 s is the HOLDER. T2: each variant's delay
Feedback/Feedforward are read back from pw-dump while it runs. Also logged:
the coefficient file + tap count of every convolver in the installed conf.
The test FAILS if any variant holds an offset (and names it), so the run
shows the result; everything is printed (-rP).
"""

import os
import re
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
from fixtures.chain_io import CONVOLVER, RATE, _ports, finish, node_ids, wait

pytestmark = [pytest.mark.service_integration, pytest.mark.destructive,
              pytest.mark.needs_pw]

SECONDS = 10.0
HIT_S = 2.5
SETTLE_S = 1.0          # the Arch/AE recovery window after the hit
TOL_DB = 0.5
# AE (via CM): level windows of a WHOLE number of 60 Hz periods (100 ms =
# 6 periods, a 10 ms = 0.6-period hop is fine for the window itself), on
# the SUB BAND only (20-200 Hz), so neither period cut-off nor 1 kHz
# leakage can fake an offset (the D3 "7.27" was a window-end artefact).
WIN, HOP = 6 * RATE // 60, RATE // 100
SUB_BAND_HZ = (20.0, 200.0)


@pytest.fixture(scope="module", autouse=True)
def _virtual_stack_only():
    refusal = virtual_stack_refusal(BACKEND_TYPE, _pw_dump())
    if refusal:
        pytest.fail(f"Refusing to run the F-642 chain variants: {refusal}", pytrace=False)


# -- the installed conf ------------------------------------------------------

def _installed_conf() -> str:
    return (Path(os.environ["PI4AUDIO_PW_CONF_DIR"]) / "30-convolver.conf").read_text()


def _block(conf: str, name: str) -> str:
    """The `{ ... }` node block whose `name = <name>` line is in it."""
    m = re.search(r"\bname\s*=\s*" + re.escape(name) + r"\b", conf)
    assert m, f"node {name} not in the installed conf"
    start = conf.rfind("{", 0, m.start())
    depth, i = 0, start
    while True:
        c = conf[i]
        depth += c == "{"
        depth -= c == "}"
        i += 1
        if depth == 0:
            return conf[start:i]


def _with_controls(block: str, values: dict) -> str:
    """The block with these control values (replaced in place, or added)."""
    for k, v in values.items():
        pat = r'("' + re.escape(k) + r'"|\b' + re.escape(k) + r')\s*=\s*-?[0-9.eE+-]+'
        if re.search(pat, block):
            block = re.sub(pat, lambda m: f"{m.group(1)} = {float(v)!r}", block, count=1)
        elif "control" in block:
            block = re.sub(r"control\s*=\s*\{", lambda m: m.group(0) + f' "{k}" = {float(v)!r}',
                           block, count=1)
        else:
            block = block.rstrip()[:-1] + f' control = {{ "{k}" = {float(v)!r} }} }}'
    return block


def _coeff_files(conf: str) -> list:
    """(node, file, taps) of every convolver in the installed conf."""
    out = []
    for m in re.finditer(r"name\s*=\s*(conv_\w+)", conf):
        blk = _block(conf, m.group(1))
        f = re.search(r'filename\s*=\s*"([^"]+)"', blk)
        path = f.group(1) if f else "?"
        try:
            taps = sf.info(path).frames
        except Exception as exc:  # noqa: BLE001 (a log line, not a verdict)
            taps = f"unreadable ({exc!r})"
        out.append((m.group(1), path, taps))
    return out


def _live_props() -> dict:
    """Every Props param of the running convolver (gate open: GM's values)."""
    out = {}
    for o in _pw_dump():
        info = o.get("info") or {}
        if (info.get("props") or {}).get("node.name") != CONVOLVER:
            continue
        for p in (info.get("params") or {}).get("Props", []):
            params = (p.get("params") or []) if isinstance(p, dict) else []
            for i in range(0, len(params) - 1, 2):
                if isinstance(params[i], str):
                    out[params[i]] = params[i + 1]
    return out


def _node_props(name: str) -> dict:
    out = {}
    for o in _pw_dump():
        info = o.get("info") or {}
        if (info.get("props") or {}).get("node.name") != name:
            continue
        for p in (info.get("params") or {}).get("Props", []):
            params = (p.get("params") or []) if isinstance(p, dict) else []
            for i in range(0, len(params) - 1, 2):
                if isinstance(params[i], str):
                    out[params[i]] = params[i + 1]
    return out


# -- one variant: a separate 1-channel filter-chain client --------------------

STAGES = ("scrub_in", "conv", "delay", "gain", "scrub", "limiter", "clamp")
VARIANTS = {
    "i_conv": ("conv",),
    "ii_delay": ("conv", "delay"),
    "iii_gain": ("conv", "delay", "gain"),
    "iv_limiter": ("conv", "delay", "gain", "scrub", "limiter"),
    "v_full": ("conv", "delay", "gain", "scrub", "limiter", "clamp"),
    "vi_shipped": ("scrub_in", "conv", "delay", "gain", "scrub", "limiter", "clamp"),
}


def _stage_blocks(conf: str, live: dict) -> dict:
    """stage -> (node name, block, in port, out port) for sub 1."""
    lim = "limiter_sub1_lp" if re.search(r"name\s*=\s*limiter_sub1_lp\b", conf) else "limiter_sub1"
    nodes = {"scrub_in": "scrub_in_sub1_lp", "conv": "conv_sub1_lp", "delay": "delay_sub1_lp",
             "gain": "gain_sub1_lp", "scrub": "scrub_sub1_lp", "limiter": lim,
             "clamp": "clamp_sub1_lp"}
    out = {}
    for st, name in nodes.items():
        blk = _block(conf, name)
        vals = {k.split(":", 1)[1]: v for k, v in live.items()
                if k.startswith(name + ":") and isinstance(v, (int, float))}
        if vals:
            blk = _with_controls(blk, vals)
        is_lv2 = re.search(r"\btype\s*=\s*lv2\b", blk) is not None
        out[st] = (name, blk, "in" if is_lv2 else "In", "out" if is_lv2 else "Out")
    return out


def _variant_conf(tag: str, stages: tuple, blocks: dict) -> str:
    names = [blocks[s] for s in stages]
    links = "\n".join(f'{{ output = "{a[0]}:{a[3]}" input = "{b[0]}:{b[2]}" }}'
                      for a, b in zip(names, names[1:]))
    return f"""context.modules = [
{{ name = libpipewire-module-filter-chain
  args = {{
    node.description = "F-642 T1 {tag}"
    filter.graph = {{
      nodes = [
{chr(10).join(b[1] for b in names)}
      ]
      links = [
{links}
      ]
      inputs = [ "{names[0][0]}:{names[0][2]}" ]
      outputs = [ "{names[-1][0]}:{names[-1][3]}" ]
    }}
    capture.props = {{
      node.name = "f642-{tag}"
      audio.channels = 1
      audio.position = [ MONO ]
      node.autoconnect = false
      node.dont-fallback = true
      session.suspend-timeout-seconds = 0
      node.pause-on-idle = false
    }}
    playback.props = {{
      node.name = "f642-{tag}-out"
      audio.channels = 1
      audio.position = [ MONO ]
      node.autoconnect = false
      session.suspend-timeout-seconds = 0
      node.pause-on-idle = false
    }}
  }}
}}
]
"""


def _signal(hit) -> np.ndarray:
    t = np.arange(int(RATE * SECONDS)) / RATE
    x = (0.1 * np.sin(2 * np.pi * 60 * t) + 0.1 * np.sin(2 * np.pi * 1000 * t)).astype(np.float32)
    if hit is not None:
        x[int(RATE * HIT_S)] = hit
    return x


def _link(out_node: str, in_node: str, proc=None) -> None:
    outs = wait(lambda: _ports(out_node, "out"), 10.0) or []
    ins = wait(lambda: _ports(in_node, "in"), 10.0) or []
    assert outs and ins, (f"ports {out_node} {outs} -> {in_node} {ins}"
                          f"{'' if proc is None or proc.poll() is None else ' ' + finish(proc)[-800:]}")
    r = subprocess.run(["pw-link", f"{out_node}:{outs[0]}", f"{in_node}:{ins[0]}"],
                       capture_output=True, text=True, timeout=5)
    assert r.returncode == 0, f"pw-link {out_node}:{outs[0]} -> {in_node}:{ins[0]}: {r.stderr}"


def _sub_band(x: np.ndarray) -> np.ndarray:
    n = 1 << int(np.ceil(np.log2(len(x))))
    X = np.fft.rfft(x, n=n)
    f = np.fft.rfftfreq(n, 1.0 / RATE)
    X[(f < SUB_BAND_HZ[0]) | (f > SUB_BAND_HZ[1])] = 0.0
    return np.fft.irfft(X, n=n)[:len(x)]


def _longest_zero_run(x: np.ndarray) -> int:
    z = np.concatenate([[0], (x == 0.0).astype(np.int8), [0]])
    d = np.diff(z)
    starts, ends = np.flatnonzero(d == 1), np.flatnonzero(d == -1)
    return int((ends - starts).max()) if len(starts) else 0


def _envelope_db(x: np.ndarray) -> np.ndarray:
    n = max(0, (len(x) - WIN) // HOP + 1)
    return np.array([20 * np.log10(max(float(np.sqrt(np.mean(x[i * HOP:i * HOP + WIN] ** 2))), 1e-12))
                     for i in range(n)])


def _run_variant(tag: str, stages: tuple, blocks: dict, hit) -> dict:
    tmp = Path(tempfile.mkdtemp(prefix=f"f642-{tag}-"))
    (tmp / "pipewire" / "filter-chain.conf.d").mkdir(parents=True)
    (tmp / "pipewire" / "filter-chain.conf.d" / "f642.conf").write_text(_variant_conf(tag, stages, blocks))
    chain = subprocess.Popen(["pipewire", "-c", "filter-chain.conf"],
                             env={**os.environ, "XDG_CONFIG_HOME": str(tmp)},
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    src_path, cap_path = tmp / "src.wav", tmp / "cap.aiff"
    sf.write(str(src_path), _signal(hit), RATE, subtype="FLOAT")
    play = rec = None
    try:
        ok = wait(lambda: node_ids(f"f642-{tag}") and node_ids(f"f642-{tag}-out"), 10.0)
        assert ok, f"{tag}: the variant's nodes did not appear: {finish(chain)[-1500:]}"
        rec = subprocess.Popen(
            ["pw-record", "--target", "0", "-P",
             f"node.name=f642-{tag}-cap,node.autoconnect=false,node.dont-fallback=true",
             "--format", "f32", "--rate", str(RATE), "--channels", "1", str(cap_path)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        _link(f"f642-{tag}-out", f"f642-{tag}-cap", rec)
        play = subprocess.Popen(
            ["pw-play", "--target", "0", "-P",
             f"node.name=f642-{tag}-src,node.autoconnect=false,node.dont-fallback=true",
             str(src_path)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        _link(f"f642-{tag}-src", f"f642-{tag}", play)
        time.sleep(HIT_S + 1.0)
        t2 = {k: v for k, v in _node_props(f"f642-{tag}").items()
              if k.endswith((":Feedback", ":Feedforward", ":Delay (s)", ":Mult", ":th"))}
        wait(lambda: play.poll() is not None, SECONDS + 5.0)
        time.sleep(0.3)
    finally:
        for p in (play, rec):
            finish(p)
        if chain.poll() is None:
            chain.terminate()
        try:
            chain.wait(timeout=5)
        except subprocess.TimeoutExpired:
            chain.kill()
    data, sr = sf.read(str(cap_path), dtype="float32", always_2d=True)
    x = data[:, 0].astype(np.float64)
    shutil.rmtree(tmp, ignore_errors=True)
    assert sr == RATE and len(x) > RATE * 4, f"{tag}: capture {len(x)} frames at {sr}"
    xf = np.nan_to_num(x, nan=0.0, posinf=0.0, neginf=0.0)
    # Align to the source: the tone onset = the first sample above 10 % of
    # the capture's (finite) peak.
    thr = 0.1 * float(np.max(np.abs(xf))) if np.any(xf) else 0.0
    on = int(np.argmax(np.abs(xf) > thr)) if thr > 0 else 0
    late = slice(on + int((HIT_S + SETTLE_S) * RATE), None)
    nan, inf = int(np.isnan(x[late]).sum()), int(np.isinf(x[late]).sum())
    nan_all, inf_all = int(np.isnan(x).sum()), int(np.isinf(x).sum())
    # Exact digital zeros after the hit (11e7bf60 / d847ebef: the subs at 0 for > 7 s).
    zero_run = _longest_zero_run(x[on + int(HIT_S * RATE):]) / RATE
    e = _envelope_db(_sub_band(xf[on:]))
    hit_i = int(HIT_S * RATE) // HOP
    pre = float(np.median(e[RATE // HOP: hit_i - (RATE // 5) // HOP]))
    after = e[hit_i + int(SETTLE_S * RATE) // HOP: len(e) - 2]
    dev = float(np.max(np.abs(after - pre))) if len(after) else float("nan")
    worst_t = (float(np.argmax(np.abs(after - pre))) * HOP / RATE + SETTLE_S) if len(after) else None
    return {"pre_db": round(pre, 2), "max_dev_after_1s_db": round(dev, 2),
            "at_s_after_hit": None if worst_t is None else round(worst_t, 2),
            "min_after_db": round(float(np.min(after)), 2) if len(after) else None,
            "longest_exact_zero_run_after_hit_s": round(zero_run, 3),
            "nan_after_1s": nan, "inf_after_1s": inf, "nan_total": nan_all, "inf_total": inf_all,
            "frames": len(x), "onset": on, "t2_props": t2}


def _gm(cmd: str, **fields) -> dict:
    return _rpc_call("127.0.0.1", GM_PORT, {"cmd": cmd, **fields})


def test_f642_which_stage_holds_the_sub_offset(local_demo_url):
    """No DJ mode needed: the variants are separate clients fed by their own
    source (CI 47177814570 errored in ensure_dj_mode's setup, GM 48/51
    links after an earlier test's chain recreation, F-626)."""
    conf = _installed_conf()
    # A latch left by an earlier test refuses Open Gate (as in test_f626).
    if (_gm("watchdog_status").get("watchdog") or {}).get("latched"):
        assert _gm("watchdog_unlatch").get("ok"), "watchdog_unlatch failed"
    print("F-642 T1 coefficient files (node, file, taps):")
    for row in _coeff_files(conf):
        print(f"  {row}")
    # The live gate-open values (GM writes th, clamps, gains at Open Gate).
    try:
        assert _api_post(local_demo_url, "/api/v1/venue/select", {"venue": VENUE})[0] == 200
        status, body = _api_post(local_demo_url, "/api/v1/venue/gate/open")
        assert status == 200 and body.get("ok") is True, f"Open Gate failed: {status} {body}"
        time.sleep(0.5)
        live = _live_props()
    finally:
        _api_post(local_demo_url, "/api/v1/venue/gate/close")
    sub1 = {k: v for k, v in live.items() if "sub1" in k}
    print(f"F-642 T1 live sub 1 controls (gate open): {sub1}")
    blocks = _stage_blocks(conf, live)
    results, holder = {}, None
    # CM: the case to explain is WITHOUT the input scrub; (vi) stays as the
    # shipped reference, and the no-hit control is the full chain without it.
    plan = list(VARIANTS.items()) + [("ctl_no_hit", VARIANTS["v_full"])]
    for tag, stages in plan:
        r = _run_variant(tag, stages, blocks, None if tag == "ctl_no_hit" else np.nan)
        results[tag] = r
        held = (not (r["max_dev_after_1s_db"] <= TOL_DB) or r["nan_after_1s"] or r["inf_after_1s"]
                or r["longest_exact_zero_run_after_hit_s"] > SETTLE_S)
        print(f"F-642 T1 {tag} {' -> '.join(stages)}: {'HOLDS' if held else 'recovers'} {r}")
        if held and holder is None and tag != "ctl_no_hit":
            holder = tag
    print(f"F-642 T1 summary: holder = {holder}; control without a hit: "
          f"max deviation {results['ctl_no_hit']['max_dev_after_1s_db']} dB")
    assert holder is None, (
        f"F-642 T1: the first variant still off by > {TOL_DB} dB later than {SETTLE_S} s after "
        f"ONE NaN is {holder} ({' -> '.join(VARIANTS[holder])}): {results[holder]}")
