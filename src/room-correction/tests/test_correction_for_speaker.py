"""F-631: THE shared correction step (correction.correction_for_speaker).

AE: one function for the venue pipeline and the measurement session:
normalize_ir_level over the speaker's reference band, then
generate_correction_filter with the target curve and the 18-dB cut cap.
The venue pipeline's output must stay byte-identical. Reference bands:
highpass 400-4000, lowpass 30-150, fullrange 400-4000, bandpass one octave
around the geometric centre of its crossover band, clipped to that band.
"""

import math

import numpy as np
import pytest

from room_correction import correction as rc
from room_correction import venue_pipeline as vp

SR = 48000
N_TAPS = 16384


def _room_ir(seed=3, n=24000, delay=480):
    rng = np.random.default_rng(seed)
    ir = np.zeros(n)
    ir[delay] = 0.05                                   # direct sound, quiet
    tail = rng.standard_normal(n - delay - 1) * np.exp(-np.arange(n - delay - 1) / 2400.0)
    ir[delay + 1:] = 0.01 * tail
    return ir


def test_equals_normalize_then_generate():
    ir = _room_ir()
    band = rc.REFERENCE_BANDS_HZ["lowpass"]
    fir, level = rc.correction_for_speaker(ir, band, target_curve="flat",
                                           n_taps=N_TAPS, sr=SR)
    normalized, want_level = rc.normalize_ir_level(ir, band, sr=SR)
    want = rc.generate_correction_filter(normalized, target_curve_name="flat",
                                         n_taps=N_TAPS, sr=SR, max_cut_db=18.0)
    assert np.array_equal(fir, want)
    assert level == want_level
    assert rc.MAX_CUT_DB == 18.0


def test_venue_pipeline_keeps_its_bands_and_cap():
    assert vp.REFERENCE_BANDS_HZ == {"highpass": (400.0, 4000.0), "lowpass": (30.0, 150.0)}
    assert vp.MAX_CUT_DB == 18.0


@pytest.mark.parametrize("filter_type, band", [
    ("highpass", (400.0, 4000.0)), ("lowpass", (30.0, 150.0)), ("fullrange", (400.0, 4000.0))])
def test_reference_band_by_type(filter_type, band):
    prof = {"speakers": {"s": {"filter_type": filter_type}}}
    assert rc.speaker_reference_band(prof, "s") == band


def test_bandpass_band_is_one_octave_around_the_centre():
    prof = {"crossover": {"frequency_hz": [300, 2000]},
            "speakers": {"mid": {"filter_type": "bandpass"}}}
    lo, hi = rc.speaker_reference_band(prof, "mid")
    c = math.sqrt(300 * 2000)
    assert lo == pytest.approx(c / math.sqrt(2)) and hi == pytest.approx(c * math.sqrt(2))
    assert hi / lo == pytest.approx(2.0)               # one octave


def test_bandpass_band_is_clipped_to_a_narrow_crossover_band():
    assert rc.bandpass_reference_band(500.0, 600.0) == (500.0, 600.0)


def test_unknown_filter_type_raises():
    with pytest.raises(ValueError, match="no level reference band"):
        rc.speaker_reference_band({"speakers": {"s": {"filter_type": "weird"}}}, "s")
