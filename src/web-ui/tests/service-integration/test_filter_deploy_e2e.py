"""E2E tests for US-090: FIR filter generation, deployment, and rollback.

Verifies the complete filter pipeline against the real local-demo stack:
generate crossover FIR filters, deploy to coefficients directory, verify
convolver loaded them, and roll back to a previous version.

The local-demo stack provides:
    - PI4AUDIO_COEFFS_DIR = /tmp/pi4audio-demo/coeffs
    - PI4AUDIO_FILTER_OUTPUT_DIR = /tmp/pi4audio-demo/filters
    - PI4AUDIO_PW_CONF_DIR = /tmp/pw-test-xdg-config/pipewire/pipewire.conf.d
    - Speaker profiles copied from configs/speakers/profiles/

Prerequisites:
    - ``nix run .#local-demo`` running
    - No mocks — all filter generation, D-009 verification, and deployment
      happen against real files and the real PipeWire convolver

Usage:
    nix run .#test-e2e
"""

import json
import os
import pathlib
import shutil
import subprocess
import time

import pytest


pytestmark = [pytest.mark.service_integration, pytest.mark.slow]

# Profile that exists in local-demo seed data and has a simple topology.
PROFILE = "2way-80hz-sealed"

# Expected channels for a 2-way profile.
EXPECTED_CHANNELS = {"sat_left", "sat_right", "sub1", "sub2"}

# Convolver node name in PipeWire.
CONVOLVER_NODE = "pi4audio-convolver"


def _find_node_id(node_name: str) -> str | None:
    """Find PipeWire node ID by name via pw-cli."""
    try:
        result = subprocess.run(
            ["pw-cli", "list-objects", "Node"],
            capture_output=True, text=True, timeout=5,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return None
    current_id = None
    for line in result.stdout.splitlines():
        stripped = line.strip()
        if stripped.startswith("id ") and "type PipeWire:Interface:Node" in stripped:
            parts = stripped.split(",", 1)
            current_id = parts[0].split()[1] if len(parts[0].split()) >= 2 else None
        elif current_id and f'node.name = "{node_name}"' in stripped:
            return current_id
    return None


class TestFilterGenerate:
    """POST /api/v1/filters/generate with a real speaker profile."""

    def test_generate_returns_channels_and_verification(self, api_post):
        """Generate crossover filters for a 2-way profile."""
        status, body = api_post(
            "/api/v1/filters/generate",
            {"profile": PROFILE},
            timeout=60.0,
        )
        assert status == 200, (
            f"Filter generation failed: {status} {body}"
        )
        assert body.get("profile") == PROFILE
        assert body.get("all_pass") is True, (
            f"Verification failed: {body.get('verification')}"
        )

        channels = body.get("channels", {})
        assert set(channels.keys()) >= EXPECTED_CHANNELS, (
            f"Missing channels. Got {set(channels.keys())}, "
            f"expected at least {EXPECTED_CHANNELS}"
        )

        # Verify each channel has a real file path
        for ch, path in channels.items():
            assert path.endswith(".wav"), f"Channel {ch} path not a WAV: {path}"

        # Verification results should be present
        verification = body.get("verification", [])
        assert len(verification) >= len(EXPECTED_CHANNELS), (
            f"Expected >= {len(EXPECTED_CHANNELS)} verification results, "
            f"got {len(verification)}"
        )

        # PW config should be generated
        assert "pw_conf_path" in body, "Missing pw_conf_path in response"

    def test_generate_with_custom_taps(self, api_post):
        """Generate with 8192 taps (faster, still valid)."""
        status, body = api_post(
            "/api/v1/filters/generate",
            {"profile": PROFILE, "n_taps": 8192},
            timeout=60.0,
        )
        assert status == 200, f"Generation failed: {status} {body}"
        assert body.get("n_taps") == 8192
        assert body.get("all_pass") is True


# F-581: a deploy must pass the AE validator (fbbbd4ba, M3/S4 per ruling (b)).
# Most tests deploy a run made from the AE-reviewed set, laid out as the
# generator lays it out (one dir per run + manifest.json): fast and exact.
REPO = pathlib.Path(__file__).resolve().parents[4]
REVIEWED = REPO / "configs" / "coeffs" / "markaudio-ultimax-200hz"
BOOT_PROFILE = "2way-200hz-markaudio-ultimax"


def _output_base() -> str:
    return os.environ.get("PI4AUDIO_FILTER_OUTPUT_DIR", "/tmp/pi4audio-demo/filters")


def _reviewed_run(ts: str) -> str:
    run = pathlib.Path(_output_base()) / BOOT_PROFILE / ts
    run.mkdir(parents=True, exist_ok=True)
    files = {}
    for spk, src in (("sat_left", "combined_left_hp.wav"),
                     ("sat_right", "combined_right_hp.wav"),
                     ("sub1", "combined_sub1_lp.wav")):
        fname = f"combined_{spk}_{ts}.wav"
        shutil.copy(REVIEWED / src, run / fname)
        files[spk] = fname
    (run / "manifest.json").write_text(json.dumps(
        {"profile": BOOT_PROFILE, "timestamp": ts, "files": files}))
    return str(run)


@pytest.fixture(autouse=True)
def _restore_loaded_generation(api_get, api_post):
    """A deploy publishes a new generation without restarting PipeWire, so
    GM's limiter guard (G1) would keep the gate closed for every later test
    ("filters changed, restart needed"). Put `current` back on the generation
    PipeWire runs after each test."""
    _, before = api_get("/api/v1/filters/active")
    loaded = before.get("loaded_generation")
    yield
    if loaded:
        api_post("/api/v1/filters/rollback", {"version_timestamp": loaded}, timeout=30.0)


def _ts() -> str:
    return time.strftime("%Y%m%d_%H%M%S") + f"{time.monotonic_ns() % 1000:03d}"


class TestFilterDeployAndVerify:
    """Deploy -> a new generation is current; PipeWire keeps the old one."""

    def test_deploy_and_verify_active(self, api_post, api_get):
        run = _reviewed_run(_ts())
        dep_status, dep_body = api_post(
            "/api/v1/filters/deploy",
            {"output_dir": run},
            timeout=30.0,
        )
        assert dep_status == 200, f"Deploy failed: {dep_status} {dep_body}"
        assert dep_body.get("deployed") is True
        assert dep_body.get("reload_required") is True
        assert dep_body.get("gate") == "closed"
        gen = dep_body["generation"]

        act_status, act_body = api_get("/api/v1/filters/active")
        assert act_status == 200
        assert act_body["generation"] == gen
        assert set(act_body["active"]) == {"sat_left", "sat_right", "sub1"}
        # The convolver still runs the generation it started with.
        assert act_body["restart_needed"] is True
        assert act_body["message"] == "Filters changed, restart needed."

    def test_generate_then_deploy(self, api_post, api_get):
        """The real path: generate (16384 taps) -> the validator -> g<N>."""
        gen_status, gen_body = api_post(
            "/api/v1/filters/generate", {"profile": PROFILE}, timeout=120.0)
        assert gen_status == 200 and gen_body.get("all_pass"), gen_body
        dep_status, dep_body = api_post(
            "/api/v1/filters/deploy", {"output_dir": gen_body["output_dir"]},
            timeout=30.0)
        assert dep_status == 200, dep_body
        _, act = api_get("/api/v1/filters/active")
        assert act["generation"] == dep_body["generation"]
        assert set(act["active"]) == EXPECTED_CHANNELS

    def test_generated_8192_tap_set_is_refused(self, api_post):
        """FIR length is fixed at 16384 (owner): a shorter set never deploys."""
        gen_status, gen_body = api_post(
            "/api/v1/filters/generate",
            {"profile": PROFILE, "n_taps": 8192},
            timeout=60.0,
        )
        assert gen_status == 200 and gen_body.get("all_pass"), gen_body
        dep_status, dep_body = api_post(
            "/api/v1/filters/deploy",
            {"output_dir": gen_body["output_dir"]},
            timeout=30.0,
        )
        assert dep_status == 422, dep_body
        assert dep_body["reason"] == "validation_failed"
        assert "8192 taps (need 16384)" in json.dumps(dep_body["verification"])

    @pytest.mark.needs_pw
    def test_convolver_survives_deploy(self, api_post):
        """Convolver node still exists after deploy (no crash)."""
        node_id_before = _find_node_id(CONVOLVER_NODE)
        assert node_id_before is not None, (
            f"Convolver node '{CONVOLVER_NODE}' not found before deploy"
        )
        dep_status, dep_body = api_post(
            "/api/v1/filters/deploy",
            {"output_dir": _reviewed_run(_ts())},
            timeout=30.0,
        )
        assert dep_status == 200 and dep_body.get("deployed")
        node_id_after = _find_node_id(CONVOLVER_NODE)
        assert node_id_after == node_id_before, (
            "the deploy must not touch the running convolver"
        )


class TestDeployD009SafetyInterlock:
    """D-009 safety interlock prevents deploying unsafe filters."""

    def test_deploy_rejects_nonexistent_dir(self, api_post):
        """Deploy with a non-existent output_dir returns 404."""
        # Use the server's filter output dir base so the S-001 path check
        # passes, then append a nonexistent subdir to trigger FileNotFoundError.
        output_base = os.environ.get(
            "PI4AUDIO_FILTER_OUTPUT_DIR", "/tmp/pi4audio-demo/filters"
        )
        nonexistent = os.path.join(output_base, "nonexistent-dir")
        status, body = api_post(
            "/api/v1/filters/deploy",
            {"output_dir": nonexistent},
            timeout=10.0,
        )
        assert status == 404, (
            f"Expected 404 for nonexistent dir, got {status}: {body}"
        )

    def test_deploy_rejects_path_traversal(self, api_post):
        """S-001: Deploy rejects output_dir outside allowed base."""
        status, body = api_post(
            "/api/v1/filters/deploy",
            {"output_dir": "/etc/passwd"},
            timeout=10.0,
        )
        assert status == 400, (
            f"Expected 400 for path traversal, got {status}: {body}"
        )
        assert body.get("error") == "invalid_output_dir"


class TestDeployEmptyDir:
    """Deploy with an empty output directory is rejected."""

    def test_deploy_empty_dir_rejected(self, api_post):
        """Deploy pointing at a dir with no combined_*.wav files -> 422."""
        # Create an empty subdir under the allowed filter output base
        output_base = os.environ.get(
            "PI4AUDIO_FILTER_OUTPUT_DIR", "/tmp/pi4audio-demo/filters"
        )
        empty_dir = os.path.join(output_base, "empty-test-dir")
        os.makedirs(empty_dir, exist_ok=True)

        try:
            status, body = api_post(
                "/api/v1/filters/deploy",
                {"output_dir": empty_dir},
                timeout=10.0,
            )
            assert status == 422, (
                f"Expected 422 for empty dir, got {status}: {body}"
            )
            assert body.get("deployed") is False
            # _verify_all_wavs returns (False, []) for no WAVs,
            # which triggers the d009_failed path in _run_deploy
            assert body.get("reason") in ("no_filters", "d009_failed"), (
                f"Expected rejection reason, got: {body}"
            )
        finally:
            # Cleanup the empty test dir
            if os.path.isdir(empty_dir):
                os.rmdir(empty_dir)


class TestFilterVersionsAndRollback:
    """Deploy v1 -> deploy v2 -> roll back to v1 (re-points current)."""

    def test_versions_endpoint_returns_data(self, api_get):
        """GET /api/v1/filters/versions returns channel data."""
        status, body = api_get("/api/v1/filters/versions")
        assert status == 200
        assert "channels" in body
        assert "coeffs_dir" in body

    def test_rollback_restores_previous_version(self, api_post, api_get):
        ts1 = _ts()
        _, d1 = api_post("/api/v1/filters/deploy",
                         {"output_dir": _reviewed_run(ts1)}, timeout=30.0)
        assert d1.get("deployed"), f"v1 deploy failed: {d1}"
        time.sleep(0.01)
        ts2 = _ts()
        _, d2 = api_post("/api/v1/filters/deploy",
                         {"output_dir": _reviewed_run(ts2)}, timeout=30.0)
        assert d2.get("deployed"), f"v2 deploy failed: {d2}"
        assert d2["generation"] != d1["generation"]

        _, versions = api_get("/api/v1/filters/versions")
        listed = {e["timestamp"] for entries in versions["channels"].values() for e in entries}
        assert {ts1, ts2} <= listed

        rb_status, rb_body = api_post(
            "/api/v1/filters/rollback",
            {"version_timestamp": ts1},
            timeout=30.0,
        )
        assert rb_status == 200, f"Rollback failed: {rb_status} {rb_body}"
        assert rb_body.get("rolled_back") is True
        assert rb_body.get("reload_required") is True
        assert rb_body["generation"] == d1["generation"]

        _, active_rb = api_get("/api/v1/filters/active")
        assert active_rb["generation"] == d1["generation"]
        for ch, filename in active_rb["active"].items():
            assert ts1 in filename, (ch, filename)
