"""F-636 (c): speaker delays from the one-client capture (design r2, a1b73345).

signal-gen plays the exact sweep and, in the SAME graph cycle, captures the
UMIK-1 (mic) and pi4audio-convolver-out per speaker (ref_k, after the FIR,
the AE's pick). Pure analysis, no I/O:

- TIMING (Arch C2): the mic x ref_k cross-correlation, both band-limited to
  the speaker's band, the lag at the maximum with parabolic sub-sample
  interpolation. The constant system latency is the same for every speaker
  in one session, so the differences are the delays.
- VALID BAND (AE C1, Q2): where |REF_k| >= its peak - 40 dB, intersected
  with the UMIK-1's usable range (20 Hz - 20 kHz).
- The CORRECTION IR comes from the SENT sweep (Arch C3) and contains the
  FIR that was running; divide_out_fir() removes it, regularised, inside
  the valid band (AE C4 (a)), so a new correction does not double-correct.
  Its result keeps the IR length with t = 0 at one origin M per session
  (AE r2 ac9284e3, Arch N1-N5 b7ca629e): the pre-ringing sits before t = 0.
- Per-speaker VALIDITY (AE C2, Q-AE1/2, Arch C1) and the re-measure
  tolerance (AE Q1).
"""

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import numpy as np

SAMPLE_RATE = 48000
VALID_BAND_DB = 40.0            # AE C1: |REF| >= peak - 40 dB
MIC_RANGE_HZ = (20.0, 20000.0)  # AE Q2: the UMIK-1 calibration range
MIC_CLIP_DBFS = -1.0            # AE C2: every |mic| sample below this
LIMITER_MARGIN_DB = 1.0         # AE Q-AE2: max|ref| < th - 1 dB
SUB_TOL_MAX_S = 0.25e-3         # AE Q1
SUB_TOL_PHASE_DEG = 10.0        # AE Q1: at most 10 degrees at the crossover


def _db(x: float) -> float:
    return 20.0 * np.log10(max(float(x), 1e-30))


def _n_fft(n: int) -> int:
    return 1 << int(np.ceil(np.log2(max(n, 2))))


def valid_band(ref: np.ndarray, sr: int = SAMPLE_RATE,
               floor_db: float = VALID_BAND_DB,
               mic_range: Tuple[float, float] = MIC_RANGE_HZ) -> Tuple[float, float]:
    """(f_lo, f_hi): the contiguous band around ref's spectral peak where
    |REF| >= peak - floor_db, clipped to the mic's range. (0, 0) = none."""
    ref = np.asarray(ref, dtype=np.float64)
    if not np.any(ref):
        return (0.0, 0.0)
    n = _n_fft(len(ref))
    mag = np.abs(np.fft.rfft(ref, n=n))
    freqs = np.fft.rfftfreq(n, 1.0 / sr)
    # Smooth over ~1/6 octave-ish bins so a single notch does not split it.
    k = max(1, n // 4096)
    if k > 1:
        mag = np.convolve(mag, np.ones(k) / k, mode="same")
    ok = mag >= mag.max() * 10 ** (-floor_db / 20.0)
    peak = int(np.argmax(mag))
    lo = peak
    while lo > 0 and ok[lo - 1]:
        lo -= 1
    hi = peak
    while hi < len(ok) - 1 and ok[hi + 1]:
        hi += 1
    f_lo = max(float(freqs[lo]), mic_range[0])
    f_hi = min(float(freqs[hi]), mic_range[1])
    return (f_lo, f_hi) if f_hi > f_lo else (0.0, 0.0)


def _bandlimit_spectrum(x: np.ndarray, n: int, band: Tuple[float, float],
                        sr: int) -> np.ndarray:
    spec = np.fft.rfft(np.asarray(x, dtype=np.float64), n=n)
    freqs = np.fft.rfftfreq(n, 1.0 / sr)
    spec[(freqs < band[0]) | (freqs > band[1])] = 0.0
    return spec


def xcorr_arrival(mic: np.ndarray, ref: np.ndarray, band: Tuple[float, float],
                  sr: int = SAMPLE_RATE) -> Tuple[float, float]:
    """(lag_samples, peak_ratio): the arrival of ref in mic in samples (mic
    later = positive), sub-sample by a parabola through the maximum, from
    the cross-correlation of both band-limited to ``band``. peak_ratio is
    the correlation maximum over its RMS (a clarity measure)."""
    mic = np.asarray(mic, dtype=np.float64)
    ref = np.asarray(ref, dtype=np.float64)
    n = _n_fft(len(mic) + len(ref))
    m = _bandlimit_spectrum(mic, n, band, sr)
    r = _bandlimit_spectrum(ref, n, band, sr)
    xc = np.fft.irfft(m * np.conj(r), n=n)
    # Lags 0..len(mic)-1 (mic after ref), then negative lags at the end.
    xc = np.concatenate([xc[-(len(ref) - 1):], xc[:len(mic)]]) if len(ref) > 1 else xc[:len(mic)]
    offset = len(ref) - 1
    i = int(np.argmax(np.abs(xc)))
    frac = 0.0
    if 0 < i < len(xc) - 1:
        y0, y1, y2 = np.abs(xc[i - 1]), np.abs(xc[i]), np.abs(xc[i + 1])
        denom = y0 - 2.0 * y1 + y2
        if denom != 0.0:
            frac = 0.5 * (y0 - y2) / denom
    rms = float(np.sqrt(np.mean(xc ** 2)))
    ratio = float(np.abs(xc[i]) / rms) if rms > 0 else 0.0
    return (i - offset + frac, ratio)


def remeasure_tolerance_s(is_sub: bool, f_xover_hz: Optional[float],
                          sr: int = SAMPLE_RATE) -> float:
    """AE Q1: mains 1 sample; subs min(0.25 ms, (10 deg / 360) / f_xover)."""
    if not is_sub:
        return 1.0 / sr
    if not f_xover_hz or f_xover_hz <= 0:
        return SUB_TOL_MAX_S
    return min(SUB_TOL_MAX_S, (SUB_TOL_PHASE_DEG / 360.0) / f_xover_hz)


EDGE_OCT = 1.0 / 3.0          # AE r2 W2: the regularisation rises over 1/3 octave OUTSIDE the band
ORIGIN_MIN_S = 0.010          # AE 544c806e: M >= 10 ms, in 10 ms steps
ORIGIN_STEP_S = 0.010


def band_weight(freqs: np.ndarray, band: Tuple[float, float],
                edge_oct: float = EDGE_OCT) -> np.ndarray:
    """1 inside ``band``, a raised-cosine fall to 0 over ``edge_oct`` octaves
    OUTSIDE each edge (AE r2 W2: never a brick wall, no taper inside)."""
    lo, hi = band
    w = np.zeros(len(freqs))
    w[(freqs >= lo) & (freqs <= hi)] = 1.0
    if edge_oct > 0:
        lo0, hi1 = lo / 2 ** edge_oct, hi * 2 ** edge_oct
        m = (freqs > lo0) & (freqs < lo)
        w[m] = 0.5 - 0.5 * np.cos(np.pi * np.log2(freqs[m] / lo0) / edge_oct)
        m = (freqs > hi) & (freqs < hi1)
        w[m] = 0.5 - 0.5 * np.cos(np.pi * np.log2(hi1 / freqs[m]) / edge_oct)
    return w


def _divide(I: np.ndarray, F: np.ndarray, w: np.ndarray, regularization: float) -> np.ndarray:
    """Wiener division whose regularisation rises outside the band:
    eps(f) = eps0 / w(f), so the result fades smoothly to 0 where w -> 0."""
    p = np.abs(F) ** 2
    inband = w >= 1.0
    eps0 = regularization * (p[inband].max() if np.any(inband) else p.max())
    out = np.zeros_like(I)
    m = w > 0
    out[m] = I[m] * np.conj(F[m]) * w[m] / (p[m] * w[m] + eps0)
    return out


def place_origin(ir: np.ndarray, origin: int) -> np.ndarray:
    """An undivided IR in the same convention (Arch N1): len(ir) samples,
    t = 0 at sample ``origin`` (zeros before it)."""
    ir = np.asarray(ir, dtype=np.float64)
    return np.concatenate([np.zeros(origin), ir[:len(ir) - origin]])


def divide_out_fir_full(ir: np.ndarray, running_fir: np.ndarray,
                        band: Tuple[float, float], sr: int = SAMPLE_RATE,
                        regularization: float = 1e-3) -> np.ndarray:
    """The whole circular result of divide_out_fir (N samples, t = 0 at
    sample 0, the non-causal part at the end): the session keeps it until
    the session's origin is known, then reads len(ir) samples from -M."""
    ir = np.asarray(ir, dtype=np.float64)
    fir = np.asarray(running_fir, dtype=np.float64)
    n = _n_fft(len(ir) + len(fir))
    freqs = np.fft.rfftfreq(n, 1.0 / sr)
    out = _divide(np.fft.rfft(ir, n=n), np.fft.rfft(fir, n=n),
                  band_weight(freqs, band), regularization)
    return np.fft.irfft(out, n=n)


def read_from_origin(full: np.ndarray, length: int, origin: int) -> np.ndarray:
    """``length`` samples read circularly from ``origin`` samples before
    t = 0 (Arch N2): sample ``origin`` of the result is t = 0."""
    return np.roll(np.asarray(full, dtype=np.float64), origin)[:length]


ORIGIN_CAP_S = 0.200          # AE 544c806e (1): the session M is capped at 200 ms
WINDOW_TOL_DB = 0.5           # AE 544c806e (W3): windowed vs full magnitude in the band
WINDOW_TOO_SHORT = "window too short"


NOTCH_IGNORE_DB = 30.0        # AE (notch ruling): bins this far under the smoothed level don't count


def _octave_smooth(mag: np.ndarray, freqs: np.ndarray, fraction: float) -> np.ndarray:
    """dsp_utils.fractional_octave_smooth, vectorised (the same geometric
    mean over +/- half of 1/fraction octave, on a uniform FFT grid)."""
    log_mag = np.log10(np.maximum(mag, 1e-10))
    c = np.concatenate([[0.0], np.cumsum(log_mag)])
    ratio = 2.0 ** (0.5 / fraction)
    lo = np.searchsorted(freqs, freqs / ratio, side="left")
    hi = np.searchsorted(freqs, freqs * ratio, side="right")
    lo = np.maximum(lo, 1)          # never the DC bin (freqs > 0)
    out = np.copy(mag)
    ok = (freqs > 0) & (hi > lo)
    out[ok] = 10.0 ** ((c[hi[ok]] - c[lo[ok]]) / (hi[ok] - lo[ok]))
    return out


def correction_smooth(mag: np.ndarray, freqs: np.ndarray) -> np.ndarray:
    """dsp_utils.psychoacoustic_smooth (what the correction step sees:
    1/6 oct < 150 Hz, -> 1/3 oct by 250 Hz, -> 1/2 oct from 750-1250 Hz),
    vectorised so the window search can call it per M step."""
    s6, s3, s2 = (_octave_smooth(mag, freqs, k) for k in (6, 3, 2))
    out = np.copy(np.asarray(mag, dtype=np.float64))
    f = freqs
    w1 = 0.5 * (1.0 - np.cos(np.pi * np.clip((f - 150.0) / 100.0, 0.0, 1.0)))
    w2 = 0.5 * (1.0 - np.cos(np.pi * np.clip((f - 750.0) / 500.0, 0.0, 1.0)))
    low = np.where(f < 250, s6 * (1 - w1) + s3 * w1, s3)
    res = np.where(f < 750, low, s3 * (1 - w2) + s2 * w2)
    res = np.where(f >= 1250, s2, res)
    out[f > 0] = res[f > 0]
    return out


def window_error_db(full: np.ndarray, length: int, origin: int,
                    band: Tuple[float, float], sr: int = SAMPLE_RATE) -> float:
    """AE 544c806e W3 + the notch ruling (filter-gen is magnitude-only,
    Arch N4): the largest |dB| difference, inside ``band``, between what
    filter-gen receives (``length`` samples read from ``origin`` before
    t = 0) and the FULL-length result, both SMOOTHED as the correction step
    smooths them (correction_smooth), ignoring bins more than 30 dB under
    the full result's smoothed level (a cut-only, 18 dB-capped correction
    never fills a notch, so its depth doesn't matter)."""
    full = np.asarray(full, dtype=np.float64)
    n = len(full)
    rec = read_from_origin(full, length, origin)
    freqs = np.fft.rfftfreq(n, 1.0 / sr)
    inb = (freqs >= band[0]) & (freqs <= band[1])
    if not np.any(inb):
        return 0.0
    raw_full = np.abs(np.fft.rfft(full, n=n))
    sm_full = correction_smooth(raw_full, freqs)
    sm_win = correction_smooth(np.abs(np.fft.rfft(rec, n=n)), freqs)
    use = inb & (raw_full >= sm_full * 10 ** (-NOTCH_IGNORE_DB / 20.0))
    if not np.any(use):
        return 0.0
    d = 20 * np.log10(np.maximum(sm_win[use], 1e-30) / np.maximum(sm_full[use], 1e-30))
    return float(np.max(np.abs(d)))


def choose_session_origin(irs: Dict[str, Tuple[np.ndarray, int, Tuple[float, float]]],
                          sr: int = SAMPLE_RATE) -> Tuple[int, List[str]]:
    """AE 544c806e (1): ONE M per session = the SMALLEST M (10 ms steps,
    >= 10 ms, <= 200 ms) at which every IR meets W3 (window_error_db <=
    0.5 dB). ``irs``: key -> (full result, len(ir), valid band). An IR that
    still fails at the 200 ms cap is returned in the list: "window too
    short", not used for a correction (a measured failure, never a silently
    clipped IR). Returns (M, the keys that fail)."""
    step = int(round(ORIGIN_STEP_S * sr))
    lo = max(step, int(round(ORIGIN_MIN_S * sr)))
    cap = int(round(ORIGIN_CAP_S * sr))

    def ok(key, m):
        full, length, band = irs[key]
        return m < length and window_error_db(full, length, m, band, sr=sr) <= WINDOW_TOL_DB

    failing = sorted(k for k in irs if not ok(k, cap))
    rest = [k for k in irs if k not in failing]
    for m in range(lo, cap + 1, step):
        if all(ok(k, m) for k in rest):
            return m, failing
    return cap, failing


def divide_out_fir(ir: np.ndarray, running_fir: np.ndarray,
                   band: Tuple[float, float], sr: int = SAMPLE_RATE,
                   regularization: float = 1e-3, origin: int = 0) -> np.ndarray:
    """AE C4 (a): remove the FIR that was running during the measurement
    from an IR measured against the SENT sweep. Wiener division by the
    running FIR inside ``band``, its regularisation rising over 1/3 octave
    outside it (AE r2 W2, no brick wall; no correction outside the band).

    AE r2 ac9284e3 + Arch N2 (b7ca629e): computed in an FFT of
    N >= len(ir) + len(fir), the result is read CIRCULARLY from ``origin``
    samples before t = 0, so the division's non-causal part (at the END of
    the buffer) lands in the first ``origin`` samples, not in the tail.
    Returns len(ir) samples; sample ``origin`` is t = 0."""
    full = divide_out_fir_full(ir, running_fir, band, sr=sr, regularization=regularization)
    return read_from_origin(full, len(ir), origin)


@dataclass
class SpeakerResult:
    """One speaker's outcome. ``status`` is "measured" or "not measured"."""
    name: str
    status: str = "not measured"
    reason: str = ""
    arrival_s: Optional[float] = None
    band: Tuple[float, float] = (0.0, 0.0)
    delay_s: Optional[float] = None


def judge_speaker(name: str, mic: np.ndarray, ref: np.ndarray, *,
                  live_th_linear: Optional[float], err_count: int,
                  silent_slot: bool, sr: int = SAMPLE_RATE,
                  min_clarity: float = 8.0) -> SpeakerResult:
    """Per-speaker validity (AE C2, Q-AE1/2; Arch C1, C2). A failing speaker
    is "not measured" with the reason; it doesn't affect the others."""
    res = SpeakerResult(name=name)
    mic = np.asarray(mic, dtype=np.float64)
    ref = np.asarray(ref, dtype=np.float64)
    if silent_slot:
        res.reason = "silent slot (no speaker / no power data): not measured"
        return res
    if err_count:
        res.reason = f"{err_count} audio error(s) during the sweep"
        return res
    if len(mic) and float(np.max(np.abs(mic))) >= 10 ** (MIC_CLIP_DBFS / 20.0):
        res.reason = (f"mic clipped (peak {_db(np.max(np.abs(mic))):.1f} dBFS, "
                      f"needs < {MIC_CLIP_DBFS:.0f} dBFS)")
        return res
    ref_peak = float(np.max(np.abs(ref))) if len(ref) else 0.0
    if live_th_linear and ref_peak >= live_th_linear * 10 ** (-LIMITER_MARGIN_DB / 20.0):
        res.reason = (f"level too high, re-measure lower ({name}: ref peak "
                      f"{_db(ref_peak):.1f} dBFS, limiter th {_db(live_th_linear):.1f} dBFS)")
        return res
    band = valid_band(ref, sr=sr)
    if band == (0.0, 0.0):
        res.reason = "no reference signal (nothing was played on this channel)"
        return res
    lag, clarity = xcorr_arrival(mic, ref, band, sr=sr)
    if clarity < min_clarity:
        res.reason = f"no clear arrival (correlation clarity {clarity:.1f} < {min_clarity})"
        res.band = band
        return res
    res.status = "measured"
    res.arrival_s = lag / sr
    res.band = band
    return res


def session_delays(results: List[SpeakerResult], *, first_again: Optional[SpeakerResult],
                   first_name: Optional[str], first_tol_s: float) -> Dict[str, SpeakerResult]:
    """The delays of the measured speakers, relative to the earliest arrival.
    If the first speaker's end-of-session re-measure misses ``first_tol_s``
    (or is missing / not measured), ALL delays are "not measured" (the clock
    drifted; AE C2, Arch Q2). Silent / failed speakers keep their reasons."""
    out = {r.name: r for r in results}
    measured = [r for r in results if r.status == "measured"]
    first = out.get(first_name) if first_name else None
    void = None
    if first is not None and first.status == "measured":
        if first_again is None or first_again.status != "measured":
            void = "the end-of-session re-measure of the first speaker failed"
        elif abs(first_again.arrival_s - first.arrival_s) > first_tol_s:
            void = (f"the first speaker moved {abs(first_again.arrival_s - first.arrival_s) * 1e3:.3f} ms "
                    f"between the start and the end (> {first_tol_s * 1e3:.3f} ms): the clock drifted")
    if void:
        for r in measured:
            r.status, r.reason, r.delay_s = "not measured", void, None
        return out
    if measured:
        t0 = min(r.arrival_s for r in measured)
        for r in measured:
            r.delay_s = r.arrival_s - t0
    return out
