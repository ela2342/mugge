"""Integration tests for profile activation (F-348, Architect brief r2 406d8e82).

Activation goes through the F-581 store, never a PipeWire config:
close the gate -> generate the profile's crossover FIRs -> the store's
validator -> publish g<N+1> with its own limiter.json (RECOMPUTED by
limiter_ceilings, C1) and delays.json (seconds, C5), both in SHA256SUMS ->
"Amps off?" -> restart; the gate stays closed. No target gains.

These run the REAL generator, validator and publish (no mocks below the
gate) on the shipped profile, in a tmp store and a tmp output dir.
Replaces the F-200 tests of the old activation, which wrote a second
filter-chain conf (two chains under the same names, no limiters).
"""

import asyncio
import json
import os
import pathlib
import shutil

import pytest
import yaml

os.environ.setdefault("PI_AUDIO_MOCK", "1")

from app import filter_routes  # noqa: E402
from app import speaker_routes  # noqa: E402
from app.speaker_routes import _activate_profile_impl  # noqa: E402
from room_correction import coeffs_store as cs  # noqa: E402

REPO = pathlib.Path(__file__).resolve().parents[4]
PROFILE = "2way-200hz-markaudio-ultimax"


def _run_async(coro):
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """A copy of the shipped speakers + hardware, a tmp store and output dir."""
    configs = tmp_path / "configs"
    shutil.copytree(REPO / "configs" / "speakers", configs / "speakers")
    shutil.copytree(REPO / "configs" / "hardware", configs / "hardware")
    # The shipped sub identity carries the explicit d031_exception (null
    # HPF), so the shipped boot profile activates as shipped.
    store = tmp_path / "coeffs"
    pw_conf = tmp_path / "pw_conf"
    pw_conf.mkdir()
    monkeypatch.setenv("MUGGE_COEFFS_DIR", str(store))
    monkeypatch.setenv("PI4AUDIO_HARDWARE_DIR", str(configs / "hardware"))
    monkeypatch.setenv("PI4AUDIO_PW_CONF_DIR", str(pw_conf))
    monkeypatch.setattr(filter_routes, "_speakers_base", lambda: configs / "speakers")
    monkeypatch.setattr(filter_routes, "DEFAULT_OUTPUT_DIR", str(tmp_path / "output"))
    monkeypatch.setattr(speaker_routes, "_speakers_dir", lambda: configs / "speakers")
    return {"tmp": tmp_path, "configs": configs, "store": store, "pw_conf": pw_conf}


def _profile(env, name=PROFILE):
    return yaml.safe_load((env["configs"] / "speakers" / "profiles" / f"{name}.yml").read_text())


def _activate(env, name=PROFILE):
    return _run_async(_activate_profile_impl(name, _profile(env, name), None, True))


class TestActivationPublishes:

    def test_activation_publishes_a_generation_and_writes_no_conf(self, env):
        result = _activate(env)
        assert result["activated"] is True, result
        assert result["generation"] == "g1"
        assert result["restart_required"] is True
        assert result["gate"] == "closed"
        assert "target_gains" not in result
        # No PipeWire config anywhere under the test tree.
        assert not any(env["pw_conf"].iterdir())
        assert not list(env["tmp"].rglob("*.conf"))
        g = env["store"] / "g1"
        assert (env["store"] / "current").resolve() == g.resolve()
        # The active-profile marker = meta.json "profile".
        assert json.loads((g / "meta.json").read_text())["profile"] == PROFILE

    def test_the_records_equal_limiter_ceilings(self, env):
        from limiter_ceilings import profile_record
        from config_generator import load_profile_with_identities
        assert _activate(env)["activated"]
        g = env["store"] / "g1"
        assert cs.check_generation("g1", env["store"])
        sums = dict(l.split("  ", 1)[::-1] for l in (g / "SHA256SUMS").read_text().splitlines())
        assert {"limiter.json", "delays.json"} <= set(sums)
        profile, ids = load_profile_with_identities(
            PROFILE, profiles_dir=str(env["configs"] / "speakers" / "profiles"),
            identities_dir=str(env["configs"] / "speakers" / "identities"))
        want = profile_record(PROFILE, profile, ids, env["configs"] / "hardware",
                              {n: str(g / n) for n, *_ in cs.SLOTS})
        got = json.loads((g / "limiter.json").read_text())
        assert got == want
        for n, *_ in cs.SLOTS:
            assert got["fir_sha256"][n] == sums[n]   # GM's G2
        # The shipped profile's own ceilings are within the shipped caps.
        shipped = json.loads((REPO / "configs/pipewire/limiter-record.json").read_text())
        for inst, slots in (("limiter_mains", ("left_hp", "right_hp")),
                            ("limiter_sub1", ("sub1_lp",)), ("limiter_sub2", ("sub2_lp",))):
            for node in slots:
                cap = shipped["caps"][node]["amp_clip_cap"]
                assert got["instances"][inst]["th"] <= cap * 10 ** (0.01 / 20), (inst, node)

    def test_delays_in_seconds_from_the_profile(self, env):
        p = env["configs"] / "speakers" / "profiles" / f"{PROFILE}.yml"
        data = yaml.safe_load(p.read_text())
        sub = next(k for k, v in data["speakers"].items() if v.get("channel") == 2)
        data["speakers"][sub]["delay_ms"] = 2.5
        p.write_text(yaml.dump(data, sort_keys=False))
        assert _activate(env)["activated"]
        d = json.loads((env["store"] / "g1" / "delays.json").read_text())
        assert d["sub1_lp"] == pytest.approx(0.0025)
        assert d["left_hp"] == 0.0

    def test_delay_above_max_delay_refused_at_publish(self, env):
        p = env["configs"] / "speakers" / "profiles" / f"{PROFILE}.yml"
        data = yaml.safe_load(p.read_text())
        sub = next(k for k, v in data["speakers"].items() if v.get("channel") == 2)
        data["speakers"][sub]["delay_ms"] = 60
        p.write_text(yaml.dump(data, sort_keys=False))
        result = _activate(env)
        assert result["activated"] is False
        assert result["error"] == "records_refused"
        assert "outside 0..50 ms" in result["detail"]
        assert not (env["store"] / "current").exists()

    def test_validation_failure_publishes_nothing(self, env):
        bad = {"name": "Bad", "topology": "2way",
               "speakers": {"s": {"identity": "does-not-exist", "role": "satellite", "channel": 0}}}
        result = _run_async(_activate_profile_impl("bad", bad, None, True))
        assert result["activated"] is False
        assert result["error"] == "validation_failed"
        assert not env["store"].exists() or not any(env["store"].iterdir())

    def test_a_second_activation_is_a_new_generation(self, env):
        assert _activate(env)["generation"] == "g1"
        assert _activate(env)["generation"] == "g2"
        assert (env["store"] / "current").resolve().name == "g2"


class TestD031Exception:
    """Team-lead + AE (first form): a null HPF is accepted only with an
    explicit, non-empty d031_exception; a plain null is still refused."""

    IDENT = "dayton-ultimax-umii18-22-sealed-120l.yml"

    def test_the_shipped_profile_activates_with_the_exception(self, env):
        ident = yaml.safe_load((env["configs"] / "speakers" / "identities" / self.IDENT).read_text())
        assert ident["mandatory_hpf_hz"] is None and ident["d031_exception"].strip()
        assert _activate(env)["activated"] is True

    @pytest.mark.parametrize("value", [None, "", "   "])
    def test_null_hpf_without_the_exception_is_refused(self, env, value):
        p = env["configs"] / "speakers" / "identities" / self.IDENT
        data = yaml.safe_load(p.read_text())
        if value is None:
            data.pop("d031_exception")
        else:
            data["d031_exception"] = value
        p.write_text(yaml.dump(data, sort_keys=False))
        result = _activate(env)
        assert result["activated"] is False
        assert result["error"] == "validation_failed"
        assert "d031_hpf_missing" in [e["check"] for e in result["validation"]["errors"]]


class TestSameFiltersNoRestart:
    """D-123 (Architect): a new generation with the same filters as the
    loaded one (e.g. only a limiter value changed) needs no audio-engine
    restart; it is recorded as loaded, so GM's G1 accepts it and the next
    Open Gate applies its limiter.json. Any FIR change keeps the restart."""

    @pytest.fixture()
    def loaded(self, env, monkeypatch):
        marker = env["tmp"] / "loaded-marker"
        monkeypatch.setenv("MUGGE_COEFFS_LOADED", str(marker))
        return marker

    def _edit(self, env, fn):
        p = env["configs"] / "speakers" / "profiles" / f"{PROFILE}.yml"
        d = yaml.safe_load(p.read_text())
        fn(d)
        p.write_text(yaml.safe_dump(d, sort_keys=False))

    def test_limiter_only_change_needs_no_restart(self, env, loaded):
        assert _activate(env)["generation"] == "g1"
        loaded.write_text("g1\n")                     # PipeWire started on g1
        self._edit(env, lambda d: d["speakers"][next(iter(d["speakers"]))].update(
            {"limiter_ceiling_override_dbfs": -30.0}))
        r = _activate(env)
        assert r["activated"] is True and r["generation"] == "g2"
        assert r["restart_required"] is False and r["reload_warning"] == ""
        assert loaded.read_text().strip() == "g2"
        assert cs.loaded_generation() == cs.current_generation(env["store"]) == "g2"
        rec = json.loads((env["store"] / "g2" / "limiter.json").read_text())
        assert "user-set" in {s["limit"] for s in rec["slots"].values()}

    def test_filter_change_still_needs_the_restart(self, env, loaded):
        assert _activate(env)["generation"] == "g1"
        loaded.write_text("g1\n")
        def bump(d):
            f = d["crossover"]["frequency_hz"]
            d["crossover"]["frequency_hz"] = (f[0] + 10 if isinstance(f, list) else f + 10)
        self._edit(env, bump)
        r = _activate(env)
        assert r["restart_required"] is True
        assert loaded.read_text().strip() == "g1"

    def test_unknown_loaded_generation_needs_the_restart(self, env, loaded):
        assert _activate(env)["restart_required"] is True    # no marker yet
        assert not loaded.exists()
