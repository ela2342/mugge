#!/usr/bin/env python3
"""Offline per-speaker limiter check (AE limiter r4, Q2 as ruled).

Runs the pinned LSP limiters through ``lv2host`` (lv2host.c next to this
file: a direct offline LV2 host on lilv, no PipeWire; it provides urid:map
like PipeWire does, which lilv's lv2apply does not, so LSP crashed there)
with exactly the settings of limiter-record.json:

1. +6 dBFS sine and kick into each instance at gain 0 dB -> output peak <= the
   instance's ceiling (th);
2. at the venue gain, with <= 0 dBFS input -> gain reduction 0 (output peak =
   input peak).

3. (F-627) out_latency is the same on all 4 instances (96 samples = the
   2 ms lookahead at 48 kHz) and a small impulse lands on the same output
   sample on all 4: the left and right mains (and the subs) stay aligned.
4. NaN, +Inf and -Inf samples in -> exactly 0 out and no gain reduction
   after them (Arch 7d6aaf8d: the lsp 1.2.25 LV2 port sanitizing).

One mono instance per speaker channel (limiter_<node>), mono files.

usage: offline_check.py RECORD VENUE_YML WORKDIR   (LV2_PATH must name lsp-plugins;
       $LV2HOST = the lv2host binary, default "lv2host")
"""

import json
import math
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import soundfile as sf
import yaml

RATE = 48000
SECONDS = 2.0
TOL_DB = 0.01
LATENCY = 96          # samples: lk 2 ms at 48 kHz, ovs 0 (F-627)
IMPULSE_AT = 1000
IMPULSE = 0.001       # below the LSP minimum th (0.003981): no gain reduction
# instance -> (speaker node, test tone Hz, the venue channel key for its gain).
# F-627: one mono limiter per speaker node, so a slot's node is its instance.
SIGNALS = {"limiter_left_hp": ("left_hp", 1000.0, "1_sat_l"),
           "limiter_right_hp": ("right_hp", 1000.0, "2_sat_r"),
           "limiter_sub1_lp": ("sub1_lp", 50.0, "3_sub1_lp"),
           "limiter_sub2_lp": ("sub2_lp", 50.0, "3_sub1_lp")}


def db(x):
    return 20.0 * math.log10(x)


def tone(freq, peak):
    t = np.arange(int(RATE * SECONDS)) / RATE
    return peak * np.sin(2 * np.pi * freq * t)


def kick(peak):
    """A 50 Hz -> 40 Hz decaying burst every 0.5 s, normalised to ``peak``."""
    t = np.arange(int(RATE * 0.5)) / RATE
    one = np.sin(2 * np.pi * (50 - 20 * t) * t) * np.exp(-t / 0.08)
    x = np.tile(one, int(SECONDS / 0.5))
    return peak * x / np.max(np.abs(x))


def host(inst, ctl, plugin, x, work, tag):
    """Run one instance on mono ``x``; return (output samples, control outputs)."""
    src, dst = work / f"{inst}-{tag}-in.wav", work / f"{inst}-{tag}-out.wav"
    sf.write(str(src), x.astype(np.float32), RATE, subtype="FLOAT")
    args = [os.environ.get("LV2HOST", "lv2host"), "-i", str(src), "-o", str(dst)]
    for k, v in ctl.items():
        args += ["-c", k, repr(float(v))]
    res = subprocess.run(args + [plugin], check=True, capture_output=True, text=True)
    if tag == "nonfinite":
        # Arch A3: the plugin's ports and lv2host's channel/stride facts.
        for line in res.stdout.splitlines():
            if line.startswith(("port ", "info ")):
                print(f"INFO {inst} lv2host {line}")
    if res.stderr.strip():
        # AE D2: the LSP wrapper's own messages (e.g. "Failed to allocate
        # sanitize buffer", which would mean its input sanitizing is off).
        print(f"INFO {inst} {tag} lv2host stderr: {res.stderr.strip()[:500]}")
    outs = {}
    for line in res.stdout.splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[0] == "out":
            outs[parts[1]] = float(parts[2])
    out, sr = sf.read(str(dst), dtype="float64")
    assert sr == RATE, (inst, sr)
    return out, outs


def run(inst, ctl, plugin, x, work, tag):
    return float(np.max(np.abs(host(inst, ctl, plugin, x, work, tag)[0])))


def main(record_path, venue_path, work):
    rec = json.loads(Path(record_path).read_text())
    venue = yaml.safe_load(Path(venue_path).read_text())
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    failures = []
    silent = {e["node"] for e in rec.get("slots", {}).values()
              if e.get("limit") in ("no-data", "no-speaker")}
    assert sorted(rec["instances"]) == sorted(SIGNALS), sorted(rec["instances"])
    for inst, (node, freq, vkey) in SIGNALS.items():
        r = dict(rec["instances"][inst])
        plugin = r.pop("plugin")
        th = r["th"]
        # 1. +6 dBFS at gain 0 dB: the ceiling holds.
        for tag, x in (("sine", tone(freq, 10 ** (6 / 20))), ("kick", kick(10 ** (6 / 20)))):
            peak = run(inst, r, plugin, x, work, tag)
            ok = db(peak) <= db(th) + TOL_DB
            print(f"{'PASS' if ok else 'FAIL'} {inst} {tag} +6 dBFS: out {db(peak):.2f} dBFS <= th {db(th):.2f}")
            if not ok:
                failures.append(f"{inst} {tag}")
        # 2. venue gain, 0 dBFS in: no reduction. Not for a SILENT slot (no
        # speaker / no power data, owner rule #99): its clamp is 0 and its
        # limiter at the LSP minimum, so it is meant to pass nothing.
        if node in silent:
            print(f"SKIP {inst} venue: silent slot ({node}: clamp 0)")
            continue
        g = 10 ** (float(venue["channels"][vkey]["gain_db"]) / 20)
        x = tone(freq, 1.0 * g)
        peak = run(inst, r, plugin, x, work, "venue")
        ok = abs(db(peak) - db(g)) <= TOL_DB
        print(f"{'PASS' if ok else 'FAIL'} {inst} venue {db(g):.1f} dB: out {db(peak):.2f} dBFS (GR 0)")
        if not ok:
            failures.append(f"{inst} venue")
    # 3. F-627: the same latency and the same impulse sample on all 4.
    imp = np.zeros(RATE // 10)
    imp[IMPULSE_AT] = IMPULSE
    lat, hit = {}, {}
    for inst in SIGNALS:
        r = dict(rec["instances"][inst])
        plugin = r.pop("plugin")
        out, outs = host(inst, r, plugin, imp, work, "impulse")
        lat[inst] = outs.get("out_latency")
        hit[inst] = int(np.argmax(np.abs(out)))
        print(f"INFO {inst} out_latency {lat[inst]} impulse {IMPULSE_AT} -> sample {hit[inst]}")
    ok = set(lat.values()) == {float(LATENCY)} and set(hit.values()) == {IMPULSE_AT + LATENCY}
    print(f"{'PASS' if ok else 'FAIL'} out_latency {LATENCY} and impulse at {IMPULSE_AT + LATENCY} on all 4")
    if not ok:
        failures.append("latency differs")
    # 4. NaN / +-Inf (Arch 7d6aaf8d point 3): lsp-plugins 1.2.25's LV2 wrapper
    # sanitizes every audio port (non-finite -> +-0), so a non-finite sample
    # leaves each limiter as exactly 0 and latches no gain reduction: the
    # output equals, bit for bit, the run where those samples are 0. A future
    # lsp bump that changes this (upstream master maps NaN -> -1e6) fails here.
    t = np.arange(RATE // 2) / RATE   # 0.5 s: room for a 200 ms trace after each hit cluster
    for inst in SIGNALS:
        r = dict(rec["instances"][inst])
        plugin = r.pop("plugin")
        base = 0.5 * r["th"] * np.sin(2 * np.pi * 1000.0 * t)
        bad, zero = base.copy(), base.copy()
        idx = (1000, 1001, 1002, 12000)
        for i, v in zip(idx, (np.nan, np.inf, -np.inf, np.nan)):
            bad[i], zero[i] = v, 0.0
        out_bad, _ = host(inst, r, plugin, bad, work, "nonfinite")
        out_zero, _ = host(inst, r, plugin, zero, work, "nonfinite-ref")
        hits = [float(out_bad[i + LATENCY]) for i in idx]
        ok = (np.all(np.isfinite(out_bad)) and all(h == 0.0 for h in hits)
              and np.array_equal(out_bad, out_zero))
        print(f"{'PASS' if ok else 'FAIL'} {inst} NaN/+Inf/-Inf in -> exactly 0 out "
              f"(at +{LATENCY}: {hits}), no gain reduction after (= the zeroed run)")
        if not ok:
            failures.append(f"{inst} non-finite")
            # Facts for the AE / Arch (CI 47078878172): what the plugin did.
            fin = bool(np.all(np.isfinite(out_bad)))
            d = np.abs(np.nan_to_num(out_bad, nan=9e9, posinf=9e9, neginf=9e9) - out_zero)
            j = int(np.argmax(d))
            ducked = int(np.sum((np.abs(out_zero) > 1e-6) & (np.abs(out_bad) < 0.5 * np.abs(out_zero))))
            print(f"INFO {inst} non-finite: all finite {fin}; max |bad - zeroed| {float(d[j]):.6g} "
                  f"at sample {j}; samples with the output under half the zeroed run "
                  f"(gain reduction) {ducked}; th {r['th']:.6g}")
            for i in idx:
                k = i + LATENCY
                print(f"INFO {inst} around {k}: bad {np.round(out_bad[k - 2:k + 3], 6).tolist()} "
                      f"zeroed {np.round(out_zero[k - 2:k + 3], 6).tolist()}")
            # Arch A1: the hits set to what the LSP sanitize gives (+0, +0,
            # -0, +0): bit-equal to out_bad means the plugin did sanitize.
            san = zero.copy()
            for i, v in zip(idx, (0.0, 0.0, -0.0, 0.0)):
                san[i] = v
            out_san, _ = host(inst, r, plugin, san, work, "sanitized")
            same = bool(np.array_equal(out_bad, out_san, equal_nan=True))
            print(f"INFO {inst} A1 sanitized hits (+0,+0,-0,+0): bit-equal to the NaN/Inf run {same}; "
                  f"max |diff| {float(np.max(np.abs(np.nan_to_num(out_bad, nan=9e9) - out_san))):.6g}")
            # Arch A2: huge FINITE values at the hits (+1e30, +1e30, -1e30, +1e30):
            # the same pattern as out_bad means the limiter saw a huge value.
            huge = zero.copy()
            for i, v in zip(idx, (1e30, 1e30, -1e30, 1e30)):
                huge[i] = v
            out_huge, _ = host(inst, r, plugin, huge, work, "huge")
            print(f"INFO {inst} A2 +-1e30 hits: max |NaN/Inf run - 1e30 run| "
                  f"{float(np.max(np.abs(np.nan_to_num(out_bad, nan=9e9) - out_huge))):.6g}; "
                  f"1e30 run at the hits +{LATENCY}: {[float(out_huge[i + LATENCY]) for i in idx]}")
            # AE D1: the gain-reduction trace, 5 ms blocks from 5 ms before
            # each hit cluster to 200 ms after: the peak of the output with
            # the bad samples vs the zeroed run, and their ratio in dB (the
            # ducking depth and recovery). The input the plugin saw after
            # its own sanitize is not readable from the host (private buffer).
            blk = RATE // 200
            for i in (idx[0], idx[-1]):
                k = i + LATENCY
                for b0 in range(k - blk, min(k + RATE // 5, len(out_bad)), blk):
                    pb = float(np.max(np.abs(np.nan_to_num(out_bad[b0:b0 + blk], nan=9e9))))
                    pz = float(np.max(np.abs(out_zero[b0:b0 + blk])))
                    gr = 20 * np.log10(max(pb, 1e-30) / max(pz, 1e-30)) if pz > 1e-9 else float("nan")
                    print(f"TRACE {inst} hit {i} t {(b0 - k) / RATE * 1e3:+.0f} ms: "
                          f"out {pb:.6g} zeroed {pz:.6g} gr {gr:+.2f} dB")
    # Negative (AE + QE): a misspelled pinned setting must make the host fail,
    # never run on the plugin's default.
    r = dict(rec["instances"]["limiter_sub1_lp"])
    plugin = r.pop("plugin")
    r["thh"] = r.pop("th")
    try:
        run("limiter_sub1_lp", r, plugin, tone(50.0, 0.5), work, "neg")
        ok = False
    except subprocess.CalledProcessError:
        ok = True
    print(f"{'PASS' if ok else 'FAIL'} a misspelled control symbol (thh) is refused")
    if not ok:
        failures.append("unknown symbol accepted")
    if failures:
        print("FAILED:", ", ".join(failures))
        return 1
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:4]))
