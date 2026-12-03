"""F-636 (c1): the one-client analysis (design r2 a1b73345; AE 2dcc640b, 11ae1dfb;
Arch 93c3f248). Synthetic captures only: mic and ref_k are captured in the
same cycle, so a capture start offset shifts both alike and a constant
system latency L is the same for every speaker.
"""

import os
import sys

import numpy as np
import pytest
import scipy.signal as ss

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from room_correction import one_client as oc  # noqa: E402
from room_correction import sweep as sw  # noqa: E402

SR = 48000
RNG = np.random.default_rng(11)


def _sweep(seconds=2.0, peak=0.1):
    s = sw.generate_log_sweep(duration=seconds, sr=SR)
    return s * peak / np.max(np.abs(s))


def _fir_highpass(fc):
    return ss.firwin(1023, fc, fs=SR, pass_zero=False)


def _fir_lowpass(fc):
    return ss.firwin(2047, fc, fs=SR)


def _delay(x, seconds):
    """Fractional delay by a phase ramp (exact for band-limited signals)."""
    n = 1 << int(np.ceil(np.log2(len(x) + int(seconds * SR) + 4096)))
    X = np.fft.rfft(x, n=n)
    f = np.fft.rfftfreq(n, 1.0 / SR)
    return np.fft.irfft(X * np.exp(-2j * np.pi * f * seconds), n=n)


def _capture(ref, acoustic_s, latency_s, start_offset, gain=0.5, noise_dbfs=-85.0):
    """(mic, ref_captured): both start at the same cycle, start_offset samples
    later than the excitation; the mic adds the latency + the acoustic delay."""
    mic = gain * _delay(ref, latency_s + acoustic_s)
    rc = np.concatenate([ref, np.zeros(len(mic) - len(ref))])
    mic = mic[start_offset:]
    rc = rc[start_offset:]
    n = min(len(mic), len(rc))
    mic = mic[:n] + 10 ** (noise_dbfs / 20) * RNG.standard_normal(n)
    return mic, rc[:n]


def _measure(name, ref, acoustic_s, latency_s, start_offset, **kw):
    mic, rc = _capture(ref, acoustic_s, latency_s, start_offset)
    return oc.judge_speaker(name, mic, rc, live_th_linear=kw.get("th"), err_count=kw.get("err", 0),
                            silent_slot=kw.get("silent", False), sr=SR)


def test_known_3ms_offset_mains_within_one_sample():
    s = _sweep()
    ref = np.convolve(s, _fir_highpass(200.0))
    L = 0.0137  # an arbitrary constant system latency
    a = _measure("sat_left", ref, 0.0100, L, int(RNG.integers(0, SR)))
    b = _measure("sat_right", ref, 0.0130, L, int(RNG.integers(0, SR)))
    out = oc.session_delays([a, b], first_again=None, first_name=None, first_tol_s=1.0 / SR)
    assert out["sat_left"].status == out["sat_right"].status == "measured"
    d = out["sat_right"].delay_s - out["sat_left"].delay_s
    assert abs(d - 0.003) <= 1.0 / SR, d


def test_known_offset_on_an_80hz_sub_within_its_tolerance():
    s = _sweep(3.0)
    ref = np.convolve(s, _fir_lowpass(80.0))
    L = 0.0211
    # The capture starts in the same cycle as the sweep (one client), so the
    # start offset is cycles, not a second: a log sweep spends only its first
    # ~0.8 s below 120 Hz, and an offset that cuts that away leaves the sub
    # no band to correlate (CI 47074023429: up to 1 s gave -24.9 ms).
    a = _measure("sub1", ref, 0.0040, L, int(RNG.integers(0, SR // 20)))
    b = _measure("sub2", ref, 0.0070, L, int(RNG.integers(0, SR // 20)))
    tol = oc.remeasure_tolerance_s(True, 80.0)
    assert tol == pytest.approx(0.25e-3)
    out = oc.session_delays([a, b], first_again=None, first_name=None, first_tol_s=tol)
    d = out["sub2"].delay_s - out["sub1"].delay_s
    assert abs(d - 0.003) <= tol, d


def test_tolerances_per_band():
    assert oc.remeasure_tolerance_s(False, 200.0) == pytest.approx(1.0 / SR)
    assert oc.remeasure_tolerance_s(True, 200.0) == pytest.approx((10 / 360) / 200.0)  # 0.139 ms
    assert oc.remeasure_tolerance_s(True, 80.0) == pytest.approx(0.25e-3)


def test_remeasure_drift_voids_all_delays():
    s = _sweep()
    ref = np.convolve(s, _fir_highpass(200.0))
    L = 0.012
    a = _measure("sat_left", ref, 0.010, L, 100)
    b = _measure("sat_right", ref, 0.013, L, 200)
    again = _measure("sat_left", ref, 0.010 + 2.0 / SR, L, 300)  # a 2-sample shift
    out = oc.session_delays([a, b], first_again=again, first_name="sat_left",
                            first_tol_s=oc.remeasure_tolerance_s(False, 200.0))
    assert all(r.status == "not measured" and "drifted" in r.reason for r in out.values())
    assert all(r.delay_s is None for r in out.values())


def test_remeasure_within_tolerance_keeps_the_delays():
    s = _sweep()
    ref = np.convolve(s, _fir_highpass(200.0))
    a = _measure("sat_left", ref, 0.010, 0.012, 100)
    b = _measure("sat_right", ref, 0.013, 0.012, 200)
    again = _measure("sat_left", ref, 0.010, 0.012, 999)
    out = oc.session_delays([a, b], first_again=again, first_name="sat_left",
                            first_tol_s=oc.remeasure_tolerance_s(False, 200.0))
    assert out["sat_right"].status == "measured"


def test_limiter_acting_is_not_measured_for_that_speaker_only():
    s = _sweep(peak=0.2)
    ref = np.convolve(s, _fir_highpass(200.0))
    th = float(np.max(np.abs(ref))) * 10 ** (0.5 / 20)  # ref peak at th - 0.5 dB
    hot = _measure("sat_left", ref, 0.010, 0.012, 0, th=th)
    ok = _measure("sat_right", ref * 0.3, 0.013, 0.012, 0, th=th)
    out = oc.session_delays([hot, ok], first_again=None, first_name=None, first_tol_s=1.0 / SR)
    assert out["sat_left"].status == "not measured"
    assert out["sat_left"].reason.startswith("level too high, re-measure lower (sat_left")
    assert out["sat_right"].status == "measured"


def test_silent_slot_is_not_measured_and_the_others_are_unaffected():
    s = _sweep()
    ref = np.convolve(s, _fir_lowpass(200.0))
    silent = oc.judge_speaker("sub2", np.zeros(SR), np.zeros(SR), live_th_linear=None,
                              err_count=0, silent_slot=True, sr=SR)
    ok = _measure("sub1", ref, 0.004, 0.02, 10)
    out = oc.session_delays([ok, silent], first_again=None, first_name=None, first_tol_s=1e-3)
    assert out["sub2"].status == "not measured" and "silent slot" in out["sub2"].reason
    assert out["sub1"].status == "measured" and out["sub1"].delay_s == 0.0


def test_clipped_mic_is_not_measured():
    s = _sweep()
    ref = np.convolve(s, _fir_highpass(200.0))
    mic, rc = _capture(ref, 0.01, 0.01, 0)
    mic[1000] = 10 ** (-0.5 / 20)
    r = oc.judge_speaker("sat_left", mic, rc, live_th_linear=None, err_count=0,
                         silent_slot=False, sr=SR)
    assert r.status == "not measured" and r.reason.startswith("mic clipped")


def test_audio_errors_make_the_speaker_not_measured():
    s = _sweep()
    ref = np.convolve(s, _fir_highpass(200.0))
    r = _measure("sat_left", ref, 0.01, 0.01, 0, err=1)
    assert r.status == "not measured" and "audio error" in r.reason


def test_valid_band_follows_the_ref_and_the_mic_range():
    s = _sweep()
    lo, hi = oc.valid_band(np.convolve(s, _fir_highpass(200.0)), sr=SR)
    # The top edge is where the sweep's own end (its fade-out) falls 40 dB
    # below the peak (AE C1), at most the mic's 20 kHz (CI: 19363 Hz).
    assert 60.0 < lo < 200.0 and 18000.0 < hi <= 20000.0, (lo, hi)
    lo, hi = oc.valid_band(np.convolve(s, _fir_lowpass(80.0)), sr=SR)
    assert lo == pytest.approx(20.0) and 80.0 < hi < 400.0
    assert oc.valid_band(np.zeros(1000), sr=SR) == (0.0, 0.0)


def _room_ir():
    ir = np.zeros(4096)
    ir[100] = 1.0
    ir[100 + 192] = 0.35
    ir[100 + 530] = -0.2
    return ir


def _spec_db(x, n=1 << 16):
    return 20 * np.log10(np.abs(np.fft.rfft(x, n=n)) + 1e-12), np.fft.rfftfreq(n, 1.0 / SR)


M_TEST = 2400   # a 50 ms origin for the single-IR tests below


def test_divide_out_fir_recovers_the_room_within_half_a_db():
    """AE C4 (a): an IR measured against the SENT sweep through a known
    non-flat running FIR; what filter-gen receives (len(ir) samples, t = 0
    at the origin M) is the room within 0.5 dB inside the valid band."""
    room = _room_ir()
    # A non-flat running FIR: an 80 Hz high-pass plus a 0.5 echo, i.e. a
    # comb ripple between -6 and +3.5 dB across the whole band.
    running = _fir_highpass(80.0)
    running[511 + 50] += 0.5
    measured = np.convolve(room, running)[:len(room) + len(running)]
    band = (100.0, 18000.0)
    rec = oc.divide_out_fir(measured, running, band, sr=SR, origin=M_TEST)
    assert len(rec) == len(measured)
    got, f = _spec_db(rec)
    want, _ = _spec_db(room)
    inb = (f >= 200.0) & (f <= 16000.0)
    assert np.max(np.abs(got[inb] - want[inb])) <= 0.5, np.max(np.abs(got[inb] - want[inb]))
    # t = 0 at the origin: the room's direct sound (sample 100 + the FIR's
    # 511-sample delay divided out) sits at 100 + M.
    assert int(np.argmax(np.abs(rec))) == 100 + M_TEST


def test_band_limited_ref_gives_no_lf_boost():
    """AE C3 (b), 544c806e (3): with an 80 Hz HPF in the path, below the
    1/3-octave ramp (f < lo / 2^(1/3)) the result is at most +0.1 dB over
    the room; inside the ramp (a transition the correction doesn't use)
    at most +1.0 dB."""
    room = _room_ir()
    running = _fir_highpass(80.0)
    measured = np.convolve(room, running)
    rng = np.random.default_rng(3)
    measured = measured + 1e-5 * rng.standard_normal(len(measured))
    band = (120.0, 20000.0)
    rec = oc.divide_out_fir(measured, running, band, sr=SR, origin=M_TEST)
    got, f = _spec_db(rec)
    want, _ = _spec_db(room)
    ramp_lo = band[0] / 2 ** oc.EDGE_OCT
    below = (f > 1.0) & (f < ramp_lo)
    ramp = (f >= ramp_lo) & (f < band[0])
    assert np.max(got[below] - want[below]) <= 0.1, np.max(got[below] - want[below])
    assert np.max(got[ramp] - want[ramp]) <= 1.0, np.max(got[ramp] - want[ramp])


def _full(band, running, room=None):
    room = _room_ir() if room is None else room
    measured = np.convolve(room, running)
    return oc.divide_out_fir_full(measured, running, band, sr=SR), len(measured)


def test_window_keeps_the_magnitude_for_mains_and_sub_bands():
    """AE 544c806e W3 + (1): the session M is the smallest (10 ms steps,
    >= 10 ms, <= 200 ms) at which every IR's window keeps its magnitude
    within 0.5 dB of the full result in its valid band: a wide mains band
    (60 Hz-20 kHz), a mains band (100 Hz-18 kHz) and the sub band
    (20-113 Hz), each through its running FIR."""
    room = np.concatenate([_room_ir(), np.zeros(48000 - 4096)])   # a 1 s IR
    irs = {}
    for key, band, fir in (("wide", (60.0, 20000.0), _fir_highpass(80.0)),
                           ("mains", (100.0, 18000.0), _fir_highpass(80.0)),
                           ("sub", (20.0, 112.6), _fir_lowpass(80.0))):
        full, length = _full(band, fir, room)
        irs[key] = (full, length, band)
    m, short = oc.choose_session_origin(irs, sr=SR)
    assert short == [], short
    assert m % 480 == 0 and 480 <= m <= int(0.2 * SR), m
    for key, (full, length, band) in irs.items():
        assert oc.window_error_db(full, length, m, band, sr=SR) <= 0.5, key
    # The smallest: one step less fails for at least one IR (unless 10 ms).
    if m > 480:
        assert any(oc.window_error_db(full, length, m - 480, band, sr=SR) > 0.5
                   for full, length, band in irs.values())


def _peaking(f0, gain_db, q):
    """RBJ peaking-EQ biquad (b, a)."""
    A = 10 ** (gain_db / 40.0)
    w0 = 2 * np.pi * f0 / SR
    al = np.sin(w0) / (2 * q)
    b = np.array([1 + al * A, -2 * np.cos(w0), 1 - al * A])
    a = np.array([1 + al / A, -2 * np.cos(w0), 1 - al / A])
    return b / a[0], a / a[0]


def test_a_deep_room_notch_does_not_make_the_window_too_short():
    """AE notch ruling: the window check compares the magnitudes SMOOTHED as
    the correction smooths them and ignores bins more than 30 dB under the
    smoothed level, so a room with a 30 dB notch inside the valid band is
    NOT "window too short" at the session M."""
    room = np.concatenate([_room_ir(), np.zeros(48000 - 4096)])
    b, a = _peaking(1000.0, -30.0, 4.0)
    notched = ss.lfilter(b, a, room)
    f = np.fft.rfftfreq(1 << 16, 1.0 / SR)
    depth = 20 * np.log10(np.abs(np.fft.rfft(notched, n=1 << 16)) / np.abs(np.fft.rfft(room, n=1 << 16)) + 1e-12)
    assert np.min(depth[(f > 900) & (f < 1100)]) < -29.0   # the notch is there
    band = (100.0, 18000.0)
    irs = {"notched": _full(band, _fir_highpass(80.0), notched) + (band,),
           "sub": _full((20.0, 112.6), _fir_lowpass(80.0), room) + ((20.0, 112.6),)}
    m, short = oc.choose_session_origin(irs, sr=SR)
    assert short == [], (m, short)
    assert oc.window_error_db(*irs["notched"][:2], m, band, sr=SR) <= 0.5


def test_correction_smooth_is_the_correction_steps_smoothing():
    """The window check smooths exactly as dsp_utils.psychoacoustic_smooth
    (what the correction step uses), only vectorised."""
    from room_correction import dsp_utils
    rng = np.random.default_rng(5)
    f = np.fft.rfftfreq(4096, 1.0 / SR)
    mag = np.abs(np.fft.rfft(rng.standard_normal(4096)))
    assert np.allclose(oc.correction_smooth(mag, f), dsp_utils.psychoacoustic_smooth(mag, f),
                       rtol=1e-9, atol=0.0)


def test_a_too_narrow_band_is_window_too_short_not_clipped():
    """AE 544c806e (1): an IR that still fails W3 at the 200 ms cap is
    reported ("window too short"), the others keep their smallest M."""
    room = np.concatenate([_room_ir(), np.zeros(48000 - 4096)])
    good = _full((100.0, 18000.0), _fir_highpass(80.0), room) + ((100.0, 18000.0),)
    narrow_band = (2.0, 3.0)   # synthetic: far below any real band, it rings for seconds
    narrow = _full(narrow_band, _fir_lowpass(80.0), room) + (narrow_band,)
    m, short = oc.choose_session_origin({"good": good, "narrow": narrow}, sr=SR)
    assert short == ["narrow"], short
    assert oc.window_error_db(*narrow[:2], int(0.2 * SR), narrow_band, sr=SR) > 0.5
    assert oc.window_error_db(good[0], good[1], m, good[2], sr=SR) <= 0.5
    assert oc.WINDOW_TOO_SHORT == "window too short"


def test_divided_and_undivided_positions_average_with_one_origin():
    """Arch N1 / AE W7: one length and one origin per session: a divided
    and an undivided position average without error, peaks within 1 sample."""
    from room_correction.spatial_average import spatial_average
    room = _room_ir()
    running = _fir_highpass(80.0)
    measured = np.convolve(room, running)
    band = (120.0, 20000.0)
    a = oc.divide_out_fir(measured, running, band, sr=SR, origin=M_TEST)
    b = oc.place_origin(np.concatenate([room, np.zeros(len(measured) - len(room))]), M_TEST)
    assert len(a) == len(b)
    assert abs(int(np.argmax(np.abs(a))) - int(np.argmax(np.abs(b)))) <= 1
    avg = spatial_average([a, b])
    assert len(avg) > 0 and np.all(np.isfinite(avg))
