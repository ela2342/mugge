"""F-638 (AE): local-demo's seed gives every silent slot the shipped zero.wav.

A seed slot whose boot-profile slot has no speaker or no power data
(limiter_ceilings SILENT) is the all-zero configs/coeffs/zero.wav; every
other slot is not (it keeps generate-dirac.py's passthrough). Owner: "The
only safe value for an unknown speaker is negative infinity."
"""

import importlib.util
import shutil
import sys
from pathlib import Path

import numpy as np
import soundfile as sf
import yaml

ROOT = Path(__file__).resolve().parents[3]
SLOTS = ["combined_left_hp.wav", "combined_right_hp.wav",
         "combined_sub1_lp.wav", "combined_sub2_lp.wav"]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


seed = _load("local_demo_seed_silent", ROOT / "scripts" / "local-demo-seed-silent.py")
dirac = _load("generate_dirac", ROOT / "scripts" / "generate-dirac.py")
sys.path.insert(0, str(ROOT / "src" / "room-correction"))
import limiter_ceilings as lc  # noqa: E402


def _seed_dir(tmp_path):
    g1 = tmp_path / "g1"
    g1.mkdir()
    for name in SLOTS + ["dirac.wav"]:
        dirac.write_dirac_wav(g1 / name)
    return g1


def _is_zero(path):
    data, _ = sf.read(str(path), dtype="float64")
    return not np.any(data)


def _expected_silent(root):
    res = lc.boot_result(root, fir_dir=root / ".none")
    return {n for n, e in res["slots"].items() if e["limit"] in lc.SILENT}


def test_the_shipped_boot_profile_silences_only_its_empty_slot(tmp_path):
    """The boot profile has no speaker on sub 2: sub 2 = zero.wav, the rest
    keep their passthrough."""
    g1 = _seed_dir(tmp_path)
    assert seed.zero_silent_slots(g1) == ["combined_sub2_lp.wav"]
    assert _expected_silent(ROOT) == {"combined_sub2_lp.wav"}
    assert (g1 / "combined_sub2_lp.wav").read_bytes() == seed.ZERO.read_bytes()
    for name in SLOTS:
        assert _is_zero(g1 / name) == (name == "combined_sub2_lp.wav"), name


def test_a_speaker_without_power_data_is_silenced_too(tmp_path):
    """Derived from the profile (AE), not hard-wired: drop the mains
    identity's power data and the mains become zero.wav as well."""
    root = tmp_path / "root"
    shutil.copytree(ROOT / "configs" / "speakers", root / "configs" / "speakers")
    shutil.copytree(ROOT / "configs" / "hardware", root / "configs" / "hardware")
    # In CI the source tree is the read-only Nix store: copytree keeps the
    # modes, so make the copy writable before editing it.
    for p in [root, *root.rglob("*")]:
        p.chmod(p.stat().st_mode | 0o200)
    prof = yaml.safe_load((root / "configs/speakers/profiles" / f"{lc.BOOT_PROFILE}.yml").read_text())
    ident_name = prof["speakers"][next(k for k, s in prof["speakers"].items()
                                       if s.get("channel") == 0)]["identity"]
    ident_path = root / "configs/speakers/identities" / f"{ident_name}.yml"
    ident = yaml.safe_load(ident_path.read_text())
    ident.pop("max_power_watts", None)
    ident_path.write_text(yaml.safe_dump(ident))
    g1 = _seed_dir(tmp_path)
    zeroed = set(seed.zero_silent_slots(g1, root=root))
    assert zeroed == _expected_silent(root)
    assert {"combined_left_hp.wav", "combined_sub2_lp.wav"} <= zeroed
    for name in SLOTS:
        assert _is_zero(g1 / name) == (name in zeroed), name


def test_the_zero_file_is_a_valid_all_zero_filter():
    data, sr = sf.read(str(seed.ZERO), dtype="float64")
    assert sr == 48000 and len(data) == 16384 and not np.any(data)
