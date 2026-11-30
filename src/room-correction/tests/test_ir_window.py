"""F-636: the measured IR is windowed around its direct sound (AE 3b69ca69 (b)).

The session used to keep the first 1 s of the deconvolution of a recording
trimmed by a fixed 0.5 s pre-roll. pw-record writes from its process start,
~1 s before its link, so the direct sound landed past that window and the
saved IR was leakage only (-80.7 dBFS in CI 46397815465).

These tests drive extract_ir_windowed with a synthetic room:
  - AE: a capture that starts 1 s later (or earlier) than assumed gives the
    same IR peak within 0.1 dB as one with no extra lead;
  - QE (dd16f10c): the direct-sound arrival index is inside the IR window
    with margin, and the IR peak stands >= 40 dB above the RMS of its last
    25 % (the same relative SNR check as test_ir_has_room_characteristics);
  - the old fixed window really fails on the same input (negative control).
"""

import os
import sys

import numpy as np
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from room_correction import deconvolution, sweep  # noqa: E402

SR = 48000
SNR_MIN_DB = 40.0
TAIL_FRACTION = 0.25


def _room_ir(direct_delay_s=0.0097, gain=0.3):
    """A direct sound at 3.33 m (9.7 ms) plus two reflections and a decay."""
    n = int(0.4 * SR)
    ir = np.zeros(n)
    d = int(direct_delay_s * SR)
    ir[d] = gain
    ir[d + int(0.004 * SR)] = 0.4 * gain
    ir[d + int(0.011 * SR)] = -0.25 * gain
    rng = np.random.default_rng(7)
    t = np.arange(n - d) / SR
    ir[d:] += gain * 0.02 * rng.standard_normal(n - d) * np.exp(-t / 0.08)
    return ir


def _capture(lead_s, noise_dbfs=-90.0, seed=1):
    """A capture: lead_s of silence, then the sweep through the room, a tail."""
    s = sweep.generate_log_sweep(duration=2.0)
    s *= 0.1 / np.max(np.abs(s))
    room = _room_ir()
    wet = np.convolve(s, room)
    lead = int(lead_s * SR)
    rec = np.concatenate([np.zeros(lead), wet, np.zeros(int(0.5 * SR))])
    rng = np.random.default_rng(seed)
    rec += 10 ** (noise_dbfs / 20) * rng.standard_normal(len(rec))
    return rec, s


def _peak_db(ir):
    return 20 * np.log10(np.max(np.abs(ir)))


def _snr_db(ir):
    tail = ir[int(len(ir) * (1 - TAIL_FRACTION)):]
    return _peak_db(ir) - 20 * np.log10(np.sqrt(np.mean(tail ** 2)))


@pytest.mark.parametrize("extra_lead_s", [1.0, 1.3])
def test_late_capture_start_gives_the_same_ir_peak(extra_lead_s):
    rec0, s = _capture(0.5)
    rec1, _ = _capture(0.5 + extra_lead_s)
    ir0, info0 = deconvolution.extract_ir_windowed(rec0, s, sr=SR)
    ir1, info1 = deconvolution.extract_ir_windowed(rec1, s, sr=SR)
    assert abs(_peak_db(ir0) - _peak_db(ir1)) <= 0.1, (_peak_db(ir0), _peak_db(ir1))
    # The window follows the direct sound: the arrival moved by the lead.
    shift = info1["peak_index"] - info0["peak_index"]
    assert abs(shift - extra_lead_s * SR) <= 1, (shift, info0, info1)


@pytest.mark.parametrize("lead_s", [0.0, 0.5, 1.5])
def test_direct_sound_is_inside_the_window_with_margin(lead_s):
    rec, s = _capture(lead_s)
    ir, info = deconvolution.extract_ir_windowed(rec, s, sr=SR, ir_duration_s=1.0)
    margin = int(round(deconvolution.PRE_PEAK_MS * 1e-3 * SR))
    assert len(ir) == SR
    # The direct sound sits the pre-peak margin into the window (or at its
    # own index when it arrives sooner than the margin).
    assert info["peak_in_window"] == min(margin, info["peak_index"])
    assert int(np.argmax(np.abs(ir))) == info["peak_in_window"]
    # ... and far from the end of the window.
    assert info["peak_in_window"] < len(ir) - int(0.5 * SR)
    assert _snr_db(ir) >= SNR_MIN_DB, _snr_db(ir)


def test_the_old_fixed_window_fails_on_a_late_capture():
    """Negative control: the CI case, reproduced with deconvolve()."""
    rec, s = _capture(1.5)
    trimmed = rec[int(0.5 * SR):]          # the session's fixed pre-roll trim
    old = deconvolution.deconvolve(trimmed, s, sr=SR, ir_duration_s=1.0)
    new, _ = deconvolution.extract_ir_windowed(rec, s, sr=SR)
    assert _snr_db(old) < SNR_MIN_DB, "the old window was not cut: the test proves nothing"
    assert _peak_db(new) - _peak_db(old) > 30.0, (_peak_db(new), _peak_db(old))


def test_short_recording_is_zero_padded():
    rec, s = _capture(0.0)
    ir, info = deconvolution.extract_ir_windowed(rec[: int(0.5 * SR)], s[: int(0.4 * SR)],
                                                 sr=SR, ir_duration_s=1.0)
    assert len(ir) == SR and np.all(np.isfinite(ir))
