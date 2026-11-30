"""US-184 "What the setup does": the per-channel curves of the running setup.

UX design r1 (89151e3f), AE facts (7d0251e2), PO story r1 (daf160cd).

For each USBStreamer output channel the curve is the level (dBFS) at that
output for a 0 dBFS sine at its input, BEFORE the limiter (AE (a)):

    |H_FIR(f)| in dB  +  the channel gain in dB  (+ 6.02 dB for a sub)

- H_FIR is the filter PipeWire RUNS: the LOADED coefficient generation
  (coeffs_store.loaded_generation), not ``current``. After a deploy and before
  the restart the two differ; the view names both.
- The gain: with the gate OPEN, the live Mult of the channel's gain node
  (pw-dump). With the gate CLOSED, the active venue's gain_db, i.e. what Open
  Gate applies ("after OPEN GATE", AC4). With the gate UNKNOWN, the venue gain
  as well (drawn as OPEN, the worst case, AE).
- Subs: each sub's convolver input is Mixxx L + R summed, so the sub curve is
  drawn for the same sine on L and R: +20*log10(2) = +6.02 dB (AE (b)).
- Muted (gain_db <= -120, or Mult 0): no curve (AE).
- Limits: the per-speaker limiter threshold (sample-peak dBFS) from the record
  GM uses (get_state.limiter.channels[node].dbfs), AC6.
- Delays: the running delay nodes' "Delay (s)" (pw-dump), in ms.
- Anything that can't be read gives NO curve for that channel and says why
  (AC3): no guessing, no fallback to the repo.

Read-only (AC8): nothing here writes to PipeWire, GM or the store.
"""

from __future__ import annotations

import logging
import math
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import numpy as np

log = logging.getLogger(__name__)

# room_correction (coeffs_store) is a sibling of web-ui, as in filter_routes.
_RC_DIR = Path(__file__).resolve().parent.parent.parent / "room-correction"
if str(_RC_DIR) not in sys.path:
    sys.path.insert(0, str(_RC_DIR))

F_MIN_HZ = 20.0
F_MAX_HZ = 20000.0
N_POINTS = 200
SUM_LR_DB = 20.0 * math.log10(2)  # +6.02 dB, the same sine on L and R
MUTED_DB = -120.0                 # venue.GAIN_DB_MUTE_THRESHOLD
FLOOR = 1e-12                     # |H| floor before dB (a true 0 reads -240 dB)


@dataclass(frozen=True)
class Channel:
    key: str        # API key
    label: str      # legend name (UX section 1)
    index: int      # USBStreamer output, 0-based
    venue_key: str  # venue YAML channel key (venue.CHANNEL_KEYS)
    node: str       # conf node suffix: gain_<node>, delay_<node>, limiter record node
    file: str       # the coefficient file the conf loads for this channel
    sum_lr: bool    # a sub: input = Mixxx L + R
    speaker: bool   # has a limiter


CHANNELS = (
    Channel("left", "Left", 0, "1_sat_l", "left_hp", "combined_left_hp.wav", False, True),
    Channel("right", "Right", 1, "2_sat_r", "right_hp", "combined_right_hp.wav", False, True),
    Channel("sub1", "Sub 1", 2, "3_sub1_lp", "sub1_lp", "combined_sub1_lp.wav", True, True),
    Channel("sub2", "Sub 2", 3, "4_sub2_lp", "sub2_lp", "combined_sub2_lp.wav", True, True),
    Channel("hp_l", "HP L", 4, "5_eng_l", "hp_l", "dirac.wav", False, False),
    Channel("hp_r", "HP R", 5, "6_eng_r", "hp_r", "dirac.wav", False, False),
    Channel("iem_l", "IEM L", 6, "7_iem_l", "iem_l", "dirac.wav", False, False),
    Channel("iem_r", "IEM R", 7, "8_iem_r", "iem_r", "dirac.wav", False, False),
)


def freqs_hz() -> np.ndarray:
    """The plotted frequencies: N_POINTS log-spaced from 20 Hz to 20 kHz."""
    return np.geomspace(F_MIN_HZ, F_MAX_HZ, N_POINTS)


# ---------------------------------------------------------------------------
# The filter magnitude
# ---------------------------------------------------------------------------

def fir_db(h: np.ndarray, rate: int, f: np.ndarray, chunk: int = 25) -> np.ndarray:
    """|H(f)| in dB of an FIR ``h`` sampled at ``rate``, at exactly the
    frequencies ``f``: the DTFT sum over the taps, no FFT-bin interpolation
    (exact also on a steep stop-band slope; AC7b within 0.1 dB). Evaluated in
    chunks of ``chunk`` frequencies to bound the memory (25 x 16k complex).
    """
    h = np.asarray(h, dtype=np.float64)
    if h.ndim != 1 or h.size == 0:
        raise ValueError("filter is not a non-empty mono signal")
    n = np.arange(h.size)
    mag = np.empty(len(f))
    for i in range(0, len(f), chunk):
        w = (-2j * np.pi / rate) * np.asarray(f[i:i + chunk], dtype=np.float64)
        mag[i:i + chunk] = np.abs(np.exp(np.outer(w, n)) @ h)
    return 20.0 * np.log10(np.maximum(mag, FLOOR))


_CACHE: dict[tuple, np.ndarray] = {}


def file_db(path: Path, f: np.ndarray) -> np.ndarray:
    """fir_db of a coefficient WAV, cached by path + mtime + size (files of a
    generation are read-only, so the 4 dirac channels share one evaluation)."""
    import soundfile as sf
    st = path.stat()
    key = (str(path), st.st_mtime_ns, st.st_size, f.size, float(f[0]), float(f[-1]))
    hit = _CACHE.get(key)
    if hit is not None:
        return hit
    data, rate = sf.read(str(path), dtype="float64", always_2d=True)
    db = fir_db(data[:, 0], int(rate), f)
    if len(_CACHE) > 32:
        _CACHE.clear()
    _CACHE[key] = db
    return db


# ---------------------------------------------------------------------------
# One consistent snapshot of the inputs, and the pure computation
# ---------------------------------------------------------------------------

@dataclass
class Filters:
    loaded: Optional[str] = None     # the generation PipeWire runs (None = unknown)
    current: Optional[str] = None    # the one `current` points at
    directory: Optional[Path] = None  # <store>/<loaded>, None if unreadable
    problem: str = ""                # why the filters can't be read


@dataclass
class Snapshot:
    gate: str = "unknown"                       # open | closed | unknown
    venue: Optional[str] = None
    venue_gains_db: Optional[dict] = None       # venue key -> gain_db; None = unreadable
    venue_problem: str = ""
    props: Optional[dict] = None                # convolver Props union; None = unreadable
    limits_dbfs: Optional[dict] = None          # record node -> dbfs; None = unreadable
    filters: Filters = field(default_factory=Filters)


def _db_of_mult(m) -> Optional[float]:
    try:
        m = float(m)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(m) or m < 0:
        return None
    return MUTED_DB - 1 if m == 0 else 20.0 * math.log10(m)


def channel_line(ch: Channel, snap: Snapshot, f: np.ndarray) -> dict:
    """The legend entry and (if possible) the curve for one channel."""
    out = {"key": ch.key, "label": ch.label, "index": ch.index, "sum_lr": ch.sum_lr,
           "state": "ok", "reason": "", "gain_db": None, "gain_source": None,
           "delay_ms": None, "limit_dbfs": None, "db": None}
    props = snap.props or {}
    d = props.get(f"delay_{ch.node}:Delay (s)")
    if isinstance(d, (int, float)) and math.isfinite(d) and d >= 0:
        out["delay_ms"] = round(float(d) * 1000.0, 3)
    if ch.speaker and snap.limits_dbfs is not None:
        lim = snap.limits_dbfs.get(ch.node)
        if isinstance(lim, (int, float)) and math.isfinite(lim):
            out["limit_dbfs"] = float(lim)

    # The gain that the curve uses (AE (a); AC4).
    if snap.gate == "open":
        out["gain_source"] = "live"
        g = None if snap.props is None else _db_of_mult(props.get(f"gain_{ch.node}:Mult"))
        if g is None:
            out.update(state="unreadable", reason="can't read the gain")
            return out
    else:
        out["gain_source"] = "venue"
        if snap.venue_gains_db is None:
            out.update(state="unreadable",
                       reason=f"can't read the gain ({snap.venue_problem or 'no venue'})")
            return out
        g = snap.venue_gains_db.get(ch.venue_key)
        if not isinstance(g, (int, float)) or not math.isfinite(g):
            out.update(state="unreadable", reason="can't read the gain")
            return out
        g = float(g)
    if g <= MUTED_DB:
        out.update(state="muted", gain_db=None,
                   reason="muted" if out["gain_source"] == "live" else "muted (venue)")
        return out
    out["gain_db"] = round(g, 2)

    # The filter that PipeWire runs (AE (a); AC3).
    fl = snap.filters
    if fl.directory is None:
        out.update(state="unreadable", reason=f"can't read the filter ({fl.problem or 'unknown'})")
        return out
    try:
        h = file_db(fl.directory / ch.file, f)
    except Exception as exc:  # noqa: BLE001 — unreadable, never a guess
        log.warning("setup view: %s: %s", ch.file, exc)
        out.update(state="unreadable", reason=f"can't read the filter ({ch.file})")
        return out
    db = h + g + (SUM_LR_DB if ch.sum_lr else 0.0)
    out["db"] = [round(float(x), 2) for x in db]
    return out


def compute(snap: Snapshot, read_at: Optional[float] = None) -> dict:
    """The whole view from one snapshot. Pure: no I/O except the WAV reads."""
    f = freqs_hz()
    chans = [channel_line(ch, snap, f) for ch in CHANNELS]
    fl = snap.filters
    drawn = any(c["db"] is not None for c in chans)
    return {
        "read_at": time.strftime("%H:%M:%S", time.localtime(read_at or time.time())),
        "gate": snap.gate,
        "lines_are": {"open": "live", "closed": "after_open_gate"}.get(snap.gate, "worst_case"),
        "venue": snap.venue,
        "filters": {"loaded": fl.loaded, "current": fl.current,
                    "restart_needed": bool(fl.loaded and fl.current and fl.loaded != fl.current)},
        "freqs_hz": [round(float(x), 2) for x in f],
        "channels": chans,
        "message": "" if drawn else "Can't read the running setup",
    }


# ---------------------------------------------------------------------------
# Reading the live state (the only I/O; all read-only)
# ---------------------------------------------------------------------------

def props_union(pw_data: list) -> Optional[dict]:
    """Every key/value of every Props ``params`` entry of the convolver node
    (the union: one entry carries the gains, another the audioconvert keys)."""
    from .pw_helpers import CONVOLVER_NODE_NAME
    for obj in pw_data or []:
        info = obj.get("info") or {}
        if (info.get("props") or {}).get("node.name") != CONVOLVER_NODE_NAME:
            continue
        out = {}
        for entry in (info.get("params") or {}).get("Props") or []:
            params = entry.get("params") if isinstance(entry, dict) else None
            if isinstance(params, list):
                for i in range(0, len(params) - 1, 2):
                    if isinstance(params[i], str):
                        out[params[i]] = params[i + 1]
        return out
    return None


def read_filters() -> Filters:
    from room_correction import coeffs_store as cs
    fl = Filters()
    try:
        base = cs.root()
        fl.current = cs.current_generation(base)
        fl.loaded = cs.loaded_generation()
        if fl.loaded is None:
            fl.problem = "the loaded generation is unknown"
        elif not cs.check_generation(fl.loaded, base):
            fl.problem = f"generation {fl.loaded} is missing or damaged"
        else:
            fl.directory = base / fl.loaded
    except Exception as exc:  # noqa: BLE001
        log.warning("setup view: coefficient store: %s", exc)
        fl.problem = "the coefficient store can't be read"
    return fl


def read_venue(name: Optional[str]) -> tuple[Optional[dict], str]:
    if not name:
        return None, "no venue loaded"
    from .venue import load_venue
    try:
        data = load_venue(name)
    except ValueError as exc:
        return None, str(exc)
    except Exception as exc:  # noqa: BLE001
        log.warning("setup view: venue %s: %s", name, exc)
        return None, f"venue {name} can't be read"
    gains = {}
    for key, ch in (data.get("channels") or {}).items():
        g = ch.get("gain_db") if isinstance(ch, dict) else None
        gains[key] = float(g) if isinstance(g, (int, float)) else None
    return gains, ""


def read_gate(cdsp) -> str:
    from . import gain_guard
    try:
        state = cdsp.gate_state() if cdsp is not None else "unknown"
        if gain_guard.mute_unverified() or gain_guard.mute_in_progress():
            state = "unknown"  # never "closed" before a verified mute (F-439)
    except Exception as exc:  # noqa: BLE001
        log.warning("setup view: gate state: %s", exc)
        state = "unknown"
    return state if state in ("open", "closed") else "unknown"


async def snapshot(cdsp) -> Snapshot:
    """Read every input once (gate, GM state, pw-dump, the store, the venue)."""
    import asyncio
    from .pw_helpers import pw_dump
    # Every input is read on its own: one that fails reads as unknown /
    # unreadable (AC3, no guess) and never fails the whole view.
    snap = Snapshot(gate=read_gate(cdsp))
    try:
        gm = cdsp.get_gm_state() if cdsp is not None else None
    except Exception as exc:  # noqa: BLE001
        log.warning("setup view: GM state: %s", exc)
        gm = None
    gm = gm if isinstance(gm, dict) else None
    if gm and gm.get("venue_loaded"):
        snap.venue = gm.get("persisted_venue")
    lim = (gm or {}).get("limiter") or {}
    if lim.get("record") == "ok":
        snap.limits_dbfs = {n: (c or {}).get("dbfs") for n, c in (lim.get("channels") or {}).items()}
    try:
        snap.props = props_union(await pw_dump() or [])
    except Exception as exc:  # noqa: BLE001
        log.warning("setup view: pw-dump: %s", exc)
        snap.props = None
    snap.filters = await asyncio.to_thread(read_filters)
    snap.venue_gains_db, snap.venue_problem = await asyncio.to_thread(read_venue, snap.venue)
    return snap
