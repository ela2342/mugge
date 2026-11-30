"""F-636 B (AE + team-lead, sweep identity): the session's exact sweep file.

signal-gen plays the session's own sweep file once, with no fade, at a PEAK
level, and acks the exact f32 factor (level_linear) it multiplies by; the
deconvolution reference is the file x that factor. These tests check the
session side:
  - the file meets signal-gen's refusal rules (AE conditions 1 + 2): finite,
    |x| <= 1.0, first and last sample exactly 0, float32;
  - the reference is the f32 product signal-gen's FilePlaybackGenerator
    computes (one IEEE f32 multiply per sample), bit for bit;
  - the file lands in the run dir, i.e. under the measurement state dir
    that signal-gen gets as --measurement-file-root.
The signal-gen side (it plays exactly file x level once, and refuses bad
files / paths) is tested in src/signal-gen (rpc.rs, main.rs f636_* tests).
"""

import os

import numpy as np
import soundfile as sf

from app.measurement.session import MeasurementSession, SessionConfig, ChannelConfig


def _session(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    cfg = SessionConfig(channels=[ChannelConfig(index=0, name="Left", target_spl_db=75.0,
                                                thermal_ceiling_dbfs=-20.0)])
    return MeasurementSession(cfg, ws_broadcast=None)


def _sweep():
    from app.measurement.session import _ensure_rc_path
    _ensure_rc_path()
    from room_correction.sweep import generate_log_sweep
    s = generate_log_sweep(duration=0.5, sr=48000)
    return s * 0.1 / np.max(np.abs(s))


def test_exact_sweep_file_meets_signal_gen_rules(tmp_path, monkeypatch):
    session = _session(tmp_path, monkeypatch)
    path, unit = session._exact_sweep(_sweep(), "ch0_pos0")
    root = os.path.realpath(tmp_path / "state" / "pi4audio" / "measurement")
    assert os.path.realpath(path).startswith(root + os.sep), (path, root)
    data, sr = sf.read(path, dtype="float32")
    assert sr == 48000 and data.dtype == np.float32
    assert np.array_equal(data, unit), "the file is not the returned samples"
    assert np.all(np.isfinite(data))
    assert np.max(np.abs(data)) <= 1.0
    assert data[0] == 0.0 and data[-1] == 0.0
    assert np.max(np.abs(data)) > 0.99, "not unit peak"


def test_played_reference_is_the_f32_product_bit_for_bit(tmp_path, monkeypatch):
    session = _session(tmp_path, monkeypatch)
    _, unit = session._exact_sweep(_sweep(), "ch0_pos0")
    level = float(np.float32(10.0) ** np.float32(-1.0))  # any f32 factor
    ref = session._played_reference(unit, level)
    want = (unit.astype(np.float32) * np.float32(level))
    assert ref.dtype == np.float64
    assert np.array_equal(ref.astype(np.float32).view(np.uint32), want.view(np.uint32))
