"""F-636 (c4): the session side of the one-client capture (design r2).

Synthetic captures stand in for signal-gen's `measure` (the mic and the 4
speaker references captured in one graph cycle). Checked:
  - two speakers with a known 3 ms acoustic offset give delays.yml
    "measured" with that delay; the FIR in the path is recorded (AE C4);
  - a silent slot (D-124) is "not measured" for that slot only, and the
    session still counts as measured;
  - a limiter-hot speaker is "not measured: level too high" and the
    session is "not measured";
  - a drifted end-of-session re-measure voids all delays;
  - without a capture stream the session stays "not measured" (part 1).
"""

import asyncio
import os

import numpy as np
import pytest
import yaml

from app.measurement.session import (
    MeasurementSession, SessionConfig, ChannelConfig, _ensure_rc_path,
)

SR = 48000


def _session(tmp_path, monkeypatch, names=("Left", "Right")):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    chans = [ChannelConfig(index=i, name=n) for i, n in enumerate(names)]
    s = MeasurementSession(SessionConfig(channels=chans, capture_settle_s=0.0),
                           ws_broadcast=None)
    return s


def _sweep():
    _ensure_rc_path()
    from room_correction.sweep import generate_log_sweep
    x = generate_log_sweep(duration=1.0, sr=SR)
    return x * 0.1 / np.max(np.abs(x))


def _delay(x, seconds):
    n = 1 << int(np.ceil(np.log2(len(x) + int(seconds * SR) + 4096)))
    f = np.fft.rfftfreq(n, 1.0 / SR)
    return np.fft.irfft(np.fft.rfft(x, n=n) * np.exp(-2j * np.pi * f * seconds), n=n)


def _capture(channel, acoustic_s, latency_s=0.0123, ref_gain=1.0):
    """One measure's result: the ref on `channel`, the mic delayed by the
    latency + the acoustic delay."""
    s = _sweep() * ref_gain
    mic = 0.5 * _delay(s, latency_s + acoustic_s)
    refs = [np.zeros(len(mic)) for _ in range(4)]
    refs[channel] = np.concatenate([s, np.zeros(len(mic) - len(s))])
    return {"mic": mic, "refs": refs, "level_linear": 0.1, "dropped": 0,
            "frames": len(mic), "capture_path": "x"}


def _slot(silent=False, th=None, lp=False):
    return {"generation": "g3", "slot": "combined_sub1_lp.wav" if lp else "combined_left_hp.wav",
            "fir": None, "fir_sha256": "ab" * 32, "th_linear": th, "silent": silent,
            "f_xover_hz": 200.0}


def _judge(session, monkeypatch, plan):
    """plan: name -> (channel, acoustic_s, slot, ref_gain). Runs the per-
    speaker step, then the end-of-session step with a stubbed re-measure."""
    slots = {ch: sl for _n, (ch, _a, sl, _g) in plan.items()}
    monkeypatch.setattr(session, "_running_slot", lambda i: slots[i])
    for ch_cfg in session._config.channels:
        ch, acoustic, _sl, gain = plan[ch_cfg.name]
        one = _capture(ch, acoustic, ref_gain=gain)
        session._one_client_speaker(ch_cfg, 0, one, one["mic"], np.zeros(SR))
    return slots


def _run_finish(session, again_acoustic_s):
    first_ch = session._config.channels[0].index

    async def fake_measure(siggen, path, idx, n):
        return _capture(first_ch, again_acoustic_s)
    session._measure_one_client = fake_measure
    asyncio.run(session._finish_one_client_delays(siggen=None))
    with open(os.path.join(session.run_dir, "delays.yml")) as f:
        return yaml.safe_load(f)


def test_known_offset_is_measured_and_the_fir_recorded(tmp_path, monkeypatch):
    s = _session(tmp_path, monkeypatch)
    _judge(s, monkeypatch, {"Left": (0, 0.010, _slot(), 1.0),
                            "Right": (1, 0.013, _slot(), 1.0)})
    doc = _run_finish(s, 0.010)
    assert doc["status"] == "measured", doc
    assert doc["speakers"]["Left"]["delay_ms"] == pytest.approx(0.0, abs=1e3 / SR)
    assert doc["speakers"]["Right"]["delay_ms"] == pytest.approx(3.0, abs=1e3 / SR)
    assert doc["fir_in_path"]["Left"]["generation"] == "g3"
    assert doc["fir_in_path"]["Left"]["fir_sha256"] == "ab" * 32


def test_silent_slot_is_not_measured_alone(tmp_path, monkeypatch):
    s = _session(tmp_path, monkeypatch, names=("Left", "Sub2"))
    _judge(s, monkeypatch, {"Left": (0, 0.010, _slot(), 1.0),
                            "Sub2": (1, 0.0, _slot(silent=True), 1.0)})
    doc = _run_finish(s, 0.010)
    assert doc["speakers"]["Sub2"]["status"] == "not measured"
    assert "silent slot" in doc["speakers"]["Sub2"]["reason"]
    assert doc["speakers"]["Left"]["status"] == "measured"
    assert doc["status"] == "measured"


def test_limiter_hot_speaker_is_not_measured(tmp_path, monkeypatch):
    s = _session(tmp_path, monkeypatch)
    _judge(s, monkeypatch, {"Left": (0, 0.010, _slot(), 1.0),
                            "Right": (1, 0.013, _slot(th=0.1), 1.0)})  # ref peak 0.1 = th
    doc = _run_finish(s, 0.010)
    assert doc["speakers"]["Right"]["status"] == "not measured"
    assert doc["speakers"]["Right"]["reason"].startswith("level too high")
    assert doc["status"] == "not measured"


def test_drifted_remeasure_voids_all(tmp_path, monkeypatch):
    s = _session(tmp_path, monkeypatch)
    _judge(s, monkeypatch, {"Left": (0, 0.010, _slot(), 1.0),
                            "Right": (1, 0.013, _slot(), 1.0)})
    doc = _run_finish(s, 0.010 + 3.0 / SR)  # 3 samples > 1-sample mains tolerance
    assert doc["status"] == "not measured"
    assert all(v["status"] == "not measured" and "drifted" in v["reason"]
               for v in doc["speakers"].values())


def test_no_capture_stream_falls_back(tmp_path, monkeypatch):
    s = _session(tmp_path, monkeypatch)

    class NoCapture:
        def measure(self, *a, **k):
            # SignalGenClient.measure raises SignalGenError with this text.
            raise RuntimeError("measure failed: measure needs the capture stream "
                               "(--measurement-file-root)")
    _ensure_rc_path()
    path, unit = s._exact_sweep(_sweep(), "ch0_pos0")
    got = asyncio.run(s._measure_one_client(NoCapture(), path, 0, len(unit)))
    assert got is None and s._one_client is False
