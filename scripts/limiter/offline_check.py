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

Mains: the stereo instance with a 2-ch file; subs: mono files.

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
# instance -> (channels, test tone Hz, the venue channel key for its gain)
# The speaker nodes each instance limits (silent slots: owner rule #99).
NODES = {"limiter_mains": ("left_hp", "right_hp"), "limiter_sub1": ("sub1_lp",),
         "limiter_sub2": ("sub2_lp",)}
SIGNALS = {"limiter_mains": (2, 1000.0, "1_sat_l"),
           "limiter_sub1": (1, 50.0, "3_sub1_lp"),
           "limiter_sub2": (1, 50.0, "3_sub1_lp")}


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


def run(inst, ctl, plugin, x, channels, work, tag):
    data = np.stack([x] * channels, axis=1) if channels == 2 else x
    src, dst = work / f"{inst}-{tag}-in.wav", work / f"{inst}-{tag}-out.wav"
    sf.write(str(src), data.astype(np.float32), RATE, subtype="FLOAT")
    args = [os.environ.get("LV2HOST", "lv2host"), "-i", str(src), "-o", str(dst)]
    for k, v in ctl.items():
        args += ["-c", k, repr(float(v))]
    subprocess.run(args + [plugin], check=True)
    out, sr = sf.read(str(dst), dtype="float64")
    assert sr == RATE, (inst, sr)
    return float(np.max(np.abs(out)))


def main(record_path, venue_path, work):
    rec = json.loads(Path(record_path).read_text())
    venue = yaml.safe_load(Path(venue_path).read_text())
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    failures = []
    silent = {e["node"] for e in rec.get("slots", {}).values()
              if e.get("limit") in ("no-data", "no-speaker")}
    for inst, (channels, freq, vkey) in SIGNALS.items():
        r = dict(rec["instances"][inst])
        plugin = r.pop("plugin")
        th = r["th"]
        # 1. +6 dBFS at gain 0 dB: the ceiling holds.
        for tag, x in (("sine", tone(freq, 10 ** (6 / 20))), ("kick", kick(10 ** (6 / 20)))):
            peak = run(inst, r, plugin, x, channels, work, tag)
            ok = db(peak) <= db(th) + TOL_DB
            print(f"{'PASS' if ok else 'FAIL'} {inst} {tag} +6 dBFS: out {db(peak):.2f} dBFS <= th {db(th):.2f}")
            if not ok:
                failures.append(f"{inst} {tag}")
        # 2. venue gain, 0 dBFS in: no reduction. Not for a SILENT slot (no
        # speaker / no power data, owner rule #99): its clamp is 0 and its
        # limiter at the LSP minimum, so it is meant to pass nothing.
        if set(NODES[inst]) <= silent:
            print(f"SKIP {inst} venue: silent slot ({', '.join(NODES[inst])}: clamp 0)")
            continue
        g = 10 ** (float(venue["channels"][vkey]["gain_db"]) / 20)
        x = tone(freq, 1.0 * g)
        peak = run(inst, r, plugin, x, channels, work, "venue")
        ok = abs(db(peak) - db(g)) <= TOL_DB
        print(f"{'PASS' if ok else 'FAIL'} {inst} venue {db(g):.1f} dB: out {db(peak):.2f} dBFS (GR 0)")
        if not ok:
            failures.append(f"{inst} venue")
    # Negative (AE + QE): a misspelled pinned setting must make the host fail,
    # never run on the plugin's default.
    r = dict(rec["instances"]["limiter_sub1"])
    plugin = r.pop("plugin")
    r["thh"] = r.pop("th")
    try:
        run("limiter_sub1", r, plugin, tone(50.0, 0.5), 1, work, "neg")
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
