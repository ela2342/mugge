"""
Deconvolution: extract impulse response from a recorded sweep.

Given a recording of a log sweep played through a room and the original
sweep signal, this module extracts the room's impulse response. The method
is frequency-domain division with Wiener-style regularization to handle
frequency bins where the sweep has near-zero energy (avoiding noise
amplification at the extremes).
"""

import numpy as np

from . import dsp_utils


SAMPLE_RATE = dsp_utils.SAMPLE_RATE


def deconvolve(recording, sweep, regularization=1e-3, sr=SAMPLE_RATE,
               ir_duration_s=1.0):
    """
    Extract the impulse response from a recorded sweep response.

    Method: divide the spectrum of the recording by the spectrum of the
    original sweep in the frequency domain. This is exact deconvolution
    when SNR is infinite. We add Wiener-style regularization to prevent
    noise amplification where the sweep has low energy:

        H(f) = R(f) * conj(S(f)) / (|S(f)|^2 + eps)

    where R is the recording spectrum, S is the sweep spectrum, and eps
    is the regularization threshold (proportional to peak energy).

    Parameters
    ----------
    recording : np.ndarray
        Recorded sweep response (float64 mono).
    sweep : np.ndarray
        Original sweep signal (float64 mono).
    regularization : float
        Regularization strength relative to peak energy. Higher values
        give a smoother but less accurate IR. Default 1e-3 (-30dB).
    sr : int
        Sample rate.
    ir_duration_s : float
        Maximum IR length in seconds. The deconvolved result is trimmed
        to this length. Default 1.0s matches the original behavior.
        Near-field measurements should use shorter values (e.g., 0.05s).

    Returns
    -------
    np.ndarray
        The extracted impulse response.
    """
    recording = np.asarray(recording, dtype=np.float64)
    sweep = np.asarray(sweep, dtype=np.float64)

    # Pad to common length for FFT
    n_fft = dsp_utils.next_power_of_2(len(recording) + len(sweep))

    rec_spectrum = np.fft.rfft(recording, n=n_fft)
    sweep_spectrum = np.fft.rfft(sweep, n=n_fft)

    # Wiener deconvolution
    sweep_power = np.abs(sweep_spectrum) ** 2
    eps = regularization * np.max(sweep_power)
    ir_spectrum = rec_spectrum * np.conj(sweep_spectrum) / (sweep_power + eps)

    ir = np.fft.irfft(ir_spectrum, n=n_fft)

    # Trim to a reasonable length (the causal part)
    max_length = min(n_fft, int(ir_duration_s * sr))
    ir = ir[:max_length]

    return ir


#: F-636 (AE 3b69ca69, method b): the IR window starts this long before the
#: located direct-sound peak.
PRE_PEAK_MS = 5.0


def extract_ir_windowed(recording, sweep, sr=SAMPLE_RATE, ir_duration_s=1.0,
                        pre_peak_ms=PRE_PEAK_MS, regularization=1e-3):
    """
    F-636: the IR from the FULL recording, windowed around its direct sound.

    deconvolve() keeps the first ``ir_duration_s`` of the result, so when the
    capture starts later or earlier than assumed (pw-record writes from its
    process start, ~1 s before its link), the direct sound can fall outside
    that window and the IR is left with leakage only (-80 dBFS in CI). Here
    the whole recording (pre-roll, capture-start slack, sweep, tail) is
    deconvolved, the direct-sound peak is located, and the IR window starts
    ``pre_peak_ms`` before it. A late or early capture start then shifts the
    window, never cuts the direct sound.

    The absolute position of the window is NOT a valid arrival time (the
    capture start jitters); delays need a timing reference in the same
    recording (AE, F-636 (2)).

    Returns
    -------
    (ir, info) : (np.ndarray, dict)
        ``ir`` has ``int(ir_duration_s * sr)`` samples (zero-padded at the
        end if the recording is short). ``info``: ``peak_index`` (in the full
        deconvolution), ``window_start``, ``peak_in_window`` (index of the
        direct sound inside ``ir``) and ``full_length``.
    """
    recording = np.asarray(recording, dtype=np.float64)
    sweep = np.asarray(sweep, dtype=np.float64)
    n_fft = dsp_utils.next_power_of_2(len(recording) + len(sweep))

    rec_spectrum = np.fft.rfft(recording, n=n_fft)
    sweep_spectrum = np.fft.rfft(sweep, n=n_fft)
    sweep_power = np.abs(sweep_spectrum) ** 2
    eps = regularization * np.max(sweep_power)
    full = np.fft.irfft(rec_spectrum * np.conj(sweep_spectrum) / (sweep_power + eps),
                        n=n_fft)
    # Causal part only: the recording can not hold the response before the
    # sweep, so arrivals live in [0, len(recording)).
    full = full[:len(recording)]

    peak_index = int(np.argmax(np.abs(full))) if len(full) else 0
    pre = int(round(pre_peak_ms * 1e-3 * sr))
    window_start = max(0, peak_index - pre)
    length = int(ir_duration_s * sr)
    ir = full[window_start:window_start + length]
    if len(ir) < length:
        ir = np.pad(ir, (0, length - len(ir)))
    return ir, {
        "peak_index": peak_index,
        "window_start": window_start,
        "peak_in_window": peak_index - window_start,
        "full_length": len(full),
    }
