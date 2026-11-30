"""Unit tests for MeasurementSession internals (TK-209, TK-210, US-061).

Tests _check_recording_integrity() and _filter_gen_sync() -- pure/static
methods that don't require async or audio hardware.  TK-209 (CamillaDSP
config builder) tests removed by US-061.

R-3: _filter_gen_sync tests verify delegation to generate_profile_filters()
for 2-way, 3-way, and 4-way topologies (bandpass, per-driver slopes, D-009).
"""

import asyncio
import hashlib
import os
import sys
from unittest.mock import MagicMock, patch

# Mock mode must be set before any app imports.
os.environ["PI_AUDIO_MOCK"] = "1"

_RC_DIR = os.path.normpath(os.path.join(
    os.path.dirname(__file__), "..", "..", "room-correction"))
if _RC_DIR not in sys.path:
    sys.path.insert(0, _RC_DIR)
_MOCK_DIR = os.path.join(_RC_DIR, "mock")
if _MOCK_DIR not in sys.path:
    sys.path.insert(0, _MOCK_DIR)

import numpy as np
import pytest

from app.measurement.session import (
    ChannelConfig,
    MeasurementSession,
    MeasurementState,
    SessionConfig,
    _MEASUREMENT_ATTENUATION_DB,
    _MEASURE_ONLY_MSG,
    _measurement_base_dir,
)


@pytest.fixture(autouse=True)
def _state_home(tmp_path, monkeypatch):
    """Keep every session's run dir (F-348/B1) inside tmp_path."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_session(channels=None, **kwargs):
    """Create a MeasurementSession with defaults suitable for unit tests."""
    if channels is None:
        channels = [
            ChannelConfig(index=0, name="Left", mandatory_hpf_hz=80.0),
            ChannelConfig(index=1, name="Right", mandatory_hpf_hz=80.0),
            ChannelConfig(index=2, name="Sub1"),
            ChannelConfig(index=3, name="Sub2"),
        ]
    config = SessionConfig(channels=channels, **kwargs)

    async def _noop_broadcast(msg):
        pass

    return MeasurementSession(config=config, ws_broadcast=_noop_broadcast)


# ===================================================================
# TK-210: Tests for _check_recording_integrity()
# ===================================================================

class TestCheckRecordingIntegrity:
    """Test recording integrity validation with synthetic numpy arrays."""

    @staticmethod
    def _make_recording(peak_dbfs=-20.0, duration_s=1.0, sr=48000,
                        dc_offset=0.0, noise_floor_dbfs=-60.0):
        """Create a synthetic recording with controllable properties.

        The recording is a sine wave at the specified peak level with the
        last 10% replaced by low-level noise (for SNR computation).
        """
        n = int(duration_s * sr)
        peak_linear = 10.0 ** (peak_dbfs / 20.0)
        t = np.linspace(0, duration_s, n, endpoint=False)
        signal = peak_linear * np.sin(2 * np.pi * 1000 * t)

        # Replace last 10% with noise floor
        tail_start = int(n * 0.9)
        noise_linear = 10.0 ** (noise_floor_dbfs / 20.0)
        rng = np.random.RandomState(42)
        signal[tail_start:] = noise_linear * rng.randn(n - tail_start)

        signal += dc_offset
        return signal.astype(np.float64)

    def test_valid_recording_passes(self):
        """A recording with good peak, low DC, and good SNR should pass."""
        recording = self._make_recording(
            peak_dbfs=-20.0, dc_offset=0.0, noise_floor_dbfs=-60.0)
        # Should not raise
        MeasurementSession._check_recording_integrity(recording, "Test Ch")

    def test_silent_recording_fails(self):
        """A recording with peak < -40 dBFS should fail."""
        n = 48000
        # Very quiet signal: -50 dBFS peak
        peak_linear = 10.0 ** (-50.0 / 20.0)
        recording = peak_linear * np.sin(
            2 * np.pi * 1000 * np.linspace(0, 1.0, n, endpoint=False))
        with pytest.raises(RuntimeError, match="Peak too low"):
            MeasurementSession._check_recording_integrity(
                recording, "Silent Ch")

    def test_clipping_recording_fails(self):
        """A recording with peak >= -1 dBFS should fail."""
        recording = self._make_recording(
            peak_dbfs=-0.5, noise_floor_dbfs=-60.0)
        with pytest.raises(RuntimeError, match="Peak too high"):
            MeasurementSession._check_recording_integrity(
                recording, "Clipping Ch")

    def test_high_dc_offset_fails(self):
        """A recording with DC offset > 0.01 should fail."""
        recording = self._make_recording(
            peak_dbfs=-20.0, dc_offset=0.05, noise_floor_dbfs=-60.0)
        with pytest.raises(RuntimeError, match="DC offset"):
            MeasurementSession._check_recording_integrity(
                recording, "DC Offset Ch")

    def test_noisy_recording_fails(self):
        """A recording with SNR < 20 dB should fail."""
        # Signal at -30 dBFS, noise floor at -35 dBFS => ~5 dB SNR
        recording = self._make_recording(
            peak_dbfs=-30.0, noise_floor_dbfs=-35.0)
        with pytest.raises(RuntimeError, match="SNR too low"):
            MeasurementSession._check_recording_integrity(
                recording, "Noisy Ch")


# ===================================================================
# R-3: Tests for _filter_gen_sync() delegation to generate_profile_filters()
# ===================================================================

# Test profiles (matching test_generate_profile_filters.py patterns)
_PROFILE_2WAY = {
    "name": "2-way test",
    "topology": "2way",
    "crossover": {"frequency_hz": 200, "slope_db_per_oct": 48},
    "speakers": {
        "sat_left": {
            "identity": "sat-id",
            "role": "satellite",
            "channel": 0,
            "filter_type": "highpass",
        },
        "sub1": {
            "identity": "sub-id",
            "role": "subwoofer",
            "channel": 2,
            "filter_type": "lowpass",
        },
    },
}

_IDENTITIES_2WAY = {
    "sat-id": {},
    "sub-id": {"mandatory_hpf_hz": 30},
}

_PROFILE_3WAY = {
    "name": "3-way test",
    "topology": "3way",
    "crossover": {"frequency_hz": [300, 2000], "slope_db_per_oct": 48},
    "speakers": {
        "bass": {
            "identity": "bass-id",
            "role": "fullrange",
            "channel": 0,
            "filter_type": "lowpass",
        },
        "mid": {
            "identity": "mid-id",
            "role": "midrange",
            "channel": 1,
            "filter_type": "bandpass",
        },
        "hf": {
            "identity": "hf-id",
            "role": "tweeter",
            "channel": 2,
            "filter_type": "highpass",
        },
    },
}

_IDENTITIES_3WAY = {
    "bass-id": {},
    "mid-id": {},
    "hf-id": {},
}

_PROFILE_4WAY = {
    "name": "4-way test",
    "topology": "4way",
    "crossover": {"frequency_hz": [80, 500, 3000], "slope_db_per_oct": 48},
    "speakers": {
        "sub": {
            "identity": "sub-id",
            "role": "subwoofer",
            "channel": 0,
            "filter_type": "lowpass",
        },
        "low_mid": {
            "identity": "lowmid-id",
            "role": "midrange",
            "channel": 1,
            "filter_type": "bandpass",
            "crossover_index": 0,
        },
        "high_mid": {
            "identity": "highmid-id",
            "role": "midrange",
            "channel": 2,
            "filter_type": "bandpass",
            "crossover_index": 1,
        },
        "hf": {
            "identity": "hf-id",
            "role": "tweeter",
            "channel": 3,
            "filter_type": "highpass",
        },
    },
}

_IDENTITIES_4WAY = {
    "sub-id": {"mandatory_hpf_hz": 30},
    "lowmid-id": {},
    "highmid-id": {},
    "hf-id": {},
}


def _run_filter_gen_sync(profile, identities, tmpdir,
                         profile_name="test-profile"):
    """Helper: build a MeasurementSession and call _filter_gen_sync().

    Mocks load_profile_with_identities, validate_and_raise, and
    generate_filter_chain_conf so we test the delegation logic without
    needing real YAML files on disk.

    *tmpdir* is passed as the client output_dir, which the session
    ignores (F-348/B1); the files land in session.run_dir.
    """
    session = _make_session(output_dir=tmpdir)
    session._config.profile_name = profile_name
    return _filter_gen_with_mocks(session, profile, identities)


def _filter_gen_with_mocks(session, profile, identities):
    """Call session._filter_gen_sync() with the profile loaders mocked."""
    def mock_load(name, profiles_dir=None, identities_dir=None):
        return profile, identities

    def mock_validate(*a, **kw):
        pass

    def mock_gen_conf(*a, **kw):
        return "# mock PW conf"

    with patch("config_generator.load_profile_with_identities",
                side_effect=mock_load), \
         patch("config_generator.validate_and_raise",
                side_effect=mock_validate), \
         patch("room_correction.pw_config_generator"
                ".generate_filter_chain_conf",
                side_effect=mock_gen_conf):
        return session._filter_gen_sync()


class TestFilterGenSync2Way:
    """_filter_gen_sync produces correct channels for a 2-way profile."""

    @pytest.fixture(autouse=True)
    def run(self, tmp_path):
        self.result = _run_filter_gen_sync(
            _PROFILE_2WAY, _IDENTITIES_2WAY, str(tmp_path))

    def test_produces_all_speaker_keys(self):
        assert set(self.result["channels"].keys()) == {"sat_left", "sub1"}

    def test_all_pass_true(self):
        assert self.result["all_pass"] is True

    def test_verification_count(self):
        assert len(self.result["verification"]) == 2

    def test_all_verifications_pass(self):
        for v in self.result["verification"]:
            assert v["all_pass"] is True
            assert v["d009_pass"] is True

    def test_wav_files_exist(self):
        for path in self.result["channels"].values():
            assert os.path.isfile(path)

    def test_crossover_freq_scalar(self):
        assert self.result["crossover_freq_hz"] == 200


class TestFilterGenSync3Way:
    """_filter_gen_sync produces correct channels for a 3-way profile
    including a bandpass mid driver (R-3 regression).
    """

    @pytest.fixture(autouse=True)
    def run(self, tmp_path):
        self.result = _run_filter_gen_sync(
            _PROFILE_3WAY, _IDENTITIES_3WAY, str(tmp_path))

    def test_produces_all_speaker_keys(self):
        assert set(self.result["channels"].keys()) == {"bass", "mid", "hf"}

    def test_bandpass_mid_present(self):
        """The mid channel (bandpass) must be in the output."""
        assert "mid" in self.result["channels"]

    def test_all_pass_true(self):
        assert self.result["all_pass"] is True

    def test_verification_count_matches_speakers(self):
        assert len(self.result["verification"]) == 3

    def test_all_d009_pass(self):
        for v in self.result["verification"]:
            assert v["d009_pass"] is True, f"{v['channel']} failed D-009"

    def test_bandpass_mid_filter_attenuates_outside_band(self):
        """Bandpass mid filter should attenuate at 20 Hz and 20 kHz."""
        import soundfile as sf
        path = self.result["channels"]["mid"]
        data, sr = sf.read(path, dtype="float64")
        spectrum = np.abs(np.fft.rfft(data))
        freqs = np.fft.rfftfreq(len(data), 1.0 / sr)
        # Find energy at 20 Hz and 20 kHz — should be well below passband
        idx_20 = np.argmin(np.abs(freqs - 20))
        idx_20k = np.argmin(np.abs(freqs - 20000))
        idx_1k = np.argmin(np.abs(freqs - 1000))
        # Passband (1 kHz) should be much stronger than stopbands
        assert spectrum[idx_1k] > spectrum[idx_20] * 10
        assert spectrum[idx_1k] > spectrum[idx_20k] * 10

    def test_crossover_freq_list(self):
        assert self.result["crossover_freq_hz"] == [300, 2000]

    def test_wav_files_exist(self):
        for path in self.result["channels"].values():
            assert os.path.isfile(path)


class TestFilterGenSync4Way:
    """_filter_gen_sync produces correct channels for a 4-way profile
    with two bandpass drivers (R-3 regression).
    """

    @pytest.fixture(autouse=True)
    def run(self, tmp_path):
        self.result = _run_filter_gen_sync(
            _PROFILE_4WAY, _IDENTITIES_4WAY, str(tmp_path))

    def test_produces_all_speaker_keys(self):
        assert set(self.result["channels"].keys()) == {
            "sub", "low_mid", "high_mid", "hf"}

    def test_both_bandpass_drivers_present(self):
        assert "low_mid" in self.result["channels"]
        assert "high_mid" in self.result["channels"]

    def test_all_pass_true(self):
        assert self.result["all_pass"] is True

    def test_verification_count_matches_speakers(self):
        assert len(self.result["verification"]) == 4

    def test_all_d009_pass(self):
        for v in self.result["verification"]:
            assert v["d009_pass"] is True, f"{v['channel']} failed D-009"

    def test_pw_conf_generated(self):
        assert os.path.isfile(self.result["pw_conf_path"])


# ===================================================================
# Spatial averaging wiring: _build_correction_filters() tests
# ===================================================================

_SIMPLE_PROFILE = {
    "name": "test",
    "topology": "2way",
    "crossover": {"frequency_hz": 200, "slope_db_per_oct": 48},
    "speakers": {
        "sat_left": {
            "identity": "sat-id", "role": "satellite",
            "channel": 0, "filter_type": "highpass",
        },
        "sub1": {
            "identity": "sub-id", "role": "subwoofer",
            "channel": 2, "filter_type": "lowpass",
        },
    },
}


class TestBuildCorrectionFiltersNoIRs:
    """Returns None when no impulse responses exist."""

    def test_returns_none(self):
        session = _make_session()
        assert session._build_correction_filters(_SIMPLE_PROFILE) is None


class TestBuildCorrectionFiltersSinglePosition:
    """positions=1: returns single IR per channel (no averaging)."""

    def test_returns_ir_directly(self):
        channels = [
            ChannelConfig(index=0, name="Left", speaker_key="sat_left"),
            ChannelConfig(index=2, name="Sub1", speaker_key="sub1"),
        ]
        session = _make_session(channels=channels, positions=1)
        # Simulate deconvolved impulse responses
        rec0 = np.random.randn(4096)
        rec2 = np.random.randn(4096)
        session._impulse_responses["ch0_pos0"] = rec0
        session._impulse_responses["ch2_pos0"] = rec2

        result = session._build_correction_filters(_SIMPLE_PROFILE)
        assert result is not None
        assert set(result.keys()) == {"sat_left", "sub1"}
        np.testing.assert_array_equal(result["sat_left"], rec0)
        np.testing.assert_array_equal(result["sub1"], rec2)

    def test_fallback_channel_index_mapping(self):
        """Without speaker_key, falls back to matching profile channel index."""
        channels = [
            ChannelConfig(index=0, name="Left"),
            ChannelConfig(index=2, name="Sub1"),
        ]
        session = _make_session(channels=channels, positions=1)
        rec0 = np.random.randn(4096)
        session._impulse_responses["ch0_pos0"] = rec0

        result = session._build_correction_filters(_SIMPLE_PROFILE)
        assert result is not None
        assert "sat_left" in result
        np.testing.assert_array_equal(result["sat_left"], rec0)


class TestBuildCorrectionFiltersMultiPosition:
    """positions>1: spatially averages across positions per channel."""

    def test_three_positions_produces_averaged_ir(self):
        np.random.seed(42)
        channels = [
            ChannelConfig(index=0, name="Left", speaker_key="sat_left"),
        ]
        session = _make_session(channels=channels, positions=3)

        # Simulate 3 position IRs — different random noise
        recs = [np.random.randn(4096) for _ in range(3)]
        for i, rec in enumerate(recs):
            session._impulse_responses[f"ch0_pos{i}"] = rec

        result = session._build_correction_filters(_SIMPLE_PROFILE)
        assert result is not None
        assert "sat_left" in result
        averaged = result["sat_left"]
        assert len(averaged) == 4096

    def test_averaged_differs_from_single(self):
        """Multi-position average should differ from any single position."""
        np.random.seed(123)
        channels = [
            ChannelConfig(index=0, name="Left", speaker_key="sat_left"),
        ]
        session = _make_session(channels=channels, positions=3)

        recs = [np.random.randn(4096) for _ in range(3)]
        for i, rec in enumerate(recs):
            session._impulse_responses[f"ch0_pos{i}"] = rec

        result = session._build_correction_filters(_SIMPLE_PROFILE)
        averaged = result["sat_left"]

        # Averaged result should not exactly equal any single recording
        for rec in recs:
            assert not np.allclose(averaged, rec, atol=1e-6)

    def test_two_channels_three_positions(self):
        """Both channels get spatially averaged independently."""
        np.random.seed(99)
        channels = [
            ChannelConfig(index=0, name="Left", speaker_key="sat_left"),
            ChannelConfig(index=2, name="Sub1", speaker_key="sub1"),
        ]
        session = _make_session(channels=channels, positions=3)

        for pos in range(3):
            session._impulse_responses[f"ch0_pos{pos}"] = np.random.randn(4096)
            session._impulse_responses[f"ch2_pos{pos}"] = np.random.randn(4096)

        result = session._build_correction_filters(_SIMPLE_PROFILE)
        assert result is not None
        assert set(result.keys()) == {"sat_left", "sub1"}
        assert len(result["sat_left"]) == 4096
        assert len(result["sub1"]) == 4096
        # The two channels should be different (different source data)
        assert not np.allclose(result["sat_left"], result["sub1"])

    def test_missing_position_irs_use_single(self):
        """If only one IR available despite positions>1, returns it directly."""
        channels = [
            ChannelConfig(index=0, name="Left", speaker_key="sat_left"),
        ]
        session = _make_session(channels=channels, positions=3)
        # Only 1 recording instead of 3 — single position, returns directly
        session._impulse_responses["ch0_pos0"] = np.random.randn(4096)

        result = session._build_correction_filters(_SIMPLE_PROFILE)
        assert result is not None
        assert "sat_left" in result


# ===================================================================
# GAP-1: Tests for deconvolution wiring in _run_measuring
# ===================================================================

class TestDeconvolutionWiring:
    """Verify deconvolution is called after each sweep recording.

    These are synchronous unit tests that verify the deconvolution path
    by directly calling the deconvolve function with synthetic sweep
    data, matching how _run_measuring now uses it.
    """

    def test_deconvolve_produces_finite_ir(self):
        """Deconvolution of a sweep recording produces a finite IR."""
        from room_correction.sweep import generate_log_sweep
        from room_correction.deconvolution import deconvolve

        sweep = generate_log_sweep(duration=0.5, sr=48000)
        # Simulate a simple room: delay + attenuation
        delay_samples = 240  # 5ms at 48kHz
        recording = np.zeros(len(sweep) + delay_samples)
        recording[delay_samples:delay_samples + len(sweep)] = sweep * 0.5
        ir = deconvolve(recording, sweep, sr=48000)
        assert np.all(np.isfinite(ir))
        assert len(ir) > 0
        assert np.max(np.abs(ir)) > 0

    def test_ir_peak_at_expected_delay(self):
        """Deconvolved IR should peak near the simulated delay."""
        from room_correction.sweep import generate_log_sweep
        from room_correction.deconvolution import deconvolve

        sweep = generate_log_sweep(duration=0.5, sr=48000)
        delay_samples = 480  # 10ms at 48kHz
        recording = np.zeros(len(sweep) + delay_samples + 1000)
        recording[delay_samples:delay_samples + len(sweep)] = sweep * 0.8
        ir = deconvolve(recording, sweep, sr=48000)
        peak_sample = int(np.argmax(np.abs(ir)))
        # Peak should be within 5ms of the expected delay
        assert abs(peak_sample - delay_samples) < 240

    def test_impulse_responses_dict_populated(self):
        """After deconvolution, _impulse_responses should have the same
        keys as _recordings (verifying the wiring pattern)."""
        session = _make_session(positions=1)
        # Simulate what _run_measuring does post-deconvolution
        from room_correction.sweep import generate_log_sweep
        from room_correction.deconvolution import deconvolve

        sweep = generate_log_sweep(duration=0.3, sr=48000)
        recording = np.copy(sweep) * 0.5  # trivial "room"
        ir = deconvolve(recording, sweep, sr=48000)

        key = "ch0_pos0"
        session._recordings[key] = recording
        session._impulse_responses[key] = ir

        # Both dicts should have the same key
        assert key in session._recordings
        assert key in session._impulse_responses
        assert len(session._impulse_responses[key]) > 0


class TestTimeAlignmentWiring:
    """Verify time alignment computation from deconvolved IRs."""

    def test_compute_delays_two_speakers(self):
        """Two speakers at different distances produce different delays."""
        from room_correction import time_align

        sr = 48000
        # Speaker 1: arrives at 5ms (240 samples)
        ir1 = np.zeros(4800)
        ir1[240] = 1.0
        # Speaker 2: arrives at 10ms (480 samples)
        ir2 = np.zeros(4800)
        ir2[480] = 1.0

        delays = time_align.compute_delays(
            {"Left": ir1, "Sub1": ir2}, sr=sr)

        # Sub1 is furthest (reference, delay=0)
        # Left gets delay to compensate
        assert delays["Sub1"] == 0.0
        assert delays["Left"] > 0
        # Expected: 5ms difference
        assert abs(delays["Left"] * 1000 - 5.0) < 1.0

    def test_delays_dict_stored_on_session(self):
        """Session stores time alignment delays dict after wiring."""
        session = _make_session(positions=1)
        assert session._time_alignment_delays == {}

        # Simulate what the wiring code does
        from room_correction import time_align
        ir1 = np.zeros(4800)
        ir1[240] = 1.0
        ir2 = np.zeros(4800)
        ir2[480] = 1.0
        session._impulse_responses["ch0_pos0"] = ir1
        session._impulse_responses["ch1_pos0"] = ir2

        repr_irs = {"Left": ir1, "Right": ir2}
        session._time_alignment_delays = time_align.compute_delays(
            repr_irs, sr=48000)

        assert "Left" in session._time_alignment_delays
        assert "Right" in session._time_alignment_delays
        assert session._time_alignment_delays["Right"] == 0.0

    def test_delays_to_samples_integer(self):
        """delays_to_samples returns integer sample counts."""
        from room_correction import time_align
        delays = {"Left": 0.005, "Sub1": 0.0}  # 5ms, 0ms
        samples = time_align.delays_to_samples(delays, sr=48000)
        assert samples["Left"] == 240
        assert samples["Sub1"] == 0
        assert isinstance(samples["Left"], int)


# ===================================================================
# GAP-5: Tests for verification sweep frequency response analysis
# ===================================================================

class TestVerificationFrequencyResponse:
    """Test the frequency response deviation computation used in _run_verify."""

    def test_flat_ir_has_zero_deviation(self):
        """A perfect dirac delta (flat response) should have ~0 deviation."""
        from room_correction import dsp_utils
        sr = 48000
        ir = np.zeros(48000)
        ir[0] = 1.0  # perfect dirac

        n_fft = dsp_utils.next_power_of_2(len(ir))
        freqs = np.fft.rfftfreq(n_fft, d=1.0 / sr)
        mag = np.abs(np.fft.rfft(ir, n=n_fft))
        mag_db = 20.0 * np.log10(np.maximum(mag, 1e-20))

        band_mask = (freqs >= 30.0) & (freqs <= 16000.0)
        band_db = mag_db[band_mask]
        mean_db = float(np.mean(band_db))
        deviation = band_db - mean_db
        max_dev = max(abs(float(np.max(deviation))), abs(float(np.min(deviation))))

        # Perfect dirac: deviation should be essentially zero
        assert max_dev < 0.01

    def test_room_mode_ir_has_large_deviation(self):
        """An IR with a strong room mode should show significant deviation."""
        from room_correction import dsp_utils
        sr = 48000
        # Create an IR with a strong 100 Hz resonance
        t = np.arange(48000) / sr
        ir = np.zeros(48000)
        ir[0] = 1.0
        # Add a decaying 100 Hz resonance
        ir += 0.5 * np.sin(2 * np.pi * 100 * t) * np.exp(-t * 10)

        n_fft = dsp_utils.next_power_of_2(len(ir))
        freqs = np.fft.rfftfreq(n_fft, d=1.0 / sr)
        mag = np.abs(np.fft.rfft(ir, n=n_fft))
        mag_db = 20.0 * np.log10(np.maximum(mag, 1e-20))

        band_mask = (freqs >= 30.0) & (freqs <= 16000.0)
        band_db = mag_db[band_mask]
        mean_db = float(np.mean(band_db))
        deviation = band_db - mean_db
        max_dev = max(abs(float(np.max(deviation))), abs(float(np.min(deviation))))

        # Room mode should cause > 3 dB deviation
        assert max_dev > 3.0

    def test_verify_pass_threshold(self):
        """Verify that 6 dB is the pass/fail threshold used in session."""
        # A near-flat IR should pass (< 6 dB deviation)
        from room_correction import dsp_utils
        sr = 48000
        ir = np.zeros(48000)
        ir[0] = 1.0
        # Add minor noise — still very flat
        rng = np.random.RandomState(42)
        ir[:100] += rng.randn(100) * 0.01

        n_fft = dsp_utils.next_power_of_2(len(ir))
        freqs = np.fft.rfftfreq(n_fft, d=1.0 / sr)
        mag = np.abs(np.fft.rfft(ir, n=n_fft))
        mag_db = 20.0 * np.log10(np.maximum(mag, 1e-20))

        band_mask = (freqs >= 30.0) & (freqs <= 16000.0)
        band_db = mag_db[band_mask]
        mean_db = float(np.mean(band_db))
        deviation = band_db - mean_db
        max_dev = max(abs(float(np.max(deviation))), abs(float(np.min(deviation))))

        # Should pass the 6 dB threshold
        assert max_dev <= 6.0


# ---------------------------------------------------------------------------
# _reload_convolver tests (QE gap — zero prior coverage)
# ---------------------------------------------------------------------------

class TestReloadConvolver:
    """Tests for MeasurementSession._reload_convolver().

    After F-221, this static method delegates to
    ``room_correction.deploy.reload_convolver()``.  Detailed behaviour
    (timeout, FileNotFoundError, etc.) is covered by
    ``test_deploy.py::TestReloadConvolver``.  Here we verify the
    delegation contract: correct arguments forwarded and return value
    propagated.
    """

    @patch("room_correction.deploy.reload_convolver")
    def test_delegates_with_defaults(self, mock_rc):
        """Default call forwards default node_name and timeout_s."""
        mock_rc.return_value = True
        MeasurementSession._reload_convolver()
        mock_rc.assert_called_once_with(
            node_name="pi4audio-convolver", timeout_s=5.0,
        )

    @patch("room_correction.deploy.reload_convolver")
    def test_delegates_custom_args(self, mock_rc):
        """Custom node_name and timeout_s are forwarded."""
        mock_rc.return_value = True
        MeasurementSession._reload_convolver(
            node_name="my-conv", timeout_s=2.0,
        )
        mock_rc.assert_called_once_with(
            node_name="my-conv", timeout_s=2.0,
        )

    @patch("room_correction.deploy.reload_convolver")
    def test_failure_does_not_raise(self, mock_rc):
        """When reload_convolver returns False, _reload_convolver doesn't raise."""
        mock_rc.return_value = False
        # Should not raise
        MeasurementSession._reload_convolver()


# ===================================================================
# F-348 (PO c06db0a8 item 2): a session run is measure only
# ===================================================================

class TestMeasureOnlyRun:
    """A run stops after filter generation and never deploys.

    AE b08bae03 NB1/NB2, Architect eefb0c27 D4: the real deploy code runs
    (no dry_run), with the coeffs and conf.d dirs redirected to temp dirs.
    On normal end, abort and error there is no deploy_filters or
    deploy_pw_config call, no file in either dir and no convolver reload.
    Re-chaining deploy in _run_deploy makes every case fail.
    """

    @pytest.fixture
    def env(self, tmp_path, monkeypatch):
        import app.measurement.session as sess
        sess._ensure_rc_path()
        import room_correction.deploy as rc_deploy
        from room_correction.export import CHANNEL_FILENAMES

        out = tmp_path / "out"
        coeffs = tmp_path / "coeffs"
        conf = tmp_path / "pipewire.conf.d"
        for d in (out, coeffs, conf):
            d.mkdir()
        for name in CHANNEL_FILENAMES.values():
            (out / name).write_bytes(b"RIFF")
        monkeypatch.setenv("PI4AUDIO_COEFFS_DIR", str(coeffs))
        monkeypatch.setenv("PI4AUDIO_PW_CONF_DIR", str(conf))
        monkeypatch.setattr(sess, "_MOCK_MODE", False)

        # Spies around the real functions. The defaults were bound at
        # import, so the temp dirs are passed explicitly.
        real_filters = rc_deploy.deploy_filters
        # F-348: deploy_pw_config is gone; a spy on the name still proves
        # nothing calls it (raising=False adds the attribute for the test).
        spies = {
            "deploy_filters": MagicMock(side_effect=lambda *a, **kw: real_filters(
                *a, **{**kw, "coeffs_dir": str(coeffs)})),
            "deploy_pw_config": MagicMock(),
            "reload_convolver": MagicMock(return_value=True),
        }
        for name, spy in spies.items():
            monkeypatch.setattr(rc_deploy, name, spy, raising=False)
        return {"out": out, "coeffs": coeffs, "conf": conf, "spies": spies}

    @staticmethod
    def _run(env, mock=False, after_deploy=None):
        """Run a session whose stages up to filter gen are stubs.

        after_deploy(session) runs once _run_deploy has returned, before
        the real _run_verify, so a re-chained deploy has already happened.
        """
        sent = []

        async def ws(msg):
            sent.append(msg)

        def stage(state):
            async def run_stage(self):
                self._transition(state)
                self._is_mock = mock
            return run_stage

        async def filter_gen(self):
            self._transition(MeasurementState.FILTER_GEN)
            self._filter_gen_result = {
                "output_dir": str(env["out"]), "all_pass": True,
                "pw_conf_content": "# filter-chain\n",
                "verification": [{"channel": "sat_left", "all_pass": True}],
                "channels": ["sat_left"],
            }

        real_verify = MeasurementSession._run_verify

        async def verify(self):
            if after_deploy:
                after_deploy(self)
            await real_verify(self)

        session = MeasurementSession(
            config=SessionConfig(channels=[ChannelConfig(index=0, name="L")]),
            ws_broadcast=ws, sd_override=object())
        stages = {
            "_check_profile_crossover": lambda self: None,
            "_run_setup": stage(MeasurementState.SETUP),
            "_run_gain_cal": stage(MeasurementState.GAIN_CAL),
            "_run_measuring": stage(MeasurementState.MEASURING),
            "_run_filter_gen": filter_gen,
            "_run_verify": verify,
        }
        with patch.multiple(MeasurementSession, **stages):
            asyncio.run(session.run())
        return session, sent

    @staticmethod
    def _assert_nothing_deployed(env, sent):
        for name, spy in env["spies"].items():
            assert not spy.called, name
        assert list(env["coeffs"].iterdir()) == []
        assert list(env["conf"].iterdir()) == []
        skipped = [m for m in sent if m.get("type") == "deploy_progress"]
        assert skipped == [{"type": "deploy_progress", "phase": "skipped",
                            "message": _MEASURE_ONLY_MSG}]
        assert _MEASURE_ONLY_MSG == ("Measure only for now: installing filters from a measurement "
                                     "comes with a later update (US-174d).")   # UX r4 §6

    @pytest.mark.parametrize("mock", [False, True], ids=["real", "mock"])
    def test_normal_end(self, env, mock):
        session, sent = self._run(env, mock=mock)
        assert session.state == MeasurementState.COMPLETE
        self._assert_nothing_deployed(env, sent)
        verify = [m for m in sent if m.get("type") == "verify_progress"]
        assert [(m["phase"], m["message"]) for m in verify] == [
            ("skipped", _MEASURE_ONLY_MSG)]
        assert verify[0]["verification"] == [
            {"channel": "sat_left", "all_pass": True}]

    def test_abort(self, env):
        """Abort at the next checkpoint (CP-7) after the deploy stage."""
        session, sent = self._run(
            env, after_deploy=lambda s: s.request_abort("test abort"))
        assert session.state == MeasurementState.ABORTED
        self._assert_nothing_deployed(env, sent)
        assert not [m for m in sent if m.get("type") == "verify_progress"]

    def test_error(self, env):
        """An error after the deploy stage ends the run in ERROR."""
        def fail(_session):
            raise RuntimeError("test error")
        session, sent = self._run(env, after_deploy=fail)
        assert session.state == MeasurementState.ERROR
        self._assert_nothing_deployed(env, sent)
        assert not [m for m in sent if m.get("type") == "verify_progress"]


# ===================================================================
# F-348/B1 (Architect a49947b8): the client output_dir is never written
# ===================================================================

def _snapshot(root):
    """Map each path under root (links not followed) to its content hash."""
    snap = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            path = os.path.join(dirpath, name)
            rel = os.path.relpath(path, root)
            if os.path.islink(path):
                snap[rel] = "link:" + os.readlink(path)
            elif os.path.isfile(path):
                with open(path, "rb") as f:
                    snap[rel] = hashlib.sha256(f.read()).hexdigest()
            else:
                snap[rel] = "dir"
    return snap


class TestMeasurementOutputDir:
    """Writes land only in a fresh run dir under the service-owned base.

    The client output_dir is ignored, even when it names the conf.d or
    coeffs dir or a dir with planted symlinks. A base that is a symlink
    into, or lies under, a PipeWire/coeffs dir, or is not private to this
    uid, is refused before anything is written.
    """

    @pytest.fixture
    def dirs(self, tmp_path, monkeypatch):
        coeffs = tmp_path / "coeffs"
        conf = tmp_path / "pipewire.conf.d"
        for d in (coeffs, conf):
            d.mkdir()
            (d / "sentinel").write_bytes(b"live")
        monkeypatch.setenv("PI4AUDIO_COEFFS_DIR", str(coeffs))
        monkeypatch.setenv("PI4AUDIO_PW_CONF_DIR", str(conf))
        before = {d: _snapshot(d) for d in (coeffs, conf)}
        return {"coeffs": coeffs, "conf": conf, "before": before}

    @staticmethod
    def _assert_untouched(dirs):
        for d, snap in dirs["before"].items():
            assert _snapshot(d) == snap, d

    @staticmethod
    def _gen(output_dir=None):
        kwargs = {} if output_dir is None else {"output_dir": str(output_dir)}
        session = _make_session(**kwargs)
        session._config.profile_name = "test-profile"
        result = _filter_gen_with_mocks(session, _PROFILE_2WAY, _IDENTITIES_2WAY)
        return session, result

    @staticmethod
    def _assert_in_run_dir(session, result):
        base = os.path.realpath(_measurement_base_dir())
        run_dir = session.run_dir
        assert os.path.dirname(run_dir) == base
        assert os.path.basename(run_dir).startswith("run-")
        assert os.stat(run_dir).st_mode & 0o777 == 0o700
        assert result["output_dir"] == run_dir
        written = set(os.listdir(run_dir))
        # F-348 (Arch N1): a non-deployable reference, never a *.conf.
        assert "30-filter-chain-convolver.conf.reference" in written
        assert not any(n.endswith(".conf") for n in written)
        for path in result["channels"].values():
            assert os.path.dirname(path) == run_dir
            assert os.path.isfile(path)
        assert len(written) == len(result["channels"]) + 1

    def test_default_run_writes_only_in_run_dir(self, dirs):
        session, result = self._gen()
        self._assert_in_run_dir(session, result)
        base = os.path.realpath(_measurement_base_dir())
        assert os.listdir(base) == [os.path.basename(session.run_dir)]
        self._assert_untouched(dirs)

    def test_second_session_gets_new_run_dir(self, dirs):
        first, _ = self._gen()
        second, result = self._gen()
        assert first.run_dir != second.run_dir
        self._assert_in_run_dir(second, result)
        self._assert_untouched(dirs)

    @pytest.mark.parametrize("target", ["conf", "coeffs"])
    def test_client_dir_ignored(self, dirs, target, caplog):
        with caplog.at_level("WARNING", logger="app.measurement.session"):
            session, result = self._gen(dirs[target])
        assert "ignored, F-348/B1" in caplog.text
        self._assert_in_run_dir(session, result)
        self._assert_untouched(dirs)

    def test_client_dir_with_planted_symlinks_ignored(self, dirs, tmp_path):
        """SecSpec S1: a dir whose entries link into conf.d is not used."""
        planted = tmp_path / "planted"
        planted.mkdir()
        (planted / "impulse_responses").symlink_to(dirs["conf"])
        (planted / "30-filter-chain-convolver.conf").symlink_to(
            dirs["conf"] / "30-filter-chain-convolver.conf")
        before = _snapshot(planted)
        session, result = self._gen(planted)
        self._assert_in_run_dir(session, result)
        assert _snapshot(planted) == before
        self._assert_untouched(dirs)

    def test_client_dir_dotdot_into_conf_ignored(self, dirs):
        base = _measurement_base_dir()
        sneaky = os.path.join(base, os.path.relpath(dirs["conf"], base))
        session, result = self._gen(sneaky)
        self._assert_in_run_dir(session, result)
        self._assert_untouched(dirs)

    def test_base_dir_is_never_reused_with_planted_symlinks(self, dirs):
        """A link planted in the base dir is not followed by any write."""
        base = _measurement_base_dir()
        os.makedirs(base, mode=0o700)
        os.symlink(dirs["conf"] / "30-filter-chain-convolver.conf",
                   os.path.join(base, "30-filter-chain-convolver.conf"))
        os.symlink(dirs["conf"], os.path.join(base, "impulse_responses"))
        session, result = self._gen()
        self._assert_in_run_dir(session, result)
        self._assert_untouched(dirs)

    def test_run_dir_is_read_only(self, dirs):
        session, _ = self._gen()
        with pytest.raises(AttributeError):
            session.run_dir = str(dirs["conf"])
        with pytest.raises(AttributeError):
            session.config.run_dir = str(dirs["conf"])
        self._assert_untouched(dirs)

    @staticmethod
    def _assert_refused(dirs):
        """Refused when the config is built (SecSpec NB1: before routes.py
        connects the signal-gen client), with no run dir or file created.
        The conf.d and coeffs snapshots include dirs, so a dir that makedirs
        created inside a target also fails (SecSpec NB2).
        """
        def files(snap):
            return {k: v for k, v in snap.items() if v != "dir"}
        state = os.environ["XDG_STATE_HOME"]
        before = _snapshot(state)
        with pytest.raises(ValueError, match="F-348/B1"):
            SessionConfig(channels=[ChannelConfig(index=0, name="L")])
        after = _snapshot(state)
        assert files(after) == files(before)
        assert not [k for k in after if os.path.basename(k).startswith("run-")]
        TestMeasurementOutputDir._assert_untouched(dirs)

    def test_base_symlink_into_conf_refused(self, dirs):
        base = _measurement_base_dir()
        os.makedirs(os.path.dirname(base))
        os.symlink(dirs["conf"], base)
        self._assert_refused(dirs)

    def test_base_parent_symlink_into_conf_refused(self, dirs):
        """SecSpec NB2: makedirs would follow the link and create
        conf.d/measurement; the deny check runs before it."""
        parent = os.path.dirname(_measurement_base_dir())
        os.makedirs(os.path.dirname(parent))
        os.symlink(dirs["conf"], parent)
        self._assert_refused(dirs)
        assert not os.path.exists(dirs["conf"] / "measurement")

    def test_base_under_pipewire_config_refused(self, dirs, tmp_path,
                                                monkeypatch):
        home = tmp_path / "home"
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv(
            "XDG_STATE_HOME", str(home / ".config" / "pipewire" / "state"))
        self._assert_refused(dirs)

    def test_base_group_writable_refused(self, dirs):
        base = _measurement_base_dir()
        os.makedirs(base)
        os.chmod(base, 0o770)
        self._assert_refused(dirs)

    def test_base_world_writable_refused(self, dirs):
        base = _measurement_base_dir()
        os.makedirs(base)
        os.chmod(base, 0o707)
        self._assert_refused(dirs)

    def test_base_owned_by_other_uid_refused(self, dirs, monkeypatch):
        os.makedirs(_measurement_base_dir(), mode=0o700)
        uid = os.getuid()
        monkeypatch.setattr(os, "getuid", lambda: uid + 1)
        self._assert_refused(dirs)


# ---------------------------------------------------------------------------
# F-631: the session names the failed verification check, with its value
# ---------------------------------------------------------------------------

from app.measurement import session as _session_mod  # noqa: E402
from room_correction.verify import VerificationResult  # noqa: E402


def _vr(name, passed, message, **details):
    return VerificationResult(name, passed, message, details)


_D009_OK = _vr("D-009 Gain Limit", True, "Max gain: -0.60dB at 80.0Hz (limit: -0.5dB)",
               max_gain_db=-0.6, max_gain_freq=80.0)
_MP_OK = _vr("Minimum Phase", True, "ok", energy_ratio=0.99, peak_index=12, peak_fraction=0.0007)
_FMT_OK = _vr("Format", True, "Format OK", taps=16384, sr=48000)


class TestF631CheckFailures:

    def test_all_pass_has_no_failures(self):
        assert _session_mod.check_failures(_D009_OK, _MP_OK, _FMT_OK) == []

    def test_min_phase_names_value_and_limits(self):
        mp = _vr("Minimum Phase", False, "x", energy_ratio=0.623, peak_index=4410,
                 peak_fraction=0.2692)
        assert _session_mod.check_failures(_D009_OK, mp, _FMT_OK) == [
            "minimum phase: energy in the first half 62.3% (needs > 90%), peak at "
            "sample 4410 = 26.9% of the length (needs < 10%)"]

    def test_min_phase_without_details_uses_the_message(self):
        mp = _vr("Minimum Phase", False, "Filter has near-zero energy")
        assert _session_mod.check_failures(_D009_OK, mp, _FMT_OK) == [
            "minimum phase: Filter has near-zero energy"]

    def test_d009_and_format_carry_their_messages(self):
        d = _vr("D-009 Gain Limit", False, "Max gain: 0.42dB at 31.2Hz (limit: -0.5dB)",
                max_gain_db=0.42, max_gain_freq=31.2)
        f = _vr("Format", False, "Tap count 8192 != expected 16384")
        assert _session_mod.check_failures(d, _MP_OK, f) == [
            "D-009: Max gain: 0.42dB at 31.2Hz (limit: -0.5dB)",
            "format: Tap count 8192 != expected 16384"]

    def test_failure_text_lists_every_failed_channel(self):
        text = _session_mod.verification_failure_text([
            {"channel": "sat_left", "all_pass": False, "failures": ["minimum phase: A"]},
            {"channel": "sub1", "all_pass": True, "failures": []},
            {"channel": "sat_right", "all_pass": False, "failures": ["D-009: B", "format: C"]},
        ])
        assert text == ("Filter verification failed: sat_left: minimum phase: A | "
                        "sat_right: D-009: B; format: C")

    def test_failure_text_without_details(self):
        assert _session_mod.verification_failure_text([]) == "Filter verification failed"


class TestF631FilterGenLogsTheFailure:
    """A failing min-phase check on one channel: the result, the log and the
    session error name the channel, the check and the measured value."""

    @pytest.fixture()
    def failing(self, tmp_path, caplog):
        import room_correction.verify as rv
        real = rv.verify_minimum_phase
        calls = []

        def fake(path):
            calls.append(path)
            if "sat_left" in os.path.basename(path):
                return _vr("Minimum Phase", False, "x", energy_ratio=0.5,
                           peak_index=3000, peak_fraction=0.1831)
            return real(path)

        caplog.set_level("ERROR", logger=_session_mod.log.name)
        with patch("room_correction.verify.verify_minimum_phase", side_effect=fake):
            result = _run_filter_gen_sync(_PROFILE_2WAY, _IDENTITIES_2WAY, str(tmp_path))
        return result, caplog

    def test_result_carries_the_values(self, failing):
        result, _ = failing
        assert result["all_pass"] is False
        v = {x["channel"]: x for x in result["verification"]}
        left = v["sat_left"]
        assert left["min_phase_pass"] is False
        assert left["min_phase_energy_ratio"] == 0.5
        assert left["min_phase_peak_index"] == 3000
        assert left["min_phase_peak_fraction"] == 0.1831
        assert left["failures"] == [
            "minimum phase: energy in the first half 50.0% (needs > 90%), peak at "
            "sample 3000 = 18.3% of the length (needs < 10%)"]
        assert v["sub1"]["all_pass"] is True and v["sub1"]["failures"] == []
        assert v["sub1"]["d009_peak_freq_hz"] is not None
        assert v["sub1"]["format_message"] == "Format OK"

    def test_log_names_channel_check_and_value(self, failing):
        _, caplog = failing
        # The fixture ran the filter-gen, so its records are the SETUP phase's.
        lines = [r.getMessage() for r in caplog.get_records("setup")
                 if r.getMessage().startswith("Filter verification FAILED")]
        assert lines == [
            "Filter verification FAILED: channel sat_left, minimum phase: energy in "
            "the first half 50.0% (needs > 90%), peak at sample 3000 = 18.3% of the "
            "length (needs < 10%)"]

    def test_session_error_names_the_failure(self, failing):
        result, _ = failing
        session = _make_session()
        prev = next(st for st, nxt in _session_mod._TRANSITIONS.items()
                    if MeasurementState.FILTER_GEN in nxt)
        session._state = prev
        with patch.object(session, "_filter_gen_sync", return_value=result):
            with pytest.raises(RuntimeError) as exc:
                asyncio.run(session._run_filter_gen())
        assert str(exc.value) == (
            "Filter verification failed: sat_left: minimum phase: energy in the "
            "first half 50.0% (needs > 90%), peak at sample 3000 = 18.3% of the "
            "length (needs < 10%)")


# ---------------------------------------------------------------------------
# F-631 fix (AE): the session corrects the measured IRs with THE shared step
# ---------------------------------------------------------------------------

class TestF631SessionUsesTheSharedCorrection:
    """The (averaged) IRs are measurements: the session passes the shared
    correction step's FIRs, not the raw IRs, to generate_profile_filters,
    and still saves the raw IRs (Filters > Generate reads them)."""

    def test_corrections_not_raw_irs(self, tmp_path):
        import soundfile as sf
        import room_correction.generate_profile_filters as gpf
        rng = np.random.default_rng(7)
        raw = {"sat_left": rng.standard_normal(20000) * np.exp(-np.arange(20000) / 2000),
               "sub1": rng.standard_normal(20000) * np.exp(-np.arange(20000) / 4000)}
        calls, seen = [], {}

        def fake_correction(ir, band, target_curve="flat", n_taps=16384, sr=48000,
                            max_cut_db=18.0):
            calls.append((len(ir), tuple(band), target_curve, n_taps, sr))
            fir = np.zeros(n_taps)
            fir[0] = 0.5
            return fir, -12.0

        real_gpf = gpf.generate_profile_filters

        def spy_gpf(*a, **kw):
            seen.update(kw.get("correction_filters") or {})
            return real_gpf(*a, **kw)

        session = _make_session(output_dir=str(tmp_path))
        session._config.profile_name = "test-profile"
        with patch.object(session, "_build_correction_filters", return_value=raw), \
             patch("room_correction.correction.correction_for_speaker",
                   side_effect=fake_correction), \
             patch("room_correction.generate_profile_filters.generate_profile_filters",
                   side_effect=spy_gpf):
            _filter_gen_with_mocks(session, _PROFILE_2WAY, _IDENTITIES_2WAY)

        bands = {c[1] for c in calls}
        assert len(calls) == 2
        assert bands == {(400.0, 4000.0), (30.0, 150.0)}     # highpass, lowpass
        assert all(c[2] == _PROFILE_2WAY.get("target_curve", "flat") for c in calls)
        assert set(seen) == {"sat_left", "sub1"}
        for k, fir in seen.items():
            assert fir[0] == 0.5 and not np.any(fir[1:])     # the correction, not the IR
        saved, _ = sf.read(os.path.join(session.run_dir, "impulse_responses",
                                        "ir_sat_left.wav"), dtype="float64")
        assert np.allclose(saved[:len(raw["sat_left"])], raw["sat_left"], atol=1e-5)

    def test_crossover_only_without_irs(self, tmp_path):
        session = _make_session(output_dir=str(tmp_path))
        session._config.profile_name = "test-profile"
        with patch.object(session, "_build_correction_filters", return_value=None), \
             patch("room_correction.correction.correction_for_speaker") as corr:
            result = _filter_gen_with_mocks(session, _PROFILE_2WAY, _IDENTITIES_2WAY)
        corr.assert_not_called()
        assert result["all_pass"] is True


# ---------------------------------------------------------------------------
# F-631 (AE): measure the ACTIVE profile by default; no hard-coded fallback
# ---------------------------------------------------------------------------

class TestF631ActiveProfile:

    def test_no_hard_coded_default_any_more(self):
        assert not hasattr(_session_mod, "_DEFAULT_PROFILE_NAME")

    def test_active_profile_is_the_loaded_generations(self, tmp_path, monkeypatch):
        (tmp_path / "g5").mkdir()
        (tmp_path / "g5" / "meta.json").write_text('{"profile": "pa-2way-80hz-s218"}')
        marker = tmp_path / "loaded"
        monkeypatch.setenv("MUGGE_COEFFS_DIR", str(tmp_path))
        monkeypatch.setenv("MUGGE_COEFFS_LOADED", str(marker))
        assert _session_mod.active_profile_name() is None          # nothing loaded
        marker.write_text("g5\n")
        assert _session_mod.active_profile_name() == "pa-2way-80hz-s218"
        (tmp_path / "g5" / "meta.json").write_text('{"profile": null}')
        assert _session_mod.active_profile_name() is None          # names none

    def test_session_without_a_profile_refuses(self, tmp_path):
        session = _make_session(output_dir=str(tmp_path))
        assert session._config.profile_name is None
        with pytest.raises(RuntimeError) as exc:
            session._session_profile_name()
        assert str(exc.value) == _session_mod.NO_ACTIVE_PROFILE_TEXT


class TestF631StartRouteProfile:
    """POST /measurement/start: the chosen profile, else the active one, else
    a clear refusal before any audio action."""

    BODY = {"channels": [{"index": 0, "name": "Left", "target_spl_db": 75.0,
                          "thermal_ceiling_dbfs": -20.0}],
            "positions": 1, "sweep_duration_s": 0.5, "sweep_level_dbfs": -20.0,
            "hard_limit_spl_db": 84.0, "umik_sensitivity_dbfs_to_spl": 121.4}

    def test_no_choice_and_no_active_profile_is_refused(self, client, monkeypatch):
        monkeypatch.setattr(_session_mod, "active_profile_name", lambda: None)
        r = client.post("/api/v1/measurement/start", json=self.BODY)
        assert r.status_code == 409
        assert r.json() == {"error": "no_active_profile",
                            "detail": _session_mod.NO_ACTIVE_PROFILE_TEXT}
        assert client.get("/api/v1/measurement/status").json()["state"] != "setup"

    def test_no_choice_measures_the_active_profile(self, client, monkeypatch):
        monkeypatch.setattr(_session_mod, "active_profile_name",
                            lambda: "2way-80hz-sealed")
        r = client.post("/api/v1/measurement/start", json=self.BODY)
        assert r.status_code == 200, r.text
        from app.main import app
        mm = app.state.mode_manager
        s = mm.measurement_session or mm.last_completed_session
        assert s._config.profile_name == "2way-80hz-sealed"

    def test_a_chosen_profile_is_kept(self, client, monkeypatch):
        def boom():
            raise AssertionError("the active profile must not be read")
        monkeypatch.setattr(_session_mod, "active_profile_name", boom)
        r = client.post("/api/v1/measurement/start",
                        json={**self.BODY, "profile_name": "2way-80hz-sealed"})
        assert r.status_code == 200, r.text


def test_f637_active_profile_endpoint(client, monkeypatch):
    monkeypatch.setattr(_session_mod, "active_profile_name", lambda: "pa-2way-80hz-s218")
    assert client.get("/api/v1/measurement/active-profile").json() == {
        "profile": "pa-2way-80hz-s218"}
    monkeypatch.setattr(_session_mod, "active_profile_name", lambda: None)
    assert client.get("/api/v1/measurement/active-profile").json() == {"profile": None}


def test_f637_refusal_text_is_the_ux_text():
    """UX (F-637), verbatim: the server's 409 detail; the wizard's own
    sentence is checked in test_f637_profile_preselect.py."""
    assert _session_mod.NO_ACTIVE_PROFILE_TEXT == (
        "No active speaker profile. Activate a profile in Config > Speakers "
        "first, or choose the profile to measure.")
