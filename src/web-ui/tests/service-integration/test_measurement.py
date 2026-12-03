"""Service-integration tests for measurement pipeline validation.

API-only tests extracted from tests/e2e/test_measurement.py (F-284).
These verify server health, measurement session via API, and post-hoc
artifact validation against the real local-demo stack — no browser needed.

Browser-driven tests remain in tests/e2e/test_measurement.py.

Usage:
    nix run .#test-e2e    # runs both service-integration and e2e tiers
"""

import json
import os
import socket
import time
import urllib.error
import urllib.request

import pytest

# QE empty-capture audit (5a385b5b, items 2 + 3): floors below which a
# measured IR / a generated filter counts as empty.
# QE + AE ruling (qe-F-IR-level-ruling-r1, af8de0d5): no absolute IR level
# floor (it bakes in the path gain). Only all-zero / numerical noise fails
# the level check; a real capture must stand out from its own late tail.
IR_PEAK_FLOOR_DBFS = -120.0
IR_SNR_MIN_DB = 40.0        # AE: peak >= 40 dB above the tail RMS
IR_TAIL_FRACTION = 0.25     # AE: the tail = the last 25 % of the IR
# An empty filter: its PASSBAND gain (max |H(f)|) below this. Not the peak
# sample: an 80 Hz low-pass FIR at unity gain peaks at about 2*fc/fs
# (-49.5 dB), so a sample floor flagged correct sub filters (the session's
# 2way-80hz-sealed profile has a real sub 2; CI read -52.6 dB there).
FILTER_PASSBAND_FLOOR_DB = -40.0


pytestmark = [pytest.mark.service_integration, pytest.mark.slow]

PROFILE_NAME = "2way-80hz-sealed"
VENUE_NAME = "local-demo"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _probe_server(url: str) -> bool:
    from urllib.parse import urlparse
    parsed = urlparse(url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 8080
    try:
        with socket.create_connection((host, port), timeout=2):
            return True
    except OSError:
        return False


@pytest.fixture(scope="module")
def local_demo_url(require_stack):
    url = os.environ.get("LOCAL_DEMO_URL", "http://localhost:8080")
    if not _probe_server(url):
        require_stack(
            f"Local-demo server not reachable at {url}. "
            f"Start it with: nix run .#local-demo")
    return url


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _api_get(base_url, path, timeout=10):
    resp = urllib.request.urlopen(f"{base_url}{path}", timeout=timeout)
    return json.loads(resp.read())


def _api_post(base_url, path, body=None, timeout=30):
    data = json.dumps(body).encode() if body else b""
    req = urllib.request.Request(
        f"{base_url}{path}",
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    resp = urllib.request.urlopen(req, timeout=timeout)
    return json.loads(resp.read())


def _wait_for_idle_or_abort(base_url, timeout_s=30):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            data = _api_get(base_url, "/api/v1/measurement/status")
            state = data.get("state", "")
            if state in ("idle", "complete", "error", "aborted"):
                return
            if state in ("setup", "gain_cal", "measuring", "filter_gen",
                         "deploy", "verify"):
                try:
                    _api_post(base_url, "/api/v1/measurement/abort")
                except Exception:
                    pass
        except Exception:
            pass
        time.sleep(1)


def _ensure_gate_open(base_url, venue=VENUE_NAME):
    data = json.dumps({"venue": venue}).encode()
    req = urllib.request.Request(
        f"{base_url}/api/v1/venue/select",
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    resp = urllib.request.urlopen(req, timeout=10)
    result = json.loads(resp.read())
    assert result.get("ok"), f"Venue select failed: {result}"

    req = urllib.request.Request(
        f"{base_url}/api/v1/venue/gate/open",
        data=b"",
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    resp = urllib.request.urlopen(req, timeout=10)
    result = json.loads(resp.read())
    assert result.get("gate_open"), f"Gate open failed: {result}"


def _poll_session_done(base_url, timeout_s=120):
    deadline = time.monotonic() + timeout_s
    last_state = "?"
    while time.monotonic() < deadline:
        data = _api_get(base_url, "/api/v1/measurement/status")
        last_state = data.get("state", "?")
        if last_state in ("complete", "error", "aborted", "idle"):
            return data
        time.sleep(1)
    raise TimeoutError(
        f"Session did not reach terminal state within {timeout_s}s. "
        f"Last: {last_state}")


def _f636_onset(diag_path):
    """QE ruling r2 (232848ef): the session's own onset fact for one IR,
    (onset_ms, window_ms), from the ir_<key>.diag.json the session writes.
    A missing or unparseable fact FAILS; it never defaults to xfail."""
    assert os.path.isfile(diag_path), f"IR onset fact missing: {diag_path}"
    try:
        with open(diag_path) as f:
            d = json.load(f)
        onset, window = float(d["onset_ms"]), float(d["window_ms"])
    except (OSError, ValueError, KeyError, TypeError) as e:
        pytest.fail(f"IR onset fact unparseable: {diag_path}: {e!r}")
    assert window > 0, f"IR onset fact {diag_path}: window_ms {window}"
    return onset, window


# ===========================================================================
# Phase 1: Verify local-demo server health
# ===========================================================================


class TestLocalDemoHealth:
    """Verify the local-demo stack is running and healthy."""

    def test_server_responds(self, local_demo_url):
        """GET / returns 200."""
        resp = urllib.request.urlopen(local_demo_url, timeout=5)
        assert resp.status == 200

    def test_gm_connected(self, local_demo_url):
        """Measurement status reports a GM mode (GM must be connected)."""
        data = _api_get(local_demo_url, "/api/v1/measurement/status")
        assert data.get("mode") is not None, (
            f"GM not connected (mode is null): {data}")

    def test_speaker_profiles_available(self, local_demo_url):
        """Speaker profiles API returns profiles from seeded config."""
        data = _api_get(local_demo_url, "/api/v1/speakers/profiles")
        profiles = data.get("profiles", data) if isinstance(data, dict) else data
        names = [p["name"] for p in profiles]
        assert PROFILE_NAME in names, (
            f"Expected '{PROFILE_NAME}' in {names}")

    def test_measurement_state_idle(self, local_demo_url):
        """Measurement status is in a terminal state (no active session)."""
        _wait_for_idle_or_abort(local_demo_url, timeout_s=30)
        data = _api_get(local_demo_url, "/api/v1/measurement/status")
        assert data["state"] in ("idle", "complete", "error", "aborted"), (
            f"Expected terminal state, got {data['state']}")


# ===========================================================================
# Phase 3: Full measurement session via API
# ===========================================================================

SESSION_BODY = {
    "profile_name": PROFILE_NAME,
    "channels": [{
        "index": 0,
        "name": "Left",
        "target_spl_db": 80.0,
        "thermal_ceiling_dbfs": -20.0,
    }],
    "positions": 1,
    "sweep_duration_s": 2.0,
    "sweep_level_dbfs": -20.0,
    "sample_rate": 48000,
    "umik_sensitivity_dbfs_to_spl": 121.4,
    "hard_limit_spl_db": 95.0,
}


@pytest.fixture(scope="module")
def completed_session(local_demo_url):
    """Run ONE measurement session for this module; return its final status.

    F-614 (QE e2988620, kind E): the post-hoc tests used to depend on the
    session test having run first and skipped otherwise, so -k selection or
    reordering skipped them silently. Every test that needs the session's
    results now requests this fixture, which runs the session itself.
    """
    _wait_for_idle_or_abort(local_demo_url, timeout_s=30)
    _ensure_gate_open(local_demo_url)
    result = _api_post(
        local_demo_url, "/api/v1/measurement/start", SESSION_BODY)
    assert result.get("status") == "started", (
        f"Expected started, got {result}")
    return _poll_session_done(local_demo_url, timeout_s=120)


class TestLocalDemoMeasurementAPI:
    """Drive a full measurement session via REST API against local-demo."""

    @pytest.mark.xfail(
        reason="F-262: room-sim IRs fail filter verification (min-phase "
               "check). Signal path works — filter quality is a room-sim "
               "limitation, not a pipeline defect.",
        strict=False,
    )
    def test_full_session_api(self, completed_session):
        """POST /measurement/start with 1 channel completes end-to-end."""
        data = completed_session
        assert data["state"] == "complete", (
            f"Expected complete, got {data['state']}. "
            f"Error: {data.get('error_message', 'none')}")

    def test_session_api_confirms_complete(self, completed_session):
        """After the module's measurement session, the API reports a terminal state.

        F-614: the session always runs (completed_session), so 'idle' is no
        longer accepted.
        """
        data = completed_session
        assert data["state"] in ("complete", "error"), (
            f"Expected terminal or idle state, got {data['state']}. "
            f"Error: {data.get('error_message', 'none')}")


# ===========================================================================
# Phase 5: Post-hoc validation of generated artifacts
# ===========================================================================

class TestLocalDemoPostHocValidation:
    """Validate that the measurement session produced correct DSP artifacts."""

    @pytest.fixture
    def meas_lookup(self, local_demo_url, completed_session):
        """(run_dir, why) of the last session, from the cached filter-gen result.

        F-348/B1: the session ignores the client output_dir and writes into
        a fresh run-* dir under the server's .../pi4audio/measurement base.
        run_dir is None when the API has no run dir; why then carries the
        HTTP status and detail, or "no output_dir in response".  A cached
        result after a verification failure still names a valid run dir.
        """
        try:
            result = _api_post(local_demo_url,
                               "/api/v1/measurement/generate-filters")
        except urllib.error.HTTPError as e:
            try:
                detail = json.loads(e.read()).get("detail")
            except (ValueError, AttributeError):
                detail = None
            return None, (f"generate-filters: HTTP {e.code} "
                          f"{detail or e.reason}")
        run_dir = result.get("output_dir")
        if not run_dir:
            return None, "generate-filters: no output_dir in response"
        real = os.path.realpath(run_dir)
        parent = os.path.dirname(real)
        assert os.path.basename(real).startswith("run-"), real
        assert os.path.basename(parent) == "measurement", real
        assert os.path.basename(os.path.dirname(parent)) == "pi4audio", real
        # local-demo sets XDG_STATE_HOME (G1); never the user's real state.
        home_state = os.path.realpath(os.path.expanduser("~/.local/state"))
        assert os.path.commonpath([real, home_state]) != home_state, (
            f"run dir {real} is under {home_state}")
        return run_dir, None

    def test_impulse_responses_saved(self, meas_lookup):
        """Deconvolved IRs were saved during the measurement."""
        meas_dir, why = meas_lookup
        # F-614 (kind E): the session ran (completed_session), so missing
        # artifacts are a defect and FAIL.
        assert meas_dir, f"No run dir from the API ({why})"
        ir_dir = os.path.join(meas_dir, "impulse_responses")
        assert os.path.isdir(ir_dir), f"IR directory not found: {ir_dir}"

        ir_files = [f for f in os.listdir(ir_dir)
                    if f.startswith("ir_") and f.endswith(".wav")]
        assert len(ir_files) >= 1, (
            f"Expected at least 1 IR file, found: {ir_files}")

    def test_ir_has_room_characteristics(self, meas_lookup):
        """The deconvolved IR shows room-sim characteristics (not a dirac)."""
        meas_dir, why = meas_lookup
        assert meas_dir, f"No run dir from the API ({why})"
        ir_dir = os.path.join(meas_dir, "impulse_responses")
        assert os.path.isdir(ir_dir), f"IR directory not found: {ir_dir}"

        import numpy as np
        import soundfile as sf

        ir_files = sorted([
            f for f in os.listdir(ir_dir)
            if f.startswith("ir_ch") and f.endswith(".wav")
        ])
        assert ir_files, f"No channel IR files found in {ir_dir}"

        path = os.path.join(ir_dir, ir_files[-1])
        data, sr = sf.read(path, dtype="float64")
        if data.ndim > 1:
            data = data[:, 0]

        assert sr == 48000, f"Expected 48kHz, got {sr}"
        assert len(data) > 1000, f"IR too short: {len(data)} samples"
        # QE empty-capture audit (5a385b5b) item 2: an all-zero (or NaN) IR
        # must FAIL, not skip the energy check.
        assert np.all(np.isfinite(data)), f"IR {path} has non-finite samples"

        peak_idx = int(np.argmax(np.abs(data)))
        total_energy = float(np.sum(data ** 2))
        peak_energy = data[peak_idx] ** 2
        assert total_energy > 0, f"IR {path} is all zeros: no capture"
        peak_dbfs = 20.0 * np.log10(abs(data[peak_idx]))
        assert peak_dbfs > IR_PEAK_FLOOR_DBFS, (
            f"IR {path} peak {peak_dbfs:.1f} dBFS: numerical noise only")
        energy_ratio = peak_energy / total_energy
        assert energy_ratio < 0.95, (
            f"IR looks like a dirac ({energy_ratio:.4f} energy in one sample) "
            f"— room-sim reflections not captured?")

        tail = data[int(len(data) * (1.0 - IR_TAIL_FRACTION)):]
        tail_rms = float(np.sqrt(np.mean(tail ** 2)))
        snr_db = peak_dbfs - 20.0 * np.log10(max(tail_rms, 1e-30))
        snr_msg = (
            f"IR {path}: peak {peak_dbfs:.1f} dBFS at {peak_idx / sr * 1000:.1f} ms "
            f"is only {snr_db:.1f} dB above the RMS of its last "
            f"{IR_TAIL_FRACTION:.0%} (need >= {IR_SNR_MIN_DB} dB): no real capture")
        if snr_db < IR_SNR_MIN_DB:
            # QE ruling r2 (232848ef, replaces 52a0924a): ONLY the F-636
            # signature xfails: the SNR fails AND this session's onset fact
            # puts the sweep onset after the IR window. Imperative (no
            # marker, no XPASS); the hard asserts above never xfail; an SNR
            # failure with the onset inside the window FAILS. The F-636
            # branch removes this branch (and the d009 one) in one commit.
            onset, window = _f636_onset(path[:-len(".wav")] + ".diag.json")
            if onset > window:
                pytest.xfail(f"F-636: onset {onset:.1f} ms after the "
                             f"{window:.1f} ms IR window ({snr_msg})")
        assert snr_db >= IR_SNR_MIN_DB, snr_msg

    def test_correction_filters_generated(self, meas_lookup):
        """Combined correction filter WAV files were generated."""
        meas_dir, why = meas_lookup
        assert meas_dir, f"No run dir from the API ({why})"
        combined_files = [
            f for f in os.listdir(meas_dir)
            if f.startswith("combined_") and f.endswith(".wav")
        ]
        assert len(combined_files) >= 1, (
            f"No combined filter WAVs in {meas_dir}: "
            f"{os.listdir(meas_dir)}")

    def test_correction_filters_pass_d009(self, meas_lookup):
        """Generated correction filters comply with D-009 safety (gain <= -0.5 dB)."""
        import numpy as np
        import soundfile as sf

        meas_dir, why = meas_lookup
        assert meas_dir, f"No run dir from the API ({why})"
        combined_files = sorted([
            f for f in os.listdir(meas_dir)
            if f.startswith("combined_") and f.endswith(".wav")
        ])
        assert combined_files, f"No combined filter WAVs found in {meas_dir}"

        checked = set()
        for fname in reversed(combined_files):
            parts = fname.replace("combined_", "").rsplit("_", 2)
            prefix = parts[0] if len(parts) >= 3 else fname
            if prefix in checked:
                continue
            checked.add(prefix)

            path = os.path.join(meas_dir, fname)
            data, sr = sf.read(path, dtype="float64")
            if data.ndim > 1:
                data = data[:, 0]

            # QE empty-capture audit (5a385b5b) item 3: an all-zero (or NaN)
            # filter must FAIL; it passed the <= 0 dB check at -200 dB. The
            # floor is on the passband gain (see FILTER_PASSBAND_FLOOR_DB).
            assert np.all(np.isfinite(data)), f"{fname} has non-finite samples"
            peak_abs = float(np.max(np.abs(data)))
            peak_db = 20.0 * np.log10(max(peak_abs, 1e-10))
            assert peak_db <= 0.0, (
                f"D-009 violation in {fname}: peak {peak_db:.2f} dB > 0 dB")
            assert peak_abs > 0.0, f"{fname} is all zeros: an empty filter"
            passband_db = 20.0 * np.log10(
                max(float(np.max(np.abs(np.fft.rfft(data)))), 1e-10))
            if passband_db <= FILTER_PASSBAND_FLOOR_DB:
                # QE ruling r2 (232848ef) point 3: the D-009 asserts above
                # stay hard; ONLY this passband floor xfails, and only if
                # THIS session's onset facts (read here, independent of the
                # IR test) put an onset after the IR window. Removed with F-636.
                ir_dir = os.path.join(meas_dir, "impulse_responses")
                diags = sorted(f for f in os.listdir(ir_dir) if f.endswith(".diag.json")) \
                    if os.path.isdir(ir_dir) else []
                assert diags, f"IR onset facts missing in {ir_dir}"
                late = [(f, *_f636_onset(os.path.join(ir_dir, f))) for f in diags]
                late = [x for x in late if x[1] > x[2]]
                if late:
                    f, onset, window = late[0]
                    pytest.xfail(f"F-636: onset {onset:.1f} ms after the {window:.1f} ms "
                                 f"IR window ({f}; {fname} passband {passband_db:.2f} dB)")
            assert passband_db > FILTER_PASSBAND_FLOOR_DB, (
                f"{fname} passband gain {passband_db:.2f} dB <= "
                f"{FILTER_PASSBAND_FLOOR_DB} dB: an empty filter")

    def test_pw_convolver_config_generated(self, meas_lookup):
        """PW filter-chain convolver config was generated.

        F-348 (676b5c4c): the session writes it as a REFERENCE conf
        (filter_routes.REFERENCE_CONF_NAME, "....conf.reference"); the one
        shipped conf loads the coefficient store, so no live conf is written.
        """
        meas_dir, why = meas_lookup
        assert meas_dir, f"No run dir from the API ({why})"
        conf_path = os.path.join(meas_dir,
                                 "30-filter-chain-convolver.conf.reference")
        assert os.path.isfile(conf_path), (
            f"PW convolver config not found at {conf_path}")

        with open(conf_path) as f:
            content = f.read()
        assert "combined_" in content or "filename" in content, (
            "PW config doesn't reference any filter files")

    def test_delays_yaml_exists(self, meas_lookup):
        """Time alignment delays.yml was generated."""
        meas_dir, why = meas_lookup
        assert meas_dir, f"No run dir from the API ({why})"
        delays_path = os.path.join(meas_dir, "delays.yml")
        assert os.path.isfile(delays_path), (
            f"delays.yml not found at {delays_path}")

    def test_session_status_has_results(self, local_demo_url,
                                        completed_session):
        """The most recent session status includes gain cal and sweep results."""
        data = _api_get(local_demo_url, "/api/v1/measurement/status")
        state = data["state"]
        # F-614 (kind E): the module's session ran, so a status without
        # results is a defect and FAILS.
        assert data.get("gain_cal_results"), (
            f"Session in {state} with no gain cal results")

        gcr = data.get("gain_cal_results", {})
        assert len(gcr) >= 1, "No gain cal results in status"
        for ch_key, result in gcr.items():
            assert result["passed"], (
                f"Gain cal failed for channel {ch_key}: {result}")

        sr = data.get("sweep_results", {})
        assert len(sr) >= 1, "No sweep results in status"
