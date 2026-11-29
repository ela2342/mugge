"""Per-speaker limiter ceilings (AE design r4 6edb243d on r2 5ed405ab, E4).

ONE function computes the ceiling of every speaker slot of the deployed
convolver from the data files; the shipped conf, the record, board-guard's
expectations and GM's gate guard all use its output (r2 section 4).

    ceiling (linear, at the USBStreamer, full scale 1.0) =
        min( sqrt(P_rated x Z_min), V_amp_max / K_isp ) / ( V_dac_fs x G_amp x K_cal )

- P_rated: the identity's max_power_watts; Z_min = 0.8 x impedance_ohm unless
  the identity states min_impedance_ohm.
- V_amp_max = sqrt(max_output_power_watts x nominal_impedance_ohm) of the amp;
  G_amp = its voltage_gain (knobs fully up, A35); V_dac_fs = the DAC's
  output_level_0dbfs_vrms.
- K_isp: the intersample term, 1/cos(pi x f_max / fs), capped at +3 dB. Since
  F-348 (AE 39e268c3) the amp term uses the ROLE's worst case (mains: the cap;
  subs: f_max = SUB_ROLE_F_MAX_HZ), not the FIR's own f_max. The FIR's f_max
  (recorded per slot for GM's f_max rule) is the highest frequency it passes above
  -60 dB. Without a FIR the cap applies (Q1: only when the boot venue names no
  committed set). It applies to the amp-clip limit only, not to the heat limit.
- K_cal: a separate named margin for the unmeasured amp gain, 1.0 dB (A35).
- The mains share ONE stereo limiter: its threshold = min(left, right) (E3).
- A slot without a speaker gets the lowest ceiling of its kind (AE r4: sub2 =
  sub1), else the lowest of all.
- Fail-safe (r2 section 4): a speaker with an unparsable value gets the lowest
  computed ceiling, with a finding; no parsable speaker at all = an error.
- D-123 (owner): a profile speaker entry may set
  ``limiter_ceiling_override_dbfs``. That slot then uses the override, always
  clamped to the slot's amp-chain cap (amp_clip_cap), with limit
  "user-override"; the record notes the requested value and whether it was
  clamped. Overrides never feed the fail-safe floor of other slots.
"""

from __future__ import annotations

import hashlib
import math
from pathlib import Path

SLOTS = (
    ("combined_left_hp.wav", 0, "highpass", "left_hp"),
    ("combined_right_hp.wav", 1, "highpass", "right_hp"),
    ("combined_sub1_lp.wav", 2, "lowpass", "sub1_lp"),
    ("combined_sub2_lp.wav", 3, "lowpass", "sub2_lp"),
)
RATE = 48000
NFFT = 65536
K_ISP_CAP_DB = 3.0
# F-348 (AE 2e316366 + addendum 39e268c3): the sub role's maximum f_max. The
# amp term of EVERY ceiling uses the ROLE's worst-case K_isp (mains: the 3 dB
# cap; subs: K_isp at this f_max), the same as amp_clip_cap, never the FIR's
# own f_max; the publish validator refuses a sub-slot FIR above it.
SUB_ROLE_F_MAX_HZ = 2000.0


def role_k_isp_db(kind: str) -> float:
    """The role's worst-case K_isp (dB): highpass = mains, lowpass = subs."""
    return K_ISP_CAP_DB if kind == "highpass" else k_isp_db(SUB_ROLE_F_MAX_HZ)
K_CAL_DB = 1.0
F_MAX_FLOOR_DB = -60.0
Z_MIN_FACTOR = 0.8
OVERRIDE_KEY = "limiter_ceiling_override_dbfs"
LIMIT_OVERRIDE = "user-override"
LIMIT_FAILSAFE = "fail-safe"


def override_dbfs(spk: dict) -> float | None:
    """The speaker entry's D-123 ceiling override (dBFS), or None.

    Raises ValueError for a value that is set but not a finite number <= 0
    (the publish validator then refuses the profile)."""
    v = (spk or {}).get(OVERRIDE_KEY)
    if v is None or v == "":
        return None
    x = float(v)
    if not math.isfinite(x) or x > 0:
        raise ValueError(f"{OVERRIDE_KEY} must be a number <= 0 dBFS, got {v!r}")
    return x


class CeilingError(ValueError):
    """No ceiling can be computed (nothing parsable)."""


def _db(x: float) -> float:
    return 20.0 * math.log10(x)


def _lin(db: float) -> float:
    return 10.0 ** (db / 20.0)


def fir_f_max(path: str) -> float | None:
    """Highest frequency where the FIR's |H| is above -60 dB (None: all-zero)."""
    import numpy as np
    import soundfile as sf
    data, _ = sf.read(path, dtype="float64")
    if not np.any(data):
        return None
    h = np.abs(np.fft.rfft(data, NFFT))
    f = np.fft.rfftfreq(NFFT, 1.0 / RATE)
    above = np.flatnonzero(20.0 * np.log10(np.maximum(h, 1e-20)) > F_MAX_FLOOR_DB)
    return float(f[above[-1]]) if above.size else None


def k_isp_db(f_max: float | None) -> float:
    """1/cos(pi f_max / fs) in dB, capped at +3 dB (None = the cap)."""
    if f_max is None:
        return K_ISP_CAP_DB
    c = math.cos(math.pi * f_max / RATE)
    if c <= 0:
        return K_ISP_CAP_DB
    return min(K_ISP_CAP_DB, _db(1.0 / c))


def _sha256(path: str) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def shipped_identity_floor(kind: str, amp: dict, dac: dict, k_cal_db: float = K_CAL_DB,
                           identities_dir: Path | None = None) -> float | None:
    """F-348 (AE 3e23df06): the LOWEST ceiling of any SHIPPED speaker identity
    on this role's amp chain (min(heat, the role's amp term) / full scale),
    the fail-safe floor for a slot whose own power data is missing. Today
    the CHN-50P, -33.85 dBFS, for mains and subs. None if no shipped
    identity has power data."""
    import os
    import yaml
    d = identities_dir or Path(os.environ.get("MUGGE_SPEAKERS_SHIPPED_DIR") or
                               Path(__file__).resolve().parents[2] / "configs" / "speakers") / "identities"
    v_dac = float(dac["output_level_0dbfs_vrms"])
    g_amp = float(amp["voltage_gain"])
    v_amp = math.sqrt(float(amp["max_output_power_watts"]) * float(amp["nominal_impedance_ohm"]))
    full = v_dac * g_amp * _lin(k_cal_db)
    clip = v_amp / _lin(role_k_isp_db(kind))
    out = []
    for f in sorted(Path(d).glob("*.yml")):
        try:
            ident = yaml.safe_load(f.read_text()) or {}
            p = float(ident["max_power_watts"])
            z = float(ident.get("min_impedance_ohm") or Z_MIN_FACTOR * float(ident["impedance_ohm"]))
        except (OSError, KeyError, TypeError, ValueError):
            continue
        if p > 0 and z > 0:
            out.append(min(math.sqrt(p * z), clip) / full)
    return min(out) if out else None


def compute_ceilings(profile: dict, identities: dict, amp: dict, dac: dict,
                     firs: dict[str, str] | None = None,
                     k_cal_db: float = K_CAL_DB) -> dict:
    """Ceilings for the 4 speaker slots.

    ``amp`` / ``dac``: the ``specs`` of the hardware profiles. ``firs``: slot
    file name -> the FIR that runs there (the committed boot-venue set), or
    None for the 3 dB cap on every slot.

    Returns {"slots": {slot: {...}}, "mains_th": float, "findings": [...]}.
    """
    v_dac = float(dac["output_level_0dbfs_vrms"])
    g_amp = float(amp["voltage_gain"])
    v_amp = math.sqrt(float(amp["max_output_power_watts"]) * float(amp["nominal_impedance_ohm"]))
    full_scale_v = v_dac * g_amp * _lin(k_cal_db)

    by_ch = {spk.get("channel"): (key, spk) for key, spk in profile.get("speakers", {}).items()}
    findings, out = [], {}
    for name, ch, kind, node in SLOTS:
        entry = {"node": node, "kind": kind, "speaker": None}
        fir = (firs or {}).get(name)
        f_max = fir_f_max(fir) if fir else None
        entry["fir_sha256"] = _sha256(fir) if fir else None
        entry["f_max_hz"] = None if f_max is None else round(f_max, 1)
        entry["k_isp_db"] = round(role_k_isp_db(kind), 3)
        if ch in by_ch:
            key, spk = by_ch[ch]
            entry["speaker"] = key
            entry["identity"] = spk.get("identity")
            ident = identities.get(spk.get("identity")) or {}
            ov = override_dbfs(spk)
            if ov is not None:
                # D-123: the user's ceiling, clamped below to nothing and above
                # to the slot's own amp-chain cap; computed in the loop below.
                entry["override_dbfs"] = ov
            try:
                p = float(ident["max_power_watts"])
                z = float(ident.get("min_impedance_ohm") or Z_MIN_FACTOR * float(ident["impedance_ohm"]))
                if p <= 0 or z <= 0:
                    raise ValueError("non-positive")
            except (KeyError, TypeError, ValueError) as exc:
                if "override_dbfs" not in entry:
                    findings.append(f"{key}: unparsable power/impedance ({exc}); lowest ceiling used")
            else:
                heat = math.sqrt(p * z)
                clip = v_amp / _lin(role_k_isp_db(kind))   # = amp_clip_cap x full scale
                entry["limit"] = "heat" if heat <= clip else "amp"
                entry["mult"] = min(heat, clip) / full_scale_v
        out[name] = entry

    computed = [e["mult"] for e in out.values() if "mult" in e]
    needs_borrow = [n for n, e in out.items() if "mult" not in e and "override_dbfs" not in e]
    if not computed and needs_borrow and not any("override_dbfs" in e for e in out.values()):
        raise CeilingError("no speaker with a parsable power/impedance: no ceilings")
    lowest = min(computed) if computed else None
    # The data-derived ceilings, taken before any override replaces one: a
    # slot without a speaker borrows from these, never from an override.
    data_mult = {n: (e["mult"], e["kind"]) for n, e in out.items() if "mult" in e}
    for name, _, kind, _ in SLOTS:
        e = out[name]
        own_clip = v_amp / _lin(role_k_isp_db(kind)) / full_scale_v
        if "override_dbfs" in e:
            # D-123: a user override replaces the computed ceiling, always
            # clamped to the slot's amp-chain cap.
            e["computed_limit"] = e.get("limit")
            req = _lin(e["override_dbfs"])
            e["override_clamped"] = req > own_clip
            e["mult"], e["limit"] = min(req, own_clip), LIMIT_OVERRIDE
            continue
        if "mult" in e:
            continue
        if e["speaker"] is None:
            same = [m for m, k in data_mult.values() if k == kind]
            if same:
                e["mult"], e["limit"] = min(same), "same-kind"
            elif lowest is not None:
                e["mult"], e["limit"] = lowest, "lowest"
            else:
                floor = shipped_identity_floor(kind, amp, dac, k_cal_db)
                if floor is None:
                    raise CeilingError("no speaker with a parsable power/impedance: no ceilings")
                e["mult"], e["limit"] = floor, LIMIT_FAILSAFE
        else:
            # AE 3e23df06: no power data -> never the amp's limit; at most the
            # most fragile SHIPPED speaker on this amp chain.
            floor = shipped_identity_floor(kind, amp, dac, k_cal_db)
            cands = [x for x in (lowest, floor) if x is not None]
            if not cands:
                raise CeilingError("no speaker with a parsable power/impedance: no ceilings")
            e["mult"], e["limit"] = min(cands), LIMIT_FAILSAFE
        # F-348 (AE 39e268c3, mains too): a borrowed ceiling never exceeds the
        # slot's own role amp term (e.g. mains without power data must not get
        # a sub's ceiling, which uses a smaller K_isp): th <= cap by construction.
        if e["mult"] > own_clip:
            e["mult"] = own_clip
    for e in out.values():
        e["dbfs"] = round(_db(e["mult"]), 2)
    mains_th = min(out["combined_left_hp.wav"]["mult"], out["combined_right_hp.wav"]["mult"])
    # F-348 add-3 (option B): the amp-chain cap per channel, independent of
    # any speaker: V_amp_max / K_isp(role) / (V_dac x G_amp x K_cal). K_isp
    # is the ROLE's worst case fixed here, never the generation's f_max (AE).
    for name, _, kind, _ in SLOTS:
        k = role_k_isp_db(kind)
        out[name]["amp_clip_cap"] = v_amp / _lin(k) / full_scale_v
        out[name]["amp_clip_k_isp_db"] = round(k, 3)
    return {"slots": out, "mains_th": mains_th, "k_cal_db": k_cal_db,
            "inputs": {"v_dac_fs": v_dac, "g_amp": g_amp, "v_amp_max": round(v_amp, 3)},
            "findings": findings}


# ---------------------------------------------------------------------------
# The shipped conf block and the record (r2 section 4, E4)
# ---------------------------------------------------------------------------

LSP_MONO = "http://lsp-plug.in/plugins/lv2/limiter_mono"
LSP_STEREO = "http://lsp-plug.in/plugins/lv2/limiter_stereo"
# r2 section 3, all pinned (LSP defaults differ: boost/alr ON, lk/at/rt 5 ms).
# mode 1 = "Herm Wide"; ovs 0 = None (sample peak); dith 0 = None.
# F-607: also pinned, so the gate guard catches a change: enabled (0 =
# bypassed), extsc (external sidechain), scp (sidechain preamp, it shifts
# the effective threshold); stereo only: slink (stereo link, %).
PINNED = {"ovs": 0, "lk": 2.0, "at": 2.0, "rt": 20.0, "mode": 1, "knee": 1.0,
          "boost": 0, "alr": 0, "g_in": 1.0, "g_out": 1.0, "dith": 0,
          "enabled": 1, "extsc": 0, "scp": 1.0}
PINNED_STEREO = {"slink": 100.0}
BACKSTOP_DB = 0.5
# F-348 r2 §4 C5 (AE 2e316366): one builtin delay per speaker channel,
# conv -> delay -> gain -> limiter -> clamp. "Delay (s)" in SECONDS (PW 1.6.2
# plugin_builtin.c), boot 0; GM writes the generation's delays.json at
# open_gate. Feedback/Feedforward pinned 0 (else a comb filter), guard-checked.
MAX_DELAY_S = 0.05
DELAY_PINNED = {"Feedback": 0.0, "Feedforward": 0.0}
DELAY_BOOT = {"Delay (s)": 0.0, **DELAY_PINNED}
# instance -> (plugin, the slots it limits, its ports per slot)
INSTANCES = {
    "limiter_mains": (LSP_STEREO, ("combined_left_hp.wav", "combined_right_hp.wav"),
                      (("in_l", "out_l"), ("in_r", "out_r"))),
    "limiter_sub1": (LSP_MONO, ("combined_sub1_lp.wav",), (("in", "out"),)),
    "limiter_sub2": (LSP_MONO, ("combined_sub2_lp.wav",), (("in", "out"),)),
}


def pinned(plugin: str) -> dict:
    """The pinned controls of one instance (PINNED, plus slink if stereo)."""
    return {**PINNED, **(PINNED_STEREO if plugin == LSP_STEREO else {})}
BEGIN = "# BEGIN limiter_ceilings (generated: python3 src/room-correction/limiter_ceilings.py --write; do not edit)"
END = "# END limiter_ceilings"


def _fmt(x: float) -> str:
    return f"{x:.6g}"


def instance_th(result: dict) -> dict[str, float]:
    s = result["slots"]
    return {"limiter_mains": result["mains_th"],
            "limiter_sub1": s["combined_sub1_lp.wav"]["mult"],
            "limiter_sub2": s["combined_sub2_lp.wav"]["mult"]}


def backstop(result: dict) -> dict[str, float]:
    """clamp_<node> limit per slot: the slot's limiter threshold + 0.5 dB."""
    th = instance_th(result)
    out = {}
    for inst, (_, slots, _) in INSTANCES.items():
        for name in slots:
            out[result["slots"][name]["node"]] = float(_fmt(th[inst])) * _lin(BACKSTOP_DB)
    return out


def render_conf_block(result: dict, indent: str = " " * 16) -> str:
    th = instance_th(result)
    lines = [BEGIN]
    for inst, (plugin, slots, _) in INSTANCES.items():
        ctl = " ".join(f'"{k}" = {_fmt(v)}' for k, v in {"th": th[inst], **pinned(plugin)}.items())
        dbfs = round(_db(float(_fmt(th[inst]))), 2)
        lines += [f"# {inst}: th {dbfs} dBFS ({', '.join(result['slots'][n]['limit'] for n in slots)})",
                  "{", "    type    = lv2", f"    name    = {inst}", f'    plugin  = "{plugin}"',
                  f"    control = {{ {ctl} }}", "}"]
    for _, _, _, node in SLOTS:
        ctl = " ".join(f'"{k}" = {_fmt(v)}' for k, v in DELAY_BOOT.items())
        lines += [f"# delay_{node}: the generation's delays.json, written by GM at open_gate (boot 0 s)",
                  "{", "    type    = builtin", f"    name    = delay_{node}", "    label   = delay",
                  f'    config  = {{ "max-delay" = {_fmt(MAX_DELAY_S)} }}',
                  f"    control = {{ {ctl} }}", "}"]
    for node, lim in backstop(result).items():
        lines += [f"# backstop clamp_{node}: limiter th + {BACKSTOP_DB} dB; it should never act",
                  "{", "    type    = builtin", f"    name    = clamp_{node}", "    label   = clamp",
                  f'    control = {{ "Min" = -{_fmt(lim)} "Max" = {_fmt(lim)} }}', "}"]
    lines.append(END)
    return "\n".join(indent + l if l else l for l in lines)


def record(result: dict, profile_name: str) -> dict:
    """The limiter record of one profile + FIR set: a generation's limiter.json
    (F-348, written at publish) and the base of the shipped record."""
    th = instance_th(result)
    return {
        "version": 1,
        "profile": profile_name,
        "k_cal_db": result["k_cal_db"],
        "inputs": result["inputs"],
        "instances": {inst: {"plugin": plugin, "th": float(_fmt(th[inst])), **pinned(plugin)}
                      for inst, (plugin, _, _) in INSTANCES.items()},
        "backstop": {f"clamp_{n}": float(_fmt(v)) for n, v in backstop(result).items()},
        "fir_sha256": {n: e["fir_sha256"] for n, e in result["slots"].items()},
        "slots": {n: {**{k: e[k] for k in ("node", "speaker", "dbfs", "limit", "k_isp_db", "f_max_hz")},
                      **{k: e[k] for k in ("override_dbfs", "override_clamped") if k in e}}
                  for n, e in result["slots"].items()},
    }


# F-348 add-3: the cap source GM applies at open_gate (the ONE selector).
# "amp_chain" (option B, the default): each channel's amp_clip_cap;
# "shipped_speakers" (option A): today's speakers' ceilings. Reversible by
# changing this value and rebuilding; no code change.
CAP_SOURCE = "amp_chain"
CAP_SOURCES = ("amp_chain", "shipped_speakers")


def boot_th(result: dict) -> float:
    """F-348 r2 §4 C3 (AE): every limiter boots at the LOWEST shipped ceiling
    (today the mains, -33.85 dBFS); GM writes the loaded generation's th at
    open_gate."""
    return min(float(_fmt(v)) for v in instance_th(result).values())


def boot_result_for_conf(result: dict) -> dict:
    """``result`` with every slot at the boot th, so the conf block and the
    shipped record boot every limiter (and clamp) at the lowest ceiling."""
    th = boot_th(result)
    slots = {n: {**e, "mult": th} for n, e in result["slots"].items()}
    return {**result, "slots": slots, "mains_th": th}


def shipped_record(result: dict, profile_name: str, cap_source: str = CAP_SOURCE) -> dict:
    """The root-owned record GM gets (configs/pipewire/limiter-record.json):
    the boot settings (instances/backstop at the boot th), the shipped FIR
    set (fir_sha256, slots), and per speaker channel the two caps plus the
    selector (F-348 add-3)."""
    if cap_source not in CAP_SOURCES:
        raise ValueError(f"cap_source {cap_source!r} not in {CAP_SOURCES}")
    rec = record(boot_result_for_conf(result), profile_name)
    rec["version"] = 2
    rec["slots"] = record(result, profile_name)["slots"]   # the shipped FIRs' own facts
    th = instance_th(result)
    inst_of = {n: inst for inst, (_, slots, _) in INSTANCES.items() for n in slots}
    rec["caps"] = {
        e["node"]: {"amp_clip_cap": float(_fmt(e["amp_clip_cap"])),
                    "amp_clip_k_isp_db": e["amp_clip_k_isp_db"],
                    "shipped_ceiling": float(_fmt(th[inst_of[n]]))}
        for n, e in result["slots"].items()}
    rec["cap_source"] = cap_source
    rec["delays"] = {f"delay_{node}": {"max_delay_s": MAX_DELAY_S, **DELAY_BOOT}
                     for _, _, _, node in SLOTS}
    return rec


# The boot venue's profile and its committed FIR set (Q1 final, CM 2026-11-29).
BOOT_PROFILE = "2way-200hz-markaudio-ultimax"
BOOT_FIR_DIR = "configs/coeffs/markaudio-ultimax-200hz"
CONF = "configs/pipewire/30-filter-chain-convolver.conf"
RECORD = "configs/pipewire/limiter-record.json"
# A byte-identical copy inside the GM crate for its unit tests: the GM Nix
# derivation's source is src/graph-manager only, so the tests cannot read
# configs/. Written and checked with the shipped record (--write/--check).
GM_RECORD_COPY = "src/graph-manager/tests/fixtures/limiter-record.json"


HW_AMP = "amp-mcgrey-pa4504.yml"
HW_DAC = "dac-behringer-ada8200.yml"


def hardware(hw_dir: Path) -> tuple[dict, dict]:
    """The amp and DAC ``specs`` from a configs/hardware dir (the files the
    shipped ceilings use)."""
    import yaml
    amp = yaml.safe_load((Path(hw_dir) / HW_AMP).read_text())["specs"]
    dac = yaml.safe_load((Path(hw_dir) / HW_DAC).read_text())["specs"]
    return amp, dac


def profile_record(profile_name: str, profile: dict, identities: dict, hw_dir: Path,
                   firs: dict[str, str]) -> dict:
    """F-348 r2 §3 C1: a generation's limiter.json, computed by THE function
    from the profile's identities, the hardware and the generation's FIRs."""
    amp, dac = hardware(hw_dir)
    return record(compute_ceilings(profile, identities, amp, dac, firs), profile_name)


def boot_result(root: Path, fir_dir: Path | None = None) -> dict:
    from config_generator import load_profile_with_identities
    profile, identities = load_profile_with_identities(
        BOOT_PROFILE, profiles_dir=str(root / "configs/speakers/profiles"),
        identities_dir=str(root / "configs/speakers/identities"))
    amp, dac = hardware(root / "configs/hardware")
    fir_dir = fir_dir or root / BOOT_FIR_DIR
    firs = {n: str(fir_dir / n) for n, *_ in SLOTS} if fir_dir.is_dir() else None
    return compute_ceilings(profile, identities, amp, dac, firs)


def splice(conf_text: str, block: str) -> str:
    i, j = conf_text.index(BEGIN), conf_text.index(END)
    start = conf_text.rfind("\n", 0, i) + 1
    return conf_text[:start] + block + conf_text[j + len(END):]


def main(argv=None) -> int:
    import argparse
    import json
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", default=str(Path(__file__).resolve().parents[2]))
    ap.add_argument("--conf", help="the conf to splice (default: the shipped one)")
    ap.add_argument("--record", help="the record to write (default: the shipped one)")
    ap.add_argument("--fir-dir", help="the FIR set the th is computed from (default: the boot venue's)")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--write", action="store_true", help="rewrite the conf block and the record")
    g.add_argument("--check", action="store_true", help="exit 1 if they are not current")
    g.add_argument("--fmax-json", metavar="DIR",
                   help="print the 4 speaker slots' f_max of DIR as JSON (a generation's meta)")
    a = ap.parse_args(argv)
    if a.fmax_json:
        d = Path(a.fmax_json)
        out = {}
        for n, *_ in SLOTS:
            v = fir_f_max(str(d / n))
            out[n] = None if v is None else round(v, 1)
        print(json.dumps(out, sort_keys=True))
        return 0
    root = Path(a.root)
    res = boot_result(root, Path(a.fir_dir) if a.fir_dir else None)
    for f in res["findings"]:
        print("FINDING:", f)
    conf_p = Path(a.conf) if a.conf else root / CONF
    rec_p = Path(a.record) if a.record else root / RECORD
    new_conf = splice(conf_p.read_text(), render_conf_block(boot_result_for_conf(res)))
    new_rec = json.dumps(shipped_record(res, BOOT_PROFILE), indent=1, sort_keys=True) + "\n"
    outputs = [(conf_p, new_conf), (rec_p, new_rec)]
    if not a.record:
        outputs.append((root / GM_RECORD_COPY, new_rec))
    if a.write:
        for p, new in outputs:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(new)
        return 0
    stale = [str(p) for p, new in outputs
             if not p.exists() or p.read_text() != new]
    for s in stale:
        print("STALE:", s)
    return 1 if stale else 0


if __name__ == "__main__":
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    raise SystemExit(main())
