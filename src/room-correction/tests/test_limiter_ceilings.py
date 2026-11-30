"""Per-speaker limiter ceilings (AE design r4 6edb243d on r2 5ed405ab).

The function, the shipped conf block and the record must agree; the numbers
are the AE's r4 table where the data files carry the same inputs.
"""

import copy
import math
import os
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import limiter_ceilings as lc  # noqa: E402
from config_generator import load_profile_with_identities  # noqa: E402

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(scope="module")
def boot():
    return lc.boot_result(ROOT)


@pytest.fixture(scope="module")
def inputs():
    p, i = load_profile_with_identities(
        lc.BOOT_PROFILE, profiles_dir=str(ROOT / "configs/speakers/profiles"),
        identities_dir=str(ROOT / "configs/speakers/identities"))
    amp = yaml.safe_load((ROOT / "configs/hardware/amp-mcgrey-pa4504.yml").read_text())["specs"]
    dac = yaml.safe_load((ROOT / "configs/hardware/dac-behringer-ada8200.yml").read_text())["specs"]
    return p, i, amp, dac


def test_mains_match_ae_r4(boot):
    """CHN-50P 7 W / 3.2 ohm: heat-limited, -33.8 dBFS (Mult 0.0203)."""
    for n in ("combined_left_hp.wav", "combined_right_hp.wav"):
        e = boot["slots"][n]
        assert e["limit"] == "heat"
        assert e["dbfs"] == pytest.approx(-33.85, abs=0.01)
        assert e["k_isp_db"] == 3.0          # full band: the cap
    th = lc.instance_th(boot)
    assert th["limiter_left_hp"] == th["limiter_right_hp"] == pytest.approx(0.0203, abs=0.00005)


def test_sub_follows_the_identity_data(boot, inputs):
    """The sub ceiling comes from the identity file (no hard-coded value)."""
    p, i, amp, dac = inputs
    ident = i[p["speakers"]["sub1"]["identity"]]
    e = boot["slots"]["combined_sub1_lp.wav"]
    # F-348 (AE 39e268c3): the role's worst case, K_isp at SUB_ROLE_F_MAX_HZ.
    assert e["k_isp_db"] == round(lc.k_isp_db(lc.SUB_ROLE_F_MAX_HZ), 3) < 0.08
    heat = math.sqrt(ident["max_power_watts"] * 0.8 * ident["impedance_ohm"])
    clip = math.sqrt(450 * 4) / 10 ** (lc.role_k_isp_db("lowpass") / 20)
    want = min(heat, clip) / (4.9 * 42.4 * 10 ** (1 / 20))
    assert e["mult"] == pytest.approx(want, rel=1e-9)
    # Owner rule #99: sub 2 has no speaker of its own: silent, not sub 1's value.
    assert boot["slots"]["combined_sub2_lp.wav"]["limit"] == "no-speaker"
    # AE ruling (b) 2026-11-29: the identity carries the driver's 1200 W, so the
    # sub is amp-limited; with the role K_isp (F-348, AE 39e268c3) at -14.87 dBFS.
    assert e["limit"] == "amp" and e["dbfs"] == pytest.approx(-14.873, abs=0.005)


def test_sub_amp_limited_at_1200_w_is_ae_value(inputs):
    """With r4's 1200 W the sub is amp-limited at -14.8 dBFS (Mult 0.1815)."""
    p, i, amp, dac = inputs
    i = copy.deepcopy(i)
    i[p["speakers"]["sub1"]["identity"]]["max_power_watts"] = 1200
    d = ROOT / lc.BOOT_FIR_DIR
    r = lc.compute_ceilings(p, i, amp, dac, {n: str(d / n) for n, *_ in lc.SLOTS})
    e = r["slots"]["combined_sub1_lp.wav"]
    assert e["limit"] == "amp"
    assert e["dbfs"] == pytest.approx(-14.873, abs=0.005)


def test_k_isp_is_the_role_worst_case_with_or_without_firs(inputs):
    """F-348 (AE 39e268c3): the amp term uses the role's K_isp (mains 3 dB,
    subs at SUB_ROLE_F_MAX_HZ), never the FIR's own f_max."""
    p, i, amp, dac = inputs
    r = lc.compute_ceilings(p, i, amp, dac, None)
    d = ROOT / lc.BOOT_FIR_DIR
    r2 = lc.compute_ceilings(p, i, amp, dac, {n: str(d / n) for n, *_ in lc.SLOTS})
    for res in (r, r2):
        k = {n: e["k_isp_db"] for n, e in res["slots"].items()}
        assert k["combined_left_hp.wav"] == k["combined_right_hp.wav"] == 3.0
        assert k["combined_sub1_lp.wav"] == k["combined_sub2_lp.wav"] == round(lc.k_isp_db(2000.0), 3)
    assert all(e["fir_sha256"] is None for e in r["slots"].values())


def test_mains_each_keep_their_own_ceiling(inputs):
    """F-627 (owner per-pair rule): one mono limiter per main, each at its
    OWN speaker + amp value; a weaker right never lowers the left."""
    p, i, amp, dac = inputs
    p = copy.deepcopy(p)
    i = copy.deepcopy(i)
    i["weaker"] = dict(i[p["speakers"]["sat_right"]["identity"]], max_power_watts=3)
    p["speakers"]["sat_right"]["identity"] = "weaker"
    r = lc.compute_ceilings(p, i, amp, dac, None)
    th = lc.instance_th(r)
    assert th["limiter_right_hp"] == r["slots"]["combined_right_hp.wav"]["mult"]
    assert th["limiter_left_hp"] == r["slots"]["combined_left_hp.wav"]["mult"]
    assert th["limiter_right_hp"] < th["limiter_left_hp"]
    assert sorted(lc.INSTANCES) == sorted(th) == [
        "limiter_left_hp", "limiter_right_hp", "limiter_sub1_lp", "limiter_sub2_lp"]


def test_record_pins_r2_parameters_and_fir_shas(boot):
    rec = lc.record(boot, lc.BOOT_PROFILE)
    for inst in ("limiter_left_hp", "limiter_right_hp", "limiter_sub1_lp", "limiter_sub2_lp"):
        r = rec["instances"][inst]
        assert r["plugin"].endswith("/limiter_mono") and "slink" not in r
        assert {k: r[k] for k in lc.PINNED} == {
            "ovs": 0, "lk": 2.0, "at": 2.0, "rt": 20.0, "mode": 1, "knee": 1.0,
            "boost": 0, "alr": 0, "g_in": 1.0, "g_out": 1.0, "dith": 0,
            "enabled": 1, "extsc": 0, "scp": 1.0}  # F-607
    assert rec["fir_sha256"]["combined_left_hp.wav"] == (
        "ef48666301157cdbd934b51039ab272df4a6a5e57eb84f19a9ae91a6a67b59f6")
    for n, b in rec["backstop"].items():
        assert b > 0 or n == "clamp_sub2_lp"     # sub 2: silent (no speaker)


def test_shipped_conf_and_record_are_current():
    """The committed conf block + limiter-record.json = a fresh computation
    (run `python3 src/room-correction/limiter_ceilings.py --write` after a
    data change)."""
    assert lc.main(["--root", str(ROOT), "--check"]) == 0


def test_local_demo_splice_from_its_own_firs(tmp_path, capsys):
    """Arch (local-demo parity): local-demo.sh splices the block into its
    installed conf from local-demo's own (dirac) coefficients and writes
    the record GM gets."""
    import json
    import shutil
    fir = tmp_path / "current"
    fir.mkdir()
    for n, *_ in lc.SLOTS:
        shutil.copy(ROOT / "configs/coeffs/dirac.wav", fir / n)
    conf = tmp_path / "30-convolver.conf"
    conf.write_text((ROOT / "configs/local-demo/convolver.conf").read_text())
    rec = tmp_path / "limiter-record.json"
    assert lc.main(["--root", str(ROOT), "--write", "--conf", str(conf),
                    "--record", str(rec), "--fir-dir", str(fir)]) == 0
    text = conf.read_text()
    for inst in ("limiter_left_hp", "limiter_right_hp", "limiter_sub1_lp", "limiter_sub2_lp"):
        assert f"name    = {inst}" in text
    assert "limiter_mains" not in text
    r = json.loads(rec.read_text())
    # F-348 (AE 39e268c3): the role's K_isp, whatever the FIR (dirac = full
    # band here, f_max 24 kHz): mains the 3 dB cap, subs at 2 kHz.
    k = {n: s["k_isp_db"] for n, s in r["slots"].items()}
    assert k["combined_left_hp.wav"] == 3.0
    assert k["combined_sub1_lp.wav"] == round(lc.k_isp_db(lc.SUB_ROLE_F_MAX_HZ), 3)
    assert r["slots"]["combined_sub1_lp.wav"]["dbfs"] == pytest.approx(-14.87, abs=0.01)
    assert lc.main(["--fmax-json", str(fir)]) == 0
    fmax = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert fmax == {n: 24000.0 for n, *_ in lc.SLOTS}


# -- F-348 (r2 §4 C3, add-3): boot th, caps, cap_source -----------------------

def test_caps_per_channel_and_selector(boot):
    rec = lc.shipped_record(boot, lc.BOOT_PROFILE)
    assert rec["cap_source"] == "amp_chain"
    caps = rec["caps"]
    assert set(caps) == {"left_hp", "right_hp", "sub1_lp", "sub2_lp"}
    for node in ("left_hp", "right_hp"):
        assert caps[node]["amp_clip_k_isp_db"] == 3.0       # mains: the 3 dB cap
        assert caps[node]["shipped_ceiling"] == pytest.approx(lc._lin(-33.85), rel=1e-3)
        assert caps[node]["amp_clip_cap"] > caps[node]["shipped_ceiling"]
    for node in ("sub1_lp", "sub2_lp"):
        assert caps[node]["amp_clip_k_isp_db"] == round(lc.k_isp_db(lc.SUB_ROLE_F_MAX_HZ), 3)
    # Sub 1 is amp-clip limited with the SAME role K_isp: the cap equals it,
    # so neither cap source refuses the shipped profile. Sub 2 is silent.
    assert caps["sub1_lp"]["amp_clip_cap"] == caps["sub1_lp"]["shipped_ceiling"]
    assert caps["sub2_lp"]["shipped_ceiling"] == lc.LSP_TH_MIN


def test_amp_clip_cap_is_speaker_independent(inputs):
    p, i, amp, dac = inputs
    loud = {k: {**v, "max_power_watts": 10_000} for k, v in i.items()}
    a = lc.compute_ceilings(p, i, amp, dac, None)
    b = lc.compute_ceilings(p, loud, amp, dac, None)
    for n in a["slots"]:
        assert a["slots"][n]["amp_clip_cap"] == b["slots"][n]["amp_clip_cap"]


def test_cap_source_selector_is_checked(boot):
    assert lc.shipped_record(boot, lc.BOOT_PROFILE, "shipped_speakers")["cap_source"] == "shipped_speakers"
    with pytest.raises(ValueError):
        lc.shipped_record(boot, lc.BOOT_PROFILE, "speaker")


# -- D-031 exception (AE, team-lead first form) --------------------------------

def test_d031_exempt_needs_an_explicit_rationale():
    from config_generator import d031_exempt
    assert d031_exempt({"mandatory_hpf_hz": None, "d031_exception": "owner directive: sealed"})
    assert not d031_exempt({"mandatory_hpf_hz": None})
    assert not d031_exempt({"mandatory_hpf_hz": None, "d031_exception": "  "})
    assert not d031_exempt({"mandatory_hpf_hz": None, "d031_exception": 1})
    assert not d031_exempt({"mandatory_hpf_hz": 20, "d031_exception": "x"})   # has an HPF
    shipped = yaml.safe_load((ROOT / "configs/speakers/identities/"
                              "dayton-ultimax-umii18-22-sealed-120l.yml").read_text())
    assert d031_exempt(shipped)


# -- Owner rule (#99): own speaker + amp only; unknown = silent -----------------

def test_shipped_record_boots_every_limiter_at_its_own_value(boot):
    """Each limiter + clamp at its OWN speaker + amp value: mains CHN-50P /
    PA4504 -33.85, sub 1 UMII18-22 / PA4504 -14.87; sub 2 has no speaker in
    the boot profile, so it is silent (clamp 0)."""
    rec = lc.shipped_record(boot, lc.BOOT_PROFILE)
    th = {i: r["th"] for i, r in rec["instances"].items()}
    assert th["limiter_left_hp"] == th["limiter_right_hp"] == 0.0203031
    assert th["limiter_sub1_lp"] == 0.180444
    assert th["limiter_sub2_lp"] == lc.LSP_TH_MIN
    b = rec["backstop"]
    assert b["clamp_left_hp"] == b["clamp_right_hp"] == 0.0215061
    assert b["clamp_sub1_lp"] == 0.191136
    assert b["clamp_sub2_lp"] == 0.0
    assert rec["slots"]["combined_sub2_lp.wav"]["limit"] == "no-speaker"
    assert any("No speaker on sub2_lp: this output stays silent." == f for f in boot["findings"])


def test_conf_block_equals_the_record(boot):
    block = lc.render_conf_block(boot)
    rec = lc.shipped_record(boot, lc.BOOT_PROFILE)
    for inst, r in rec["instances"].items():
        assert f'name    = {inst}' in block and f'"th" = {lc._fmt(r["th"])} ' in block
    assert '"Min" = -0 "Max" = 0' in block          # the silent sub 2 clamp


def test_no_power_data_is_silent_with_a_warning(inputs):
    """Owner: "The only safe value for an unknown speaker is negative
    infinity." No borrowed, floored or amp-limit value."""
    p, i, amp, dac = inputs
    i = copy.deepcopy(i)
    i[p["speakers"]["sat_left"]["identity"]].pop("max_power_watts", None)
    r = lc.compute_ceilings(p, i, amp, dac, None)
    e = r["slots"]["combined_left_hp.wav"]
    assert e["limit"] == "no-data" and e["mult"] == lc.LSP_TH_MIN
    assert lc.backstop(r)["left_hp"] == 0.0
    assert ("No power data for sat_left: this speaker stays silent until you set its "
            "limiter or enter its power data.") in r["findings"]
    assert r["slots"]["combined_sub1_lp.wav"]["limit"] == "amp"     # the others keep their own


def test_nothing_parsable_means_everything_silent(inputs):
    p, i, amp, dac = inputs
    i = {k: {"impedance_ohm": 4} for k in i}
    r = lc.compute_ceilings(p, i, amp, dac, None)
    assert all(e["limit"] in lc.SILENT for e in r["slots"].values())
    assert set(lc.backstop(r).values()) == {0.0}


# ---------------------------------------------------------------------------
# D-123 (owner): the owner sets a slot's limiter, capped at the amp limit
# ---------------------------------------------------------------------------

def _with_override(inputs, channel, dbfs):
    p, i, amp, dac = inputs
    p = copy.deepcopy(p)
    for spk in p["speakers"].values():
        if spk.get("channel") == channel:
            spk[lc.OVERRIDE_KEY] = dbfs
    return p, i, amp, dac


def test_user_set_wins_over_data(inputs):
    """team-lead: the owner's value wins; the data value is kept for display."""
    p, i, amp, dac = _with_override(inputs, 0, -20.0)
    r = lc.compute_ceilings(p, i, amp, dac, None)
    e = r["slots"]["combined_left_hp.wav"]
    assert e["limit"] == lc.LIMIT_USER_SET == "user-set" and e["dbfs"] == -20.0
    assert e["override_dbfs"] == -20.0 and e["override_clamped"] is False
    assert e["data_dbfs"] is not None and e["data_dbfs"] != -20.0
    # F-627: the left limiter takes the owner's value; the right keeps its own.
    th = lc.instance_th(r)
    assert th["limiter_left_hp"] == e["mult"]
    assert th["limiter_right_hp"] == r["slots"]["combined_right_hp.wav"]["mult"] != e["mult"]


def test_user_set_above_the_cap_is_capped(inputs):
    p, i, amp, dac = _with_override(inputs, 2, 0.0)
    r = lc.compute_ceilings(p, i, amp, dac, None)
    e = r["slots"]["combined_sub1_lp.wav"]
    assert e["limit"] == lc.LIMIT_USER_SET and e["override_clamped"] is True
    assert e["mult"] == pytest.approx(e["amp_clip_cap"], rel=1e-12)
    for x in r["slots"].values():                    # never above any cap
        assert x["mult"] <= x["amp_clip_cap"] * (1 + 1e-12)


def test_user_set_unmutes_a_no_data_slot(inputs):
    """A no-data slot is silent until the owner sets its limiter (D-123)."""
    p, i, amp, dac = _with_override(inputs, 0, -25.0)
    i = copy.deepcopy(i)
    i[p["speakers"]["sat_left"]["identity"]].pop("max_power_watts", None)
    r = lc.compute_ceilings(p, i, amp, dac, None)
    e = r["slots"]["combined_left_hp.wav"]
    assert e["limit"] == lc.LIMIT_USER_SET and e["dbfs"] == -25.0
    assert e["data_dbfs"] is None
    assert lc.backstop(r)["left_hp"] > 0.0
    assert not any("sat_left" in f for f in r["findings"])


@pytest.mark.parametrize("bad", [3.0, "loud", float("nan"), float("inf")])
def test_unusable_user_value_is_refused(inputs, bad):
    p, i, amp, dac = _with_override(inputs, 0, bad)
    with pytest.raises(ValueError):
        lc.compute_ceilings(p, i, amp, dac, None)


def test_record_carries_the_user_value(inputs):
    p, i, amp, dac = _with_override(inputs, 1, -22.0)
    rec = lc.record(lc.compute_ceilings(p, i, amp, dac, None), "x")
    s = rec["slots"]["combined_right_hp.wav"]
    assert s["limit"] == lc.LIMIT_USER_SET
    assert s["override_dbfs"] == -22.0 and s["override_clamped"] is False
    assert "override_dbfs" not in rec["slots"]["combined_left_hp.wav"]
