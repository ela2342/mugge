"""WebSocket handler for the System view.

Pushes full system health data at ~1 Hz: CPU, temperature, memory,
PipeWire state, filter-chain/DSP state, per-process CPU breakdown.

In mock mode (PI_AUDIO_MOCK=1): each connected client gets its own
MockDataGenerator instance.

In real mode: data is assembled from SystemCollector (CPU, memory,
scheduling, uptime), PipeWireCollector (quantum, sample rate, xruns),
and FilterChainCollector (DSP/link health via GraphManager RPC).
"""

import asyncio
import json
import logging
import os
import time

from fastapi import WebSocket, WebSocketDisconnect, Query

from . import gain_guard

log = logging.getLogger(__name__)

MOCK_MODE = os.environ.get("PI_AUDIO_MOCK", "1") == "1"


async def ws_system(
    ws: WebSocket,
    scenario: str = Query("A"),
    freeze_time: str = Query("false"),
):
    """Push system health data at ~1 Hz."""
    await ws.accept()

    if MOCK_MODE:
        from .mock.mock_data import MockDataGenerator
        gen = MockDataGenerator(scenario=scenario, freeze_time=freeze_time.lower() == "true")
        log.info("System WS connected (mock, scenario=%s)", scenario)
        try:
            while True:
                data = gen.system()
                # F-056: Reflect quantum changes made via Config tab
                from .config_routes import _mock_quantum as current_q
                data["pipewire"]["quantum"] = current_q
                # US-126: Gate state for persistent banner
                # F-439: the per-request mock GM gate is always closed.
                if "gate" not in data:
                    data["gate"] = {"gate_open": False, "venue": None,
                                    "venue_loaded": False, "state": "closed"}
                data["gate"].setdefault(
                    "state", "open" if data["gate"].get("gate_open") else "closed")
                if gain_guard.mute_unverified() or gain_guard.mute_in_progress():
                    data["gate"].update(state="unknown", gate_open=False)
                data["gate"]["mute_unverified"] = gain_guard.mute_unverified()
                data["gate"]["mute_in_progress"] = gain_guard.mute_in_progress()
                data["is_muted"] = data["gate"]["state"] == "closed"
                data["thermal_limiter"] = _thermal_limiter_section(ws.app)
                # The mock has no GM limiter status: the chips read unknown,
                # unless the mock data sets them.
                data.setdefault("limiter", _limiter_section(ws.app, None))
                await ws.send_text(json.dumps(data))
                await asyncio.sleep(1.0)
        except WebSocketDisconnect:
            log.info("System WS disconnected")
        except Exception:
            log.exception("System WS error")
        return

    # Real mode — assemble from collectors.
    # UX (WS-A): graph/config values reach the browser on CHANGE (checked
    # every 0.25 s), the 1-Hz metrics at their sample rate, and at least one
    # message per second (the browser greys values after 3 s silence).
    log.info("System WS connected (real)")
    try:
        last_key = None
        last_sent = 0.0
        while True:
            data = _build_system_snapshot(ws.app)
            data["is_muted"] = data["gate"]["state"] == "closed"
            key = _change_key(data)
            now = time.monotonic()
            if key != last_key or now - last_sent >= _HEARTBEAT_S:
                await ws.send_text(json.dumps(data))
                last_key = key
                last_sent = now
            await asyncio.sleep(_CHANGE_CHECK_S)
    except WebSocketDisconnect:
        log.info("System WS disconnected")
    except Exception:
        log.exception("System WS error")


def _thermal_limiter_section(app) -> dict:
    """Latched limiter faults (AE 56043d31 C3): ``degraded`` while any exist."""
    limiter = getattr(app.state, "thermal_limiter", None)
    faults = limiter.faults() if limiter else []
    return {"degraded": bool(faults), "faults": faults}


def _limiter_section(app, cdsp_col) -> dict:
    """Per-speaker limiter chips (UX r2 b8717e63; app/limiter_indicators.py)."""
    from . import limiter_indicators, limiter_notices
    gm_limiter = cdsp_col.limiter_state() if cdsp_col else None
    # D-123: the no-data / user-set notices name the speakers in the chips'
    # tooltips (UX r4: no new status-bar item).
    try:
        from .speaker_routes import _read_yaml
        notices = limiter_notices.status_notices(gm_limiter, _read_yaml)
    except Exception:
        notices = []
    speakers = {c: n["speaker"] for n in notices for c in n.get("chips", [])}
    out = limiter_indicators.chips(
        gm_limiter, getattr(app.state, "backstop_detector", None), speakers)
    out["notices"] = notices
    return out


def _gate_section(cdsp_col) -> dict:
    """Build the gate state fragment from FilterChainCollector's GM state.

    ``state`` is ``open``/``closed``/``unknown`` (F-439): ``unknown`` when
    GM is unreachable, the last reading is stale, or the last mute was not
    verified.  ``gate_open`` is True only for a fresh open reading.
    ``mute_unverified`` is the latch itself, so the banner can tell a
    failed mute from an unreachable GM (UX 16265b4e W2).
    ``mute_in_progress``: a mute sweep is running (Arch 7baa0e59 D5; the
    banner shows MUTING, UX 428b03d6 W7).  The latch is set for the whole
    sweep, so the state is never "closed" before every gain reads 0.
    """
    if cdsp_col is None:
        state, reason = "unknown", "no_collector"
    elif hasattr(cdsp_col, "gate_state_reason"):
        state, reason = cdsp_col.gate_state_reason()
    else:   # a collector without the F-580 reason (older fakes)
        state, reason = cdsp_col.gate_state(), "unspecified"
    latched = gain_guard.mute_unverified()
    in_progress = gain_guard.mute_in_progress()
    if latched or in_progress:
        state = "unknown"  # never MUTED before a verified mute (Arch R3, D5)
        reason = "mute_in_progress" if in_progress else "mute_unverified"
    _log_gate_state_change(state, reason)
    gm_state = cdsp_col.get_gm_state() if cdsp_col else None
    if gm_state:
        return {
            "gate_open": state == "open",
            "venue": gm_state.get("persisted_venue"),
            "venue_loaded": gm_state.get("venue_loaded", False),
            "state": state,
            # F-580: the rule that decided the state (categorical).
            "state_reason": reason,
            "mute_unverified": latched,
            "mute_in_progress": in_progress,
            # F-320 E c2 (AE): why GM last closed the gate on its own.
            "close_reason": gm_state.get("close_reason"),
            # F-609 (Arch OK): the machine-readable form, for the re-zero
            # notice; the UI never parses close_reason.
            "close_reason_code": gm_state.get("close_reason_code"),
            "close_reason_channels": gm_state.get("close_reason_channels") or [],
            "close_reason_at_ms": gm_state.get("close_reason_at_ms"),
        }
    return {"gate_open": False, "venue": None, "venue_loaded": False,
            "state": state, "state_reason": reason, "mute_unverified": latched,
            "mute_in_progress": in_progress}


_last_gate_state: tuple | None = None


def _log_gate_state_change(state: str, reason: str) -> None:
    """F-580: one INFO line on every change of the reported (state, reason),
    so the stack log shows why the status bar read "not confirmed"."""
    global _last_gate_state
    if (state, reason) != _last_gate_state:
        log.info("Gate state for /ws/system: %s (%s)", state, reason)
        _last_gate_state = (state, reason)


# UX (WS-A) push cadence for /ws/system (real mode).
_CHANGE_CHECK_S = 0.25
_HEARTBEAT_S = 1.0


def _change_key(data: dict) -> str:
    """The snapshot without its wall-clock timestamp, for change detection."""
    return json.dumps({k: v for k, v in data.items() if k != "timestamp"},
                      sort_keys=True, default=str)


def _build_system_snapshot(app) -> dict:
    """Assemble the full system health snapshot from real collectors.

    Shape matches MockDataGenerator.system() for wire-format
    compatibility.
    """
    system_col = getattr(app.state, "system_collector", None)
    pw_col = getattr(app.state, "pw", None)
    cdsp_col = getattr(app.state, "cdsp", None)

    sys_snap = system_col.snapshot() if system_col else {}
    pw_snap = pw_col.snapshot() if pw_col else {}
    cdsp_snap = cdsp_col.dsp_health_snapshot() if cdsp_col else {}

    # Build camilladsp section, then override xruns from PipeWireCollector.
    # F-136: xruns default to None (unknown) — GM doesn't reliably expose
    # xrun counts (F-056). PipeWireCollector returns None when GM omits the
    # field; real values propagate when a proper data source is available.
    dsp_section = cdsp_snap if cdsp_snap else {
        "state": "Disconnected",
        "processing_load": 0.0,
        "capture_rate": 0,
        "playback_rate": 0,
        "rate_adjust": 1.0,
        "buffer_level": 0,
        "clipped_samples": 0,
        "xruns": None,
        "chunksize": 0,
        "gm_connected": False,
        "gm_mode": "standby",
        "gm_links_desired": None,
        "gm_links_actual": None,
        "gm_links_missing": None,
        "gm_convolver": "unknown",
    }
    pw_xruns = pw_snap.get("xruns")
    if pw_xruns is not None:
        dsp_section["xruns"] = pw_xruns

    # Scheduling comes from SystemCollector (TK-245: consolidated from
    # PipeWireCollector to avoid duplicate /proc PID scans).
    _default_sched = {
        "pipewire_policy": "SCHED_OTHER",
        "pipewire_priority": 0,
        "pipewire_found": False,
        "graphmgr_policy": "SCHED_OTHER",
        "graphmgr_priority": 0,
    }

    return {
        "timestamp": time.time(),
        "cpu": sys_snap.get("cpu", {
            "total_percent": 0.0,
            "per_core": [0.0, 0.0, 0.0, 0.0],
            "temperature": 0.0,
        }),
        "pipewire": {
            "quantum": pw_snap.get("quantum", 256),
            "sample_rate": pw_snap.get("sample_rate", 48000),
            "graph_state": pw_snap.get("graph_state", "unknown"),
            "scheduling": sys_snap.get("scheduling", _default_sched),
            "pw_connected": pw_snap.get("pw_connected", False),
        },
        "camilladsp": dsp_section,
        "memory": sys_snap.get("memory", {
            "used_mb": 0,
            "total_mb": 0,
            "available_mb": 0,
        }),
        "uptime_seconds": sys_snap.get("uptime_seconds"),
        "mode": cdsp_snap.get("gm_mode", "standby") if cdsp_snap else "standby",
        "safety_alerts": cdsp_col.safety_snapshot() if cdsp_col else {
            "gm_connected": False,
            "watchdog_latched": False,
            "watchdog_missing_nodes": [],
            "gain_integrity_ok": True,
            "gain_integrity_violations": [],
        },
        "processes": sys_snap.get("processes", {
            "mixxx_cpu": 0.0,
            "reaper_cpu": 0.0,
            "graphmgr_cpu": 0.0,
            "pipewire_cpu": 0.0,
            "labwc_cpu": 0.0,
        }),
        "gate": _gate_section(cdsp_col),
        "thermal_limiter": _thermal_limiter_section(app),
        "limiter": _limiter_section(app, cdsp_col),
    }
