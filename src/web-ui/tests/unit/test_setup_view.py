"""US-184 "What the setup does": the curves (AC2-AC4, AC6-AC8).

PO story r1 daf160cd, UX design r1 89151e3f, AE facts 7d0251e2.

    AC7a  a dirac at -20 dB plots flat at -20 dB (within 0.1 dB, 20 Hz-20 kHz)
    AC7b  a known lowpass FIR matches its own DFT within 0.1 dB at fixed
          frequencies (plus its gain and the +6.02 dB sub sum)
    AC7c  a wrong channel-to-line mapping fails: every channel has its own
          filter scale and gain, and each line must carry exactly its own
    AC3   no guessed line: an unknown loaded generation, a damaged
          generation, a missing venue, unreadable Props -> no curve + reason
    AC4   gate closed / unknown -> venue gains ("after OPEN GATE");
          gate open -> the live Mult
    AC6   the limit per speaker from GM's limiter record; delays from Props
    AC8   read-only: GET only, no write path is touched; 8 real 16k-tap
          filters computed well within the 2 s budget

The store is a real coeffs_store layout in tmp (WAVs + SHA256SUMS + current
+ the loaded marker); PipeWire (pw-dump) and GM (the collector) are faked at
their boundary.
"""

import hashlib
import math
import os
import time
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf
from starlette.testclient import TestClient

from app import setup_view as sv

RATE = 48000
REPO = Path(__file__).resolve().parents[4]
SPEAKER_FILES = ("combined_left_hp.wav", "combined_right_hp.wav",
                 "combined_sub1_lp.wav", "combined_sub2_lp.wav")


def dirac(n=1024, scale=1.0):
    h = np.zeros(n)
    h[0] = scale
    return h


def lowpass(fc=120.0, n=4095):
    """A windowed-sinc lowpass (a stand-in for a sub crossover FIR)."""
    t = np.arange(n) - (n - 1) / 2
    h = np.sinc(2 * fc / RATE * t) * np.blackman(n)
    return h / h.sum()


def dft_db(h, f):
    """The exact DTFT magnitude at f (the reference for AC7b)."""
    k = np.arange(h.size)
    return 20 * np.log10(np.abs(np.exp(-2j * np.pi * np.outer(f, k) / RATE) @ h))


def make_store(tmp_path, monkeypatch, files, gen="g1", current=None, loaded=True):
    base = tmp_path / "coeffs"
    d = base / gen
    d.mkdir(parents=True)
    for name, h in files.items():
        sf.write(str(d / name), np.asarray(h, dtype=np.float32), RATE, subtype="FLOAT")
    sums = "".join(f"{hashlib.sha256((d / n).read_bytes()).hexdigest()}  {n}\n" for n in files)
    (d / "SHA256SUMS").write_text(sums)
    os.symlink(current or gen, base / "current")
    marker = tmp_path / "loaded"
    if loaded:
        marker.write_text(gen + "\n")
    monkeypatch.setenv("MUGGE_COEFFS_DIR", str(base))
    monkeypatch.setenv("MUGGE_COEFFS_LOADED", str(marker))
    return d


def all_files(**over):
    files = {n: dirac() for n in SPEAKER_FILES}
    files["dirac.wav"] = dirac()
    files.update(over)
    return files


VENUE_KEYS = [c.venue_key for c in sv.CHANNELS]


def snap_for(gate="closed", gains=None, props=None, limits=None):
    s = sv.Snapshot(gate=gate, venue="test-venue")
    s.venue_gains_db = dict(zip(VENUE_KEYS, gains or [-20.0] * 8))
    s.props = props
    s.limits_dbfs = limits
    s.filters = sv.read_filters()
    return s


def by_key(view):
    return {c["key"]: c for c in view["channels"]}


# ---------------------------------------------------------------------------
# AC7
# ---------------------------------------------------------------------------

def test_AC7a_dirac_at_minus_20_plots_flat(tmp_path, monkeypatch):
    make_store(tmp_path, monkeypatch, all_files())
    view = sv.compute(snap_for())
    for key in ("left", "right", "hp_l", "hp_r", "iem_l", "iem_r"):
        db = np.array(by_key(view)[key]["db"])
        assert np.all(np.abs(db - (-20.0)) <= 0.1), (key, db.min(), db.max())
    f = np.array(view["freqs_hz"])
    assert f[0] == 20.0 and f[-1] == 20000.0 and len(f) == sv.N_POINTS
    assert np.all(np.diff(np.log(f)) > 0)


def test_AC7b_known_crossover_matches_its_own_dft(tmp_path, monkeypatch):
    h = lowpass()
    make_store(tmp_path, monkeypatch, all_files(**{"combined_sub1_lp.wav": h}))
    gains = [-20.0, -20.0, -33.0, -20.0, -20.0, -20.0, -20.0, -20.0]
    view = sv.compute(snap_for(gains=gains))
    f = np.array(view["freqs_hz"])
    line = np.array(by_key(view)["sub1"]["db"])
    h32 = np.asarray(h, dtype=np.float32).astype(np.float64)  # as stored
    for target in (30.0, 60.0, 100.0, 150.0, 250.0, 1000.0):
        i = int(np.argmin(np.abs(f - target)))
        want = dft_db(h32, f[i:i + 1])[0] - 33.0 + 20 * math.log10(2)
        assert abs(line[i] - want) <= 0.1, (f[i], line[i], want)


def test_AC7c_each_channel_carries_exactly_its_own_filter_and_gain(tmp_path, monkeypatch):
    scales = {"combined_left_hp.wav": 0.5, "combined_right_hp.wav": 0.25,
              "combined_sub1_lp.wav": 0.125, "combined_sub2_lp.wav": 0.0625}
    make_store(tmp_path, monkeypatch,
               all_files(**{n: dirac(scale=s) for n, s in scales.items()}))
    gains = [-1.0, -2.0, -3.0, -4.0, -5.0, -6.0, -7.0, -8.0]
    view = by_key(sv.compute(snap_for(gains=gains)))
    for ch, g in zip(sv.CHANNELS, gains):
        filt = 20 * math.log10(scales.get(ch.file, 1.0))
        want = filt + g + (20 * math.log10(2) if ch.sum_lr else 0.0)
        db = np.array(view[ch.key]["db"])
        assert np.all(np.abs(db - want) <= 0.01), (ch.key, db[0], want)
        assert view[ch.key]["index"] == ch.index
        assert view[ch.key]["gain_db"] == g


def test_subs_get_plus_6_02_db_mains_and_monitors_do_not(tmp_path, monkeypatch):
    make_store(tmp_path, monkeypatch, all_files())
    view = by_key(sv.compute(snap_for()))
    for key in ("sub1", "sub2"):
        assert view[key]["sum_lr"] is True
        assert abs(view[key]["db"][0] - (-20.0 + 6.0206)) < 0.01
    for key in ("left", "right", "hp_l", "iem_r"):
        assert view[key]["sum_lr"] is False
        assert abs(view[key]["db"][0] - (-20.0)) < 0.01


# ---------------------------------------------------------------------------
# AC3: never a guessed line
# ---------------------------------------------------------------------------

def test_AC3_loaded_generation_unknown_draws_nothing(tmp_path, monkeypatch):
    make_store(tmp_path, monkeypatch, all_files(), loaded=False)
    view = sv.compute(snap_for())
    assert all(c["db"] is None and c["state"] == "unreadable" for c in view["channels"])
    assert "loaded generation is unknown" in view["channels"][0]["reason"]
    assert view["message"] == "Can't read the running setup"


def test_AC3_damaged_generation_draws_nothing(tmp_path, monkeypatch):
    d = make_store(tmp_path, monkeypatch, all_files())
    os.chmod(d / "combined_left_hp.wav", 0o644)
    sf.write(str(d / "combined_left_hp.wav"), dirac(scale=0.9).astype(np.float32), RATE, subtype="FLOAT")
    view = sv.compute(snap_for())
    assert all(c["db"] is None for c in view["channels"])
    assert "missing or damaged" in view["channels"][0]["reason"]


def test_AC3_no_venue_closed_gate_draws_nothing(tmp_path, monkeypatch):
    make_store(tmp_path, monkeypatch, all_files())
    s = snap_for()
    s.venue, s.venue_gains_db, s.venue_problem = None, None, "no venue loaded"
    view = sv.compute(s)
    assert all(c["db"] is None and "no venue loaded" in c["reason"] for c in view["channels"])


def test_AC3_open_gate_unreadable_props_draws_nothing(tmp_path, monkeypatch):
    make_store(tmp_path, monkeypatch, all_files())
    view = sv.compute(snap_for(gate="open", props=None))
    assert all(c["db"] is None and c["reason"] == "can't read the gain" for c in view["channels"])


# ---------------------------------------------------------------------------
# AC4: the gate decides which gain the line uses
# ---------------------------------------------------------------------------

def test_AC4_closed_gate_uses_the_venue_gain(tmp_path, monkeypatch):
    make_store(tmp_path, monkeypatch, all_files())
    props = {f"gain_{c.node}:Mult": 0.0 for c in sv.CHANNELS}  # gate closed: all 0
    view = sv.compute(snap_for(gate="closed", props=props))
    assert view["lines_are"] == "after_open_gate"
    assert all(c["gain_source"] == "venue" and c["db"] is not None for c in view["channels"])


def test_AC4_open_gate_uses_the_live_mult(tmp_path, monkeypatch):
    make_store(tmp_path, monkeypatch, all_files())
    props = {f"gain_{c.node}:Mult": 0.1 for c in sv.CHANNELS}  # -20 dB live
    props["gain_left_hp:Mult"] = 0.01                         # -40 dB live (e.g. a limiter cut)
    view = sv.compute(snap_for(gate="open", gains=[-1.0] * 8, props=props))
    k = by_key(view)
    assert view["lines_are"] == "live"
    assert k["left"]["gain_source"] == "live" and abs(k["left"]["db"][0] - (-40.0)) < 0.01
    assert abs(k["right"]["db"][0] - (-20.0)) < 0.01


def test_AC4_unknown_gate_is_drawn_like_open_from_the_venue(tmp_path, monkeypatch):
    make_store(tmp_path, monkeypatch, all_files())
    view = sv.compute(snap_for(gate="unknown"))
    assert view["lines_are"] == "worst_case"
    assert all(c["gain_source"] == "venue" and c["db"] is not None for c in view["channels"])


def test_muted_channels_draw_no_line(tmp_path, monkeypatch):
    make_store(tmp_path, monkeypatch, all_files())
    gains = [-20.0, -20.0, -20.0, -120.0, -120.0, -120.0, -120.0, -120.0]
    k = by_key(sv.compute(snap_for(gains=gains)))
    for key in ("sub2", "hp_l", "hp_r", "iem_l", "iem_r"):
        assert k[key]["state"] == "muted" and k[key]["db"] is None
        assert k[key]["reason"] == "muted (venue)"
    props = {f"gain_{c.node}:Mult": 0.1 for c in sv.CHANNELS}
    props["gain_sub1_lp:Mult"] = 0.0
    k = by_key(sv.compute(snap_for(gate="open", props=props)))
    assert k["sub1"]["state"] == "muted" and k["sub1"]["reason"] == "muted"


# ---------------------------------------------------------------------------
# AC6, the header, the snapshot readers
# ---------------------------------------------------------------------------

def test_AC6_limits_and_delays(tmp_path, monkeypatch):
    make_store(tmp_path, monkeypatch, all_files())
    props = {"delay_sub1_lp:Delay (s)": 0.0035}
    limits = {"left_hp": -33.85, "right_hp": -33.85, "sub1_lp": -14.87, "sub2_lp": -14.87}
    k = by_key(sv.compute(snap_for(props=props, limits=limits)))
    assert k["left"]["limit_dbfs"] == -33.85 and k["sub1"]["limit_dbfs"] == -14.87
    assert k["hp_l"]["limit_dbfs"] is None  # monitors have no limiter
    assert k["sub1"]["delay_ms"] == 3.5 and k["left"]["delay_ms"] is None


def test_header_names_what_it_reflects(tmp_path, monkeypatch):
    make_store(tmp_path, monkeypatch, all_files(), gen="g12")
    view = sv.compute(snap_for())
    assert view["filters"] == {"loaded": "g12", "current": "g12", "restart_needed": False}
    assert view["venue"] == "test-venue" and view["gate"] == "closed"


def test_restart_needed_when_current_is_newer(tmp_path, monkeypatch):
    base = tmp_path / "coeffs"
    make_store(tmp_path, monkeypatch, all_files(), gen="g12")
    (base / "g13").mkdir()
    os.unlink(base / "current")
    os.symlink("g13", base / "current")
    view = sv.compute(snap_for())
    assert view["filters"] == {"loaded": "g12", "current": "g13", "restart_needed": True}
    assert by_key(view)["left"]["db"] is not None  # the loaded g12 is drawn


def test_props_union_reads_every_props_entry():
    from app.pw_helpers import CONVOLVER_NODE_NAME
    dump = [{"info": {"props": {"node.name": CONVOLVER_NODE_NAME}, "params": {"Props": [
        {"volume": 1.0, "params": ["channelVolumes", 1.0]},
        {"params": ["gain_left_hp:Mult", 0.1, "delay_left_hp:Delay (s)", 0.002]},
    ]}}}]
    u = sv.props_union(dump)
    assert u["gain_left_hp:Mult"] == 0.1 and u["delay_left_hp:Delay (s)"] == 0.002
    assert sv.props_union([]) is None


# ---------------------------------------------------------------------------
# The route, AC8
# ---------------------------------------------------------------------------

class FakeCollector:
    def __init__(self, gate="closed", venue="local-demo"):
        self._gate, self._venue = gate, venue

    def gate_state(self):
        return self._gate

    def get_gm_state(self):
        return {"venue_loaded": True, "persisted_venue": self._venue,
                "limiter": {"record": "ok", "channels": {"left_hp": {"dbfs": -33.85}}}}


@pytest.fixture()
def route_client(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from app import pw_helpers, gain_guard
    from app.setup_view_routes import router
    make_store(tmp_path, monkeypatch, all_files())

    async def fake_dump():
        return []

    def no_write(*a, **k):
        raise AssertionError("the setup view must not write")

    monkeypatch.setattr(pw_helpers, "pw_dump", fake_dump)
    monkeypatch.setattr(pw_helpers, "set_mult", no_write)
    monkeypatch.setattr(gain_guard, "guarded_set_mult", no_write)
    monkeypatch.setattr(gain_guard, "close_gate", no_write)
    app = FastAPI()
    app.include_router(router)
    app.state.cdsp = FakeCollector()
    with TestClient(app) as c:
        yield c


def test_AC8_route_is_get_only_and_writes_nothing(route_client):
    r = route_client.get("/api/v1/setup-view")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["venue"] == "local-demo" and body["gate"] == "closed"
    assert body["filters"]["loaded"] == "g1"
    assert by_key(body)["left"]["limit_dbfs"] == -33.85
    assert len(by_key(body)["left"]["db"]) == sv.N_POINTS
    assert route_client.post("/api/v1/setup-view").status_code == 405


class BrokenCollector:
    def gate_state(self):
        raise RuntimeError("GM socket gone")

    def get_gm_state(self):
        raise RuntimeError("GM socket gone")


def test_AC3_failed_inputs_read_as_unknown_never_500(route_client, monkeypatch):
    """Phase 2 mounts the view in the real page: a failing input (GM,
    pw-dump) is an unknown gate / unreadable gains, never an HTTP error."""
    from app import pw_helpers

    async def broken_dump():
        raise OSError("pw-dump not found")

    monkeypatch.setattr(pw_helpers, "pw_dump", broken_dump)
    route_client.app.state.cdsp = BrokenCollector()
    r = route_client.get("/api/v1/setup-view")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["gate"] == "unknown" and body["lines_are"] == "worst_case"
    assert body["venue"] is None
    for c in body["channels"]:
        assert c["db"] is None and c["state"] == "unreadable", c


def test_AC3_no_collector_reads_as_unknown(route_client):
    route_client.app.state.cdsp = None
    r = route_client.get("/api/v1/setup-view")
    assert r.status_code == 200, r.text
    assert r.json()["gate"] == "unknown"


def test_AC8_budget_eight_real_filters(tmp_path, monkeypatch):
    """The shipped 16k-tap filters, all 8 channels, well under the 2 s budget."""
    src = REPO / "configs" / "coeffs" / "markaudio-ultimax-200hz"
    files = {n: sf.read(str(src / n), dtype="float64")[0] for n in SPEAKER_FILES}
    files["dirac.wav"] = sf.read(str(REPO / "configs" / "coeffs" / "dirac.wav"), dtype="float64")[0]
    make_store(tmp_path, monkeypatch, files)
    sv._CACHE.clear()
    t0 = time.monotonic()
    view = sv.compute(snap_for())
    assert time.monotonic() - t0 < 1.0
    assert all(c["db"] is not None for c in view["channels"])
