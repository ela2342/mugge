"""Venue selection and audio gate REST endpoints (US-113 Phase 4).

Endpoints:
    GET  /api/v1/venue/list       List available venue configs
    GET  /api/v1/venue/current    Get active venue name + gate status
    POST /api/v1/venue/select     Load a venue config by name
    GET  /api/v1/venue/detail     Load venue YAML for display (local parse)
    POST /api/v1/venue/gate/open  Open the audio gate (D-063)
    POST /api/v1/venue/gate/close Close the audio gate (D-063)

All venue/gate operations go through the GraphManager RPC (port 4002);
gate close also zeroes and reads back every gain_* via pw-cli (F-439 B1).
The detail endpoint parses the venue YAML locally for channel display.

Safety:
    - Gate open requires explicit operator action + confirmation dialog (UI).
    - Gate open is refused (409) while a mute sweep runs or after a mute
      that was not verified, before any GM call (AE M4, Arch e0ed61b9).
    - Gate close is always safe: GM closes the gate, then every gain_* is
      zeroed and confirmed at 0 (gain_guard.mute_all), else 502.
    - Watchdog mute closes the gate automatically (Phase 3 must-fix).
"""

from __future__ import annotations

import logging
import os
import socket
import sys

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel

log = logging.getLogger(__name__)

MOCK_MODE = os.environ.get("PI_AUDIO_MOCK", "1") == "1"

GM_HOST = os.environ.get("PI4AUDIO_GM_HOST", "127.0.0.1")
GM_PORT = int(os.environ.get("PI4AUDIO_GM_PORT", "4002"))

# Path to measurement client modules (graph_manager_client).
_MEASUREMENT_SRC = os.path.join(
    os.path.dirname(__file__), "..", "..", "measurement"
)
if _MEASUREMENT_SRC not in sys.path:
    sys.path.insert(0, _MEASUREMENT_SRC)

router = APIRouter(prefix="/api/v1/venue", tags=["venue"])


# -- Request models ---------------------------------------------------------

class VenueSelectRequest(BaseModel):
    venue: str


# -- GM RPC helper ----------------------------------------------------------

def _gm_client():
    """Create and connect a GraphManager client (real or mock)."""
    from graph_manager_client import GraphManagerClient, MockGraphManagerClient

    if MOCK_MODE:
        client = MockGraphManagerClient(host=GM_HOST, port=GM_PORT)
    else:
        client = GraphManagerClient(host=GM_HOST, port=GM_PORT)
    client.connect()
    return client


# -- Endpoints --------------------------------------------------------------

@router.get("/list")
async def list_venues():
    """List available venue configs from GraphManager."""
    try:
        gm = _gm_client()
        try:
            venues = gm.list_venues()
        finally:
            gm.close()
    except (OSError, TimeoutError, ConnectionError) as exc:
        log.warning("GM unreachable for list_venues: %s", exc)
        # Fallback: list from local venue.py
        from .venue import list_venues as local_list
        venues = local_list()

    return {"venues": venues}


@router.get("/current")
async def get_current():
    """Get active venue name and gate status."""
    try:
        gm = _gm_client()
        try:
            gate = gm.get_gate()
        finally:
            gm.close()
    except (OSError, TimeoutError, ConnectionError) as exc:
        log.warning("GM unreachable for get_gate: %s", exc)
        return JSONResponse(
            status_code=502,
            content={"error": "gm_unreachable",
                     "detail": f"GraphManager not reachable: {exc}"},
        )

    return {
        "venue": gate.get("venue"),
        "gate_open": gate.get("gate_open", False),
        "has_pending_gains": gate.get("has_pending_gains", False),
    }


@router.post("/select")
async def select_venue(body: VenueSelectRequest):
    """Load a venue config by name via GraphManager RPC."""
    from .venue import _SAFE_NAME

    if not _SAFE_NAME.match(body.venue):
        return JSONResponse(
            status_code=400,
            content={"error": "invalid_venue_name",
                     "detail": "Venue name contains invalid characters"},
        )

    try:
        gm = _gm_client()
        try:
            gm.set_venue(body.venue)
            gate = gm.get_gate()
        finally:
            gm.close()
    except (OSError, TimeoutError, ConnectionError) as exc:
        log.warning("GM unreachable for set_venue: %s", exc)
        return JSONResponse(
            status_code=502,
            content={"error": "gm_unreachable",
                     "detail": f"GraphManager not reachable: {exc}"},
        )
    except Exception as exc:
        return JSONResponse(
            status_code=400,
            content={"error": "set_venue_failed", "detail": str(exc)},
        )

    return {
        "ok": True,
        "venue": body.venue,
        "gate_open": gate.get("gate_open", False),
        "has_pending_gains": gate.get("has_pending_gains", False),
    }


@router.get("/detail")
async def venue_detail(name: str):
    """Load venue YAML for display (local parse, no GM RPC needed)."""
    from .venue import load_venue, CHANNEL_KEYS, CHANNEL_TO_GAIN_NODE

    try:
        data = load_venue(name)
    except ValueError as exc:
        return JSONResponse(
            status_code=400,
            content={"error": "invalid_venue", "detail": str(exc)},
        )

    channels = []
    for ch_key in CHANNEL_KEYS:
        ch = data["channels"][ch_key]
        channels.append({
            "key": ch_key,
            "gain_node": CHANNEL_TO_GAIN_NODE[ch_key],
            "gain_db": ch["gain_db"],
            "gain_mult": data["gains"][CHANNEL_TO_GAIN_NODE[ch_key]],
            "delay_ms": ch["delay_ms"],
            "coefficients": ch["coefficients"],
        })

    return {
        "name": data.get("name", name),
        "description": data.get("description", ""),
        "channels": channels,
    }


def _open_refusal(gain_guard) -> JSONResponse | None:
    if gain_guard.mute_in_progress():
        error, detail = "mute_in_progress", "a mute is still running"
    elif gain_guard.mute_unverified():
        error, detail = ("mute_unverified",
                         "the last mute was not verified; MUTE first")
    else:
        return None
    log.warning("Open Gate refused: %s", error)
    return JSONResponse(status_code=409,
                        content={"ok": False, "error": error, "detail": detail})


@router.post("/gate/open")
async def gate_open():
    """Open the audio gate (D-063). Requires a venue to be loaded.

    Refused with 409 before any GM call while a mute sweep runs
    (``mute_in_progress``) or while the last mute is not verified
    (``mute_unverified``): only a verified MUTE clears that (AE 129f8924
    M4, Arch e0ed61b9).
    """
    from . import gain_guard

    refusal = _open_refusal(gain_guard)
    if refusal is not None:
        return refusal
    gain_guard.note_level_raise()   # F-580 (AE 2): before the gate opens
    try:
        gm = _gm_client()
        try:
            gm.open_gate()
            gate = gm.get_gate()
        finally:
            gm.close()
    except (OSError, TimeoutError, ConnectionError) as exc:
        log.warning("GM unreachable for open_gate: %s", exc)
        return JSONResponse(
            status_code=502,
            content={"error": "gm_unreachable",
                     "detail": f"GraphManager not reachable: {exc}"},
        )
    except Exception as exc:
        # UX r2 b8717e63 states 2/3: a limiter refusal in the UX words.
        from . import limiter_indicators
        reason = str(exc).split("failed: ", 1)[-1]
        # F-320 E: GM's stable code while it confirms every gain at 0; the
        # browser shows the UX text for the code (UX r1 74edd8a7).
        if reason.split(":", 1)[0] == "gate_state_unknown":
            log.warning("Open Gate refused: %s", reason)
            return JSONResponse(
                status_code=409,
                content={"ok": False, "error": "gate_state_unknown", "detail": reason},
            )
        limiter = limiter_indicators.refusal_message(reason)
        if limiter is not None:
            log.warning("Open Gate refused by the limiter guard: %s", reason)
            return JSONResponse(
                status_code=409,
                content={"ok": False, "error": limiter[0], "detail": limiter[1],
                         "reason": reason},
            )
        return JSONResponse(
            status_code=400,
            content={"error": "open_gate_failed", "detail": str(exc)},
        )

    return {
        "ok": True,
        "gate_open": gate.get("gate_open", True),
        "venue": gate.get("venue"),
    }


@router.post("/gate/close")
async def gate_close():
    """Close the audio gate (D-063) and confirm every gain at 0.

    Same sweep as MUTE (``gain_guard.mute_all``, AE e5933338 G1): GM's
    close zeroes only its fixed 8 names.  An unreachable GM is
    ``close_gate_failed``.
    """
    from . import gain_guard

    result = await gain_guard.mute_all()
    if not result.ok:
        return JSONResponse(
            status_code=502,
            content={"ok": False, "error": result.error,
                     "detail": result.detail, **result.fields()},
        )
    return {"ok": True, "gate_open": False, "zeroed": list(result.zeroed)}
