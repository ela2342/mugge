"""F-581: the coefficient store, the deploy validator and the loaded-conf graph.

Architect 7c602b64 + 627ba451 (no root service), AE fbbbd4ba (thresholds,
D4 seed), the minimal boundary's one symlink test (38a945b8 B5, kept).
"""

import hashlib
import os
import pathlib
import re
import shutil
from unittest.mock import patch

import numpy as np
import pytest
import soundfile as sf
from starlette.testclient import TestClient

from app import filter_routes
from app.graph_routes import _parse_module_args, loaded_convolver_args, _read_spa_topology
from app.main import app
from room_correction import coeffs_store as cs
from config_generator import load_profile_with_identities

REPO = pathlib.Path(__file__).resolve().parents[4]
REVIEWED = REPO / "configs" / "coeffs" / "markaudio-ultimax-200hz"
SHIPPED = REPO / "configs" / "coeffs"
PROFILE = "2way-200hz-markaudio-ultimax"
CONF = REPO / "configs" / "pipewire" / "30-filter-chain-convolver.conf"

# AE fbbbd4ba D4: the reviewed set by sha (sub2 = zero.wav), HP/IEM dirac.
AE_SHAS = {
    "combined_left_hp.wav": "ef48666301157cdbd934b51039ab272df4a6a5e57eb84f19a9ae91a6a67b59f6",
    "combined_right_hp.wav": "ef48666301157cdbd934b51039ab272df4a6a5e57eb84f19a9ae91a6a67b59f6",
    "combined_sub1_lp.wav": "c07df63ecbf82230501fcd26cc2f8f7b589945feed13dd7f0c05c64a203880f1",
    "combined_sub2_lp.wav": "97b9d9db69ae3abc524a3f87206b9a4c8d40a239ff30a98e4ebdcaf462e40c56",
    "dirac.wav": "ba66409c683b6ff98cdd7464100cae1c87aba2ae29a4ade2ba093aa3bc7a65e5",
}


def sha(p):
    return hashlib.sha256(pathlib.Path(p).read_bytes()).hexdigest()


@pytest.fixture()
def slots():
    p, i = load_profile_with_identities(
        PROFILE, profiles_dir=str(REPO / "configs/speakers/profiles"),
        identities_dir=str(REPO / "configs/speakers/identities"))
    return cs.plan(p, i)


def reviewed_files():
    return {n: str(REVIEWED / n) for n, _, _ in cs.SLOTS}


def write_wav(path, data, sr=cs.RATE, subtype="FLOAT"):
    sf.write(str(path), data, sr, subtype=subtype)
    return str(path)


# ---------------------------------------------------------------------------
# Validator (AE fbbbd4ba)
# ---------------------------------------------------------------------------

class TestValidator:
    def test_committed_shas_are_the_ae_set(self):
        for name, want in AE_SHAS.items():
            src = SHIPPED / name if name == "dirac.wav" else REVIEWED / name
            assert sha(src) == want, name

    def test_plan_maps_the_boot_profile(self, slots):
        assert slots["combined_left_hp.wav"]["kind"] == "highpass"
        assert slots["combined_left_hp.wav"]["f_hpf"] == 80
        assert slots["combined_sub1_lp.wav"]["kind"] == "lowpass"
        assert slots["combined_sub2_lp.wav"]["kind"] == "muted"

    def test_reviewed_set_passes(self, slots):
        ok, findings = cs.validate_set(reviewed_files(), slots)
        assert ok, cs.refusal_text(findings)

    @pytest.mark.parametrize("name", ["combined_left_hp.wav", "combined_right_hp.wav",
                                      "combined_sub1_lp.wav"])
    def test_dirac_on_a_speaker_fails(self, slots, name):
        files = reviewed_files()
        files[name] = str(SHIPPED / "dirac.wav")
        ok, findings = cs.validate_set(files, slots)
        assert not ok
        assert name in cs.refusal_text(findings)

    def test_sub_filter_above_the_role_f_max_fails_s5(self, slots, tmp_path):
        """F-348 (AE 2e316366): a sub FIR passing anything above 2 kHz (> -60
        dB) is refused, even when S1-S3 pass; the reviewed sub passes."""
        data, _ = sf.read(str(REVIEWED / "combined_sub1_lp.wav"), dtype="float64")
        leak = data.copy()
        leak[1] += 10 ** (-50 / 20)     # a flat -50 dB floor up to 24 kHz
        p = tmp_path / "leaky_sub.wav"
        write_wav(p, leak.astype("float32"))
        files = reviewed_files()
        files["combined_sub1_lp.wav"] = str(p)
        ok, findings = cs.validate_set(files, slots)
        s5 = [f for f in findings if f["check"] == "S5"]
        assert not ok and s5 and not s5[0]["pass"], findings
        assert all(f["pass"] for f in findings if f["check"] in ("S1", "S2", "S3"))
        ok, findings = cs.validate_set(reviewed_files(), slots)
        assert [f["pass"] for f in findings if f["check"] == "S5"] == [True]

    def test_hp_file_on_sub_slot_fails(self, slots):
        files = reviewed_files()
        files["combined_sub1_lp.wav"] = str(REVIEWED / "combined_left_hp.wav")
        ok, findings = cs.validate_set(files, slots)
        assert not ok
        assert any(f["check"].startswith("S") and not f["pass"] for f in findings)

    def test_d009_boost_fails(self, slots, tmp_path):
        data, _ = sf.read(str(REVIEWED / "combined_left_hp.wav"), dtype="float32")
        files = reviewed_files()
        files["combined_left_hp.wav"] = write_wav(tmp_path / "boost.wav", data * 1.2)
        ok, findings = cs.validate_set(files, slots)
        assert not ok
        assert any(f["check"] == "D-009" and not f["pass"] for f in findings)

    @pytest.mark.parametrize("kind", ["taps", "rate", "stereo", "nan", "pcm16"])
    def test_format_refusals(self, slots, tmp_path, kind):
        data, _ = sf.read(str(REVIEWED / "combined_left_hp.wav"), dtype="float32")
        p = tmp_path / f"{kind}.wav"
        if kind == "taps":
            write_wav(p, data[:8192])
        elif kind == "rate":
            write_wav(p, data, sr=44100)
        elif kind == "stereo":
            write_wav(p, np.stack([data, data], axis=1))
        elif kind == "nan":
            bad = data.copy()
            bad[100] = np.nan
            write_wav(p, bad)
        else:
            write_wav(p, data, subtype="PCM_16")
        files = reviewed_files()
        files["combined_left_hp.wav"] = str(p)
        ok, findings = cs.validate_set(files, slots)
        assert not ok
        assert any(f["check"] == "format" and not f["pass"] for f in findings)

    def test_zero_on_a_speaker_fails_and_sound_on_muted_fails(self, slots):
        files = reviewed_files()
        files["combined_left_hp.wav"] = str(SHIPPED / "zero.wav")
        assert not cs.validate_set(files, slots)[0]
        files = reviewed_files()
        files["combined_sub2_lp.wav"] = str(REVIEWED / "combined_sub1_lp.wav")
        assert not cs.validate_set(files, slots)[0]

    def test_sub_without_protection_hpf_fails_s4(self, slots):
        """AE ruling (b): a sub slot whose identity sets mandatory_hpf_hz
        needs the protection HPF; the reviewed UMII18 file has none."""
        s = dict(slots)
        s["combined_sub1_lp.wav"] = {**s["combined_sub1_lp.wav"], "f_hpf": 20}
        ok, findings = cs.validate_set(reviewed_files(), s)
        assert not ok
        assert any(f["check"].startswith("S4") and not f["pass"] for f in findings)

    def test_generated_set_with_protection_hpf_passes(self, tmp_path, monkeypatch):
        """The web UI generator's output for a 2-way profile with HPFs set
        passes (M3/S4 = corner at f_hpf)."""
        import json
        monkeypatch.setattr(filter_routes, "DEFAULT_OUTPUT_DIR", str(tmp_path))
        r = filter_routes._run_pipeline(
            filter_routes.FilterGenerateRequest(profile="2way-80hz-sealed"))
        p, i = load_profile_with_identities(
            "2way-80hz-sealed", profiles_dir=str(filter_routes._profiles_dir()),
            identities_dir=str(filter_routes._identities_dir()))
        sl = cs.plan(p, i)
        m = json.loads(pathlib.Path(r["output_dir"], "manifest.json").read_text())
        files = {n: os.path.join(r["output_dir"], m["files"][s["speaker"]]) for n, s in sl.items()}
        ok, findings = cs.validate_set(files, sl)
        assert ok, cs.refusal_text(findings)
        assert any(f["check"] == "S4c" for f in findings)

    def test_profile_that_does_not_fit_is_refused(self):
        with pytest.raises(cs.StoreError):
            cs.plan({"crossover": {"frequency_hz": [100, 1000]}, "speakers": {}}, {})
        with pytest.raises(cs.StoreError):
            cs.plan({"crossover": {"frequency_hz": 80}, "speakers": {
                "x": {"channel": 0, "filter_type": "lowpass", "identity": "i"}}}, {})
        with pytest.raises(cs.StoreError):
            cs.plan({"crossover": {"frequency_hz": 80}, "speakers": {
                "x": {"channel": 5, "filter_type": "highpass", "identity": "i"}}}, {})


# ---------------------------------------------------------------------------
# Store: publish, keep 3, rollback, loaded snapshot
# ---------------------------------------------------------------------------

def full_set():
    f = reviewed_files()
    f["dirac.wav"] = str(SHIPPED / "dirac.wav")
    return f


@pytest.fixture()
def store(tmp_path, monkeypatch):
    base = tmp_path / "coeffs"
    monkeypatch.setenv("MUGGE_COEFFS_DIR", str(base))
    monkeypatch.setenv("MUGGE_COEFFS_LOADED", str(tmp_path / "loaded"))
    return base


class TestStore:
    def test_publish_makes_an_intact_current(self, store):
        gen = cs.publish(full_set(), {"profile": PROFILE})
        assert gen == "g1"
        assert os.readlink(store / "current") == "g1"
        assert cs.check_generation("g1")
        for name, want in AE_SHAS.items():
            assert sha(store / "current" / name) == want

    def test_keeps_three_never_current_or_loaded(self, store, tmp_path):
        cs.publish(full_set(), {})
        (tmp_path / "loaded").write_text("g1\n")      # PipeWire runs g1
        for _ in range(4):
            cs.publish(full_set(), {})
        assert cs.generations() == ["g1", "g3", "g4", "g5"]
        assert cs.current_generation() == "g5"
        assert cs.restart_needed()

    def test_rollback_repoints_current(self, store):
        cs.publish(full_set(), {})
        cs.publish(full_set(), {})
        cs.set_current("g1")
        assert cs.current_generation() == "g1"

    def test_damaged_generation_is_refused(self, store):
        cs.publish(full_set(), {})
        cs.publish(full_set(), {})
        p = store / "g1" / "dirac.wav"
        os.chmod(p, 0o644)
        p.write_bytes(b"x")
        with pytest.raises(cs.StoreError):
            cs.set_current("g1")
        assert cs.current_generation() == "g2"

    def test_symlink_in_place_of_a_wav_is_refused(self, store, tmp_path):
        """Boundary B5 (38a945b8): a planted symlink is refused, nothing copied."""
        evil = tmp_path / "out" / "combined_left_hp.wav"
        evil.parent.mkdir()
        evil.symlink_to(REVIEWED / "combined_left_hp.wav")
        files = full_set()
        files["combined_left_hp.wav"] = str(evil)
        with pytest.raises(OSError):
            cs.publish(files, {})
        assert cs.generations() == []
        assert not (store / "current").exists()
        assert [p.name for p in store.iterdir()] == []

    def test_loaded_marker(self, store, tmp_path):
        cs.publish(full_set(), {})
        assert cs.loaded_generation() is None and not cs.restart_needed()
        (tmp_path / "loaded").write_text("g1\n")
        assert cs.loaded_generation() == "g1" and not cs.restart_needed()


# ---------------------------------------------------------------------------
# Deploy end to end (in process): validate -> g1, no PipeWire conf anywhere
# ---------------------------------------------------------------------------

def make_run(out_base, ts="20261128_220000"):
    run = out_base / PROFILE / ts
    run.mkdir(parents=True)
    names = {"sat_left": "combined_left_hp.wav", "sat_right": "combined_right_hp.wav",
             "sub1": "combined_sub1_lp.wav"}
    files = {}
    for spk, src in names.items():
        fname = f"combined_{spk}_{ts}.wav"
        shutil.copy(REVIEWED / src, run / fname)
        files[spk] = fname
    import json
    (run / "manifest.json").write_text(json.dumps(
        {"profile": PROFILE, "timestamp": ts, "files": files}))
    return run


class TestDeploy:
    def test_deploy_publishes_the_reviewed_bytes_and_writes_no_conf(
            self, store, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        out = tmp_path / "output"
        monkeypatch.setattr(filter_routes, "DEFAULT_OUTPUT_DIR", str(out))
        run = make_run(out)
        res = filter_routes._run_deploy(filter_routes.FilterDeployRequest(output_dir=str(run)))
        assert res["deployed"], res
        assert res["generation"] == "g1"
        for name, want in AE_SHAS.items():
            assert sha(store / "current" / name) == want, name
        assert not list(tmp_path.rglob("*.conf")), "a deploy must never write a PipeWire conf"
        # Limiter guard G2 (Arch d5131c54): meta.json carries the per-channel
        # f_max, equal to the one the shipped conf's th was computed from.
        import json
        rec = json.loads((REPO / "configs/pipewire/limiter-record.json").read_text())
        meta = json.loads((store / "g1" / "meta.json").read_text())
        assert meta["f_max_hz"] == {n: e["f_max_hz"] for n, e in rec["slots"].items()}
        assert not (tmp_path / "home" / ".config").exists()
        assert filter_routes._get_active_map(str(store)) == {
            "sat_left": "combined_sat_left_20261128_220000.wav",
            "sat_right": "combined_sat_right_20261128_220000.wav",
            "sub1": "combined_sub1_20261128_220000.wav"}

    def test_deploy_refuses_a_dirac_main(self, store, tmp_path, monkeypatch):
        out = tmp_path / "output"
        monkeypatch.setattr(filter_routes, "DEFAULT_OUTPUT_DIR", str(out))
        run = make_run(out)
        dst = run / "combined_sat_left_20261128_220000.wav"
        dst.unlink()
        shutil.copy(SHIPPED / "dirac.wav", dst)
        res = filter_routes._run_deploy(filter_routes.FilterDeployRequest(output_dir=str(run)))
        assert not res["deployed"]
        assert res["reason"] == "validation_failed"
        assert "combined_left_hp.wav M1" in res["detail"]
        assert cs.generations() == []

    def test_endpoint_closes_the_gate_first_and_refuses_if_it_cannot(
            self, store, tmp_path, monkeypatch):
        from app.gain_guard import MuteResult
        out = tmp_path / "output"
        monkeypatch.setattr(filter_routes, "DEFAULT_OUTPUT_DIR", str(out))
        run = make_run(out)
        client = TestClient(app)
        with patch("app.filter_routes.gain_guard.mute_all",
                   return_value=MuteResult(ok=False, error="close_gate_failed")):
            r = client.post("/api/v1/filters/deploy", json={"output_dir": str(run)})
        assert r.status_code == 409 and r.json()["error"] == "gate_not_closed"
        assert cs.generations() == []
        with patch("app.filter_routes.gain_guard.mute_all",
                   return_value=MuteResult(ok=True)) as m:
            r = client.post("/api/v1/filters/deploy", json={"output_dir": str(run)})
        assert r.status_code == 200, r.json()
        assert r.json()["generation"] == "g1" and r.json()["gate"] == "closed"
        assert r.json()["reload_warning"].startswith("Amps off?")
        m.assert_awaited_once()

    def test_active_reports_restart_needed(self, store, tmp_path, monkeypatch):
        cs.publish(full_set(), {})
        (tmp_path / "loaded").write_text("g1\n")
        cs.publish(full_set(), {})
        r = TestClient(app).get("/api/v1/filters/active").json()
        assert r["generation"] == "g2" and r["loaded_generation"] == "g1"
        assert r["restart_needed"] and r["message"] == "Filters changed, restart needed."

    def test_rollback_by_run_timestamp(self, store, tmp_path, monkeypatch):
        out = tmp_path / "output"
        monkeypatch.setattr(filter_routes, "DEFAULT_OUTPUT_DIR", str(out))
        r1 = make_run(out, "20261128_220000")
        r2 = make_run(out, "20261128_220100")
        for r in (r1, r2):
            assert filter_routes._run_deploy(
                filter_routes.FilterDeployRequest(output_dir=str(r)))["deployed"]
        res = filter_routes._run_rollback(
            filter_routes.RollbackRequest(version_timestamp="20261128_220000"))
        assert res["rolled_back"] and res["generation"] == "g1"
        assert cs.current_generation() == "g1"


# ---------------------------------------------------------------------------
# D5: the graph view parses the LOADED conf (pw-dump module args)
# ---------------------------------------------------------------------------

def module_args_text():
    """The args object of the shipped conf, as PipeWire reports it."""
    text = CONF.read_text()
    i = text.index("args", text.index("libpipewire-module-filter-chain"))
    start = text.index("{", i)
    depth = 0
    for j in range(start, len(text)):
        depth += {"{": 1, "}": -1}.get(text[j], 0)
        if depth == 0:
            return text[start:j + 1]
    raise AssertionError("unbalanced conf")


class TestGraphFromLoadedConf:
    def pw_data(self):
        return [
            {"id": 3, "type": "PipeWire:Interface:Module",
             "info": {"name": "libpipewire-module-rt", "args": "{ nice.level = -11 }"}},
            {"id": 31, "type": "PipeWire:Interface:Module",
             "info": {"name": "libpipewire-module-filter-chain", "args": module_args_text()}},
        ]

    def test_finds_the_convolver_module(self):
        assert loaded_convolver_args(self.pw_data()).startswith("{")
        assert loaded_convolver_args(self.pw_data()[:1]) is None

    def test_topology_has_the_loaded_filenames(self):
        topo = _read_spa_topology(self.pw_data())
        conv = [n for n in topo["nodes"] if n.get("label") == "convolver"]
        assert len(conv) == 8
        files = [n["config"]["filename"] for n in conv]
        assert all(f.startswith("/var/lib/mugge/coeffs/current/") for f in files), files

    def test_no_module_means_no_topology(self):
        assert _read_spa_topology([]) is None

    def test_conf_names_only_point_at_current(self):
        names = re.findall(r'filename\s*=\s*"([^"]+)"', CONF.read_text())
        assert sorted(set(names)) == sorted(
            f"/var/lib/mugge/coeffs/current/{n}" for n in cs.NAMES)


class TestRecordsF348:
    """F-348 r2 §3: a deploy publishes the generation's own limiter.json
    (recomputed, C1) and delays.json (seconds, C5), both in SHA256SUMS."""

    def _deploy(self, store, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        out = tmp_path / "output"
        monkeypatch.setattr(filter_routes, "DEFAULT_OUTPUT_DIR", str(out))
        res = filter_routes._run_deploy(filter_routes.FilterDeployRequest(output_dir=str(make_run(out))))
        assert res["deployed"], res
        return store / res["generation"]

    def test_records_are_listed_and_equal_the_recomputation(self, store, tmp_path, monkeypatch):
        import json
        from limiter_ceilings import profile_record
        g = self._deploy(store, tmp_path, monkeypatch)
        sums = dict(l.split("  ", 1)[::-1] for l in (g / "SHA256SUMS").read_text().splitlines())
        assert {"limiter.json", "delays.json"} <= set(sums)
        assert cs.check_generation(g.name, store)
        profile, ids = load_profile_with_identities(
            PROFILE, profiles_dir=str(REPO / "configs/speakers/profiles"),
            identities_dir=str(REPO / "configs/speakers/identities"))
        want = profile_record(PROFILE, profile, ids, REPO / "configs/hardware",
                              {n: str(g / n) for n, *_ in cs.SLOTS})
        assert json.loads((g / "limiter.json").read_text()) == want
        # The record's FIR shas are this generation's (GM's G2).
        for n, *_ in cs.SLOTS:
            assert want["fir_sha256"][n] == sums[n]
        assert json.loads((g / "delays.json").read_text()) == {
            "left_hp": 0.0, "right_hp": 0.0, "sub1_lp": 0.0, "sub2_lp": 0.0}

    def test_a_handed_in_wrong_record_is_refused(self):
        import copy
        from limiter_ceilings import profile_record
        profile, ids = load_profile_with_identities(
            PROFILE, profiles_dir=str(REPO / "configs/speakers/profiles"),
            identities_dir=str(REPO / "configs/speakers/identities"))
        files = full_set()
        good = profile_record(PROFILE, profile, ids, REPO / "configs/hardware", files)
        assert cs.records_for(files, PROFILE, profile, ids, REPO / "configs/hardware", good)
        bad = copy.deepcopy(good)
        bad["instances"]["limiter_sub1_lp"]["th"] *= 2
        with pytest.raises(cs.StoreError, match="does not match its recomputation"):
            cs.records_for(files, PROFILE, profile, ids, REPO / "configs/hardware", bad)

    @pytest.mark.parametrize("ms,ok", [(0, True), (12.5, True), (50, True), (50.1, False),
                                       (-1, False), (float("nan"), False), ("x", False)])
    def test_delays_c5(self, ms, ok):
        prof = {"speakers": {"sub1": {"channel": 2, "delay_ms": ms}}}
        if ok:
            assert cs.delays_from_profile(prof)["sub1_lp"] == pytest.approx(ms / 1000)
        else:
            with pytest.raises(cs.StoreError):
                cs.delays_from_profile(prof)

    @pytest.mark.parametrize("source", ["amp_chain", "shipped_speakers"])
    def test_shipped_record_passes_its_own_cap(self, source):
        """AE 39e268c3: the shipped speakers' th <= the selected cap under
        BOTH cap sources (the same role K_isp in both terms)."""
        import json
        rec = json.loads((REPO / "configs/pipewire/limiter-record.json").read_text())
        key = {"amp_chain": "amp_clip_cap", "shipped_speakers": "shipped_ceiling"}[source]
        for node, c in rec["caps"].items():
            assert c["shipped_ceiling"] <= c[key], (source, node, c)

    def test_generation_with_one_record_file_is_damaged(self, store):
        gen = cs.publish(full_set(), {}, records={"limiter.json": b"{}", "delays.json": b"{}"})
        assert cs.check_generation(gen, store)
        d = store / gen
        sums = (d / "SHA256SUMS").read_text().splitlines()
        os.chmod(d, 0o755)
        os.chmod(d / "SHA256SUMS", 0o644)
        (d / "SHA256SUMS").write_text("\n".join(l for l in sums if "delays.json" not in l) + "\n")
        assert not cs.check_generation(gen, store)


def test_generate_writes_only_a_non_deployable_reference_conf(tmp_path, monkeypatch):
    """F-348 (Arch N1): the run dir gets no *.conf, only a *.conf.reference
    with the NOT DEPLOYABLE header (no limiters, a second chain if loaded)."""
    monkeypatch.setattr(filter_routes, "DEFAULT_OUTPUT_DIR", str(tmp_path / "out"))
    res = filter_routes._run_pipeline(filter_routes.FilterGenerateRequest(profile=PROFILE))
    names = os.listdir(res["output_dir"])
    assert not [n for n in names if n.endswith(".conf")], names
    ref = pathlib.Path(res["pw_conf_path"])
    assert ref.name == "30-filter-chain-convolver.conf.reference"
    assert ref.read_text().startswith("# NOT DEPLOYABLE (F-348, Arch N1)")
