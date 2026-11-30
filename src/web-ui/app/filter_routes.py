"""FIR filter generation, deployment, versioning and rollback REST endpoints.

POST /api/v1/filters/generate — Generate crossover FIR filters + PW config
POST /api/v1/filters/deploy — Close the gate, validate (AE thresholds), publish
                             a new coefficient generation (F-581)
POST /api/v1/filters/reload-pw — "Amps off?" confirmed: close the gate, restart
                             PipeWire; the gate stays closed (F-581)
GET  /api/v1/filters/versions — List coefficient generations per channel
GET  /api/v1/filters/active — The current generation, the loaded one, and
                             whether a restart is needed
POST /api/v1/filters/rollback — Re-point ``current`` to an earlier generation
POST /api/v1/filters/cleanup — Remove old generations (keeps N most recent)

F-581 (Architect 7c602b64 + 627ba451, owner "yes to all questions"): the one
shipped filter-chain conf reads /var/lib/mugge/coeffs/current/*.wav; deploys
never write a PipeWire conf (two same-name confs = two convolvers).

CPU-bound operations run in a thread pool to avoid blocking the event loop.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel, field_validator

from . import gain_guard
from .names import contained, safe_profile_name

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/filters", tags=["filters"])

# Add room-correction to import path
_RC_DIR = Path(__file__).resolve().parent.parent.parent / "room-correction"
if str(_RC_DIR) not in sys.path:
    sys.path.insert(0, str(_RC_DIR))

_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent.parent

# Resolve speaker config directories: Pi path first, then repo fallback.
# Matches speaker_routes.py pattern (PI4AUDIO_SPEAKERS_DIR env var).
_PI_SPEAKERS_DIR = Path(os.environ.get("PI4AUDIO_SPEAKERS_DIR", "/etc/pi4audio/speakers"))
_REPO_SPEAKERS_DIR = _PROJECT_ROOT / "configs" / "speakers"


def _speakers_base() -> Path:
    """Return the speakers config base directory (Pi path or repo fallback)."""
    if _PI_SPEAKERS_DIR.is_dir():
        return _PI_SPEAKERS_DIR
    if _REPO_SPEAKERS_DIR.is_dir():
        return _REPO_SPEAKERS_DIR
    return _REPO_SPEAKERS_DIR  # fallback even if missing


def _profiles_dir() -> Path:
    return _speakers_base() / "profiles"


def _identities_dir() -> Path:
    return _speakers_base() / "identities"


# F-348 (Arch N1): the generated conf stays in the run dir as a reference
# only, named so that nothing (conf.d globbing *.conf) can load it.
REFERENCE_CONF_NAME = "30-filter-chain-convolver.conf.reference"
REFERENCE_CONF_HEADER = ("# NOT DEPLOYABLE (F-348, Arch N1): a reference only. It has no limiters, no\n"
               "# backstop clamps and no delays; installing it would be a SECOND filter chain\n"
               "# under the same node names. Filters deploy through the coefficient store.\n")


def _hardware_dir() -> Path:
    """The hardware dir (PI4AUDIO_HARDWARE_DIR, as hardware_routes; on the Pi
    the cfgroot view), else configs/hardware next to configs/speakers."""
    env = os.environ.get("PI4AUDIO_HARDWARE_DIR")
    if env and Path(env).is_dir():
        return Path(env)
    return _speakers_base().parent / "hardware"

# Default directories (overridable via env vars for testing)
DEFAULT_OUTPUT_DIR = os.environ.get(
    "PI4AUDIO_FILTER_OUTPUT_DIR",
    str(_RC_DIR / "output"),
)
DEFAULT_SESSION_DIR = os.environ.get(
    "PI4AUDIO_SESSION_DIR",
    str(_RC_DIR / "sessions"),
)

_MANIFEST = "manifest.json"

# F-581: shipped identity (HP/IEM) and all-zero (no speaker) coefficients.
_SHIPPED_COEFFS = Path(os.environ.get(
    "MUGGE_COEFFS_SHIPPED_DIR", str(_PROJECT_ROOT / "configs" / "coeffs")))

DEFAULT_SAMPLE_RATE = 48000
DEFAULT_N_TAPS = 16384


class FilterGenerateRequest(BaseModel):
    """Request body for POST /api/v1/filters/generate."""
    profile: str
    mode: str = "crossover_only"
    target_phon: Optional[float] = None
    reference_phon: float = 80.0
    delays_ms: Optional[Dict[str, float]] = None
    gains_db: Optional[Dict[str, float]] = None
    n_taps: int = DEFAULT_N_TAPS
    sample_rate: int = DEFAULT_SAMPLE_RATE
    generate_pw_conf: bool = True

    @field_validator("profile")
    @classmethod
    def validate_profile(cls, v):
        # F-596: the name is joined into filesystem paths.
        return safe_profile_name(v)

    @field_validator("mode")
    @classmethod
    def validate_mode(cls, v):
        if v not in ("crossover_only", "crossover_plus_correction"):
            raise ValueError(
                "mode must be 'crossover_only' or 'crossover_plus_correction'"
            )
        return v

    @field_validator("n_taps")
    @classmethod
    def validate_n_taps(cls, v):
        if v not in (4096, 8192, 16384, 32768):
            raise ValueError("n_taps must be 4096, 8192, 16384, or 32768")
        return v

    @field_validator("sample_rate")
    @classmethod
    def validate_sample_rate(cls, v):
        if v not in (44100, 48000, 96000):
            raise ValueError("sample_rate must be 44100, 48000, or 96000")
        return v


class VerificationResult:
    """Compact verification result for JSON serialization."""
    def __init__(self, channel: str, d009_pass: bool, d009_peak_db: float,
                 min_phase_pass: bool, format_pass: bool):
        self.channel = channel
        self.d009_pass = d009_pass
        self.d009_peak_db = d009_peak_db
        self.min_phase_pass = min_phase_pass
        self.format_pass = format_pass

    def to_dict(self):
        return {
            "channel": self.channel,
            "d009_pass": bool(self.d009_pass),
            "d009_peak_db": round(float(self.d009_peak_db), 2),
            "min_phase_pass": bool(self.min_phase_pass),
            "format_pass": bool(self.format_pass),
            "all_pass": bool(self.d009_pass and self.min_phase_pass and self.format_pass),
        }


class FilterDeployRequest(BaseModel):
    """Request body for POST /api/v1/filters/deploy."""
    output_dir: str
    dry_run: bool = False


class ReloadPWRequest(BaseModel):
    """Request body for POST /api/v1/filters/reload-pw.

    ``confirmed`` is the owner's answer to "Amps off?" (F-581).
    """
    confirmed: bool = False


class RollbackRequest(BaseModel):
    """Request body for POST /api/v1/filters/rollback."""
    version_timestamp: str
    dry_run: bool = False


class CleanupRequest(BaseModel):
    """Request body for POST /api/v1/filters/cleanup."""
    confirmed: bool = False
    keep: int = 3
    dry_run: bool = False

    @field_validator("keep")
    @classmethod
    def validate_keep(cls, v):
        if v < 1:
            raise ValueError("keep must be >= 1")
        return v


def _load_correction_filters(session_dir: str, speakers: dict, n_taps: int) -> dict:
    """Load per-channel correction IRs from a measurement session directory.

    Looks for WAV files named ``ir_{spk_key}.wav`` in *session_dir*.
    Missing channels get a dirac (flat) placeholder.

    Returns a dict of {spk_key: np.ndarray}.
    """
    import soundfile as sf

    corrections = {}
    for spk_key in speakers:
        # Check flat session_dir first, then impulse_responses/ subdirectory
        # (measurement session saves speaker-key IRs there via GAP-6).
        ir_path = os.path.join(session_dir, f"ir_{spk_key}.wav")
        if not os.path.isfile(ir_path):
            ir_path = os.path.join(
                session_dir, "impulse_responses", f"ir_{spk_key}.wav")
        if os.path.isfile(ir_path):
            data, _sr = sf.read(ir_path, dtype="float64")
            if data.ndim > 1:
                data = data[:, 0]
            corrections[spk_key] = data
            log.info("Loaded correction IR for %s from %s", spk_key, ir_path)
        else:
            log.info("No correction IR for %s — using dirac", spk_key)
    return corrections


def _run_pipeline(req: FilterGenerateRequest) -> dict:
    """Run the FIR generation pipeline synchronously (called in thread pool).

    Returns a dict with output paths, verification results, and optional
    PW config content.
    """
    from config_generator import (
        load_profile_with_identities,
        validate_and_raise,
    )
    from room_correction.generate_profile_filters import generate_profile_filters
    from room_correction.export import export_filter
    from room_correction.verify import verify_d009, verify_minimum_phase, verify_format
    from room_correction.pw_config_generator import generate_filter_chain_conf

    # Load and validate profile
    profile, identities = load_profile_with_identities(
        req.profile,
        profiles_dir=str(_profiles_dir()),
        identities_dir=str(_identities_dir()),
    )
    validate_and_raise(profile, identities, identities_dir=str(_identities_dir()))

    n_taps = req.n_taps
    sr = req.sample_rate

    # Build correction filters based on mode
    correction_filters = None
    if req.mode == "crossover_plus_correction":
        session_dir = contained(DEFAULT_SESSION_DIR, req.profile)  # F-596
        if not os.path.isdir(session_dir):
            raise FileNotFoundError(
                f"Session directory not found: {session_dir}"
            )
        from room_correction.correction import generate_correction_filter
        raw_irs = _load_correction_filters(
            session_dir, profile["speakers"], n_taps,
        )
        correction_filters = {}
        for spk_key, ir in raw_irs.items():
            correction_filters[spk_key] = generate_correction_filter(
                ir, n_taps=n_taps, sr=sr,
                target_phon=req.target_phon,
                reference_phon=req.reference_phon,
            )

    # Delegate to topology-agnostic pipeline. F-581: one dir per run, so a
    # deploy takes exactly the files of that run.
    timestamp = datetime.now()
    ts = timestamp.strftime("%Y%m%d_%H%M%S")
    output_dir = contained(DEFAULT_OUTPUT_DIR, req.profile, ts)  # F-596

    combined_filters = generate_profile_filters(
        profile=profile,
        identities=identities,
        correction_filters=correction_filters,
        n_taps=n_taps,
        sr=sr,
    )

    # Export WAV files
    os.makedirs(output_dir, exist_ok=True)
    output_paths = {}
    for spk_key, fir in combined_filters.items():
        filename = f"combined_{spk_key}_{ts}.wav"
        path = os.path.join(output_dir, filename)
        export_filter(fir, path, n_taps=n_taps, sr=sr)
        output_paths[spk_key] = path

    # Verify all generated filters
    verifications = []
    all_pass = True
    for name, path in sorted(output_paths.items()):
        d009 = verify_d009(path)
        min_phase = verify_minimum_phase(path)
        fmt = verify_format(path, expected_taps=n_taps, expected_sr=sr)

        vr = VerificationResult(
            channel=name,
            d009_pass=d009.passed,
            d009_peak_db=d009.details.get("max_gain_db", 0.0),
            min_phase_pass=min_phase.passed,
            format_pass=fmt.passed,
        )
        verifications.append(vr)
        if not vr.to_dict()["all_pass"]:
            all_pass = False

    # Extract crossover info for response
    crossover_raw = profile.get("crossover", {}).get("frequency_hz")
    if isinstance(crossover_raw, list):
        crossover_freq_hz = crossover_raw
    else:
        crossover_freq_hz = crossover_raw
    slope = profile.get("crossover", {}).get("slope_db_per_oct", 48)

    result = {
        "profile": req.profile,
        "mode": req.mode,
        "output_dir": output_dir,
        "channels": {name: str(path) for name, path in sorted(output_paths.items())},
        "verification": [v.to_dict() for v in verifications],
        "all_pass": all_pass,
        "n_taps": n_taps,
        "sample_rate": sr,
        "crossover_freq_hz": crossover_freq_hz,
        "slope_db_per_oct": slope,
    }

    # F-581: the deploy reads this manifest (which file is which speaker).
    Path(output_dir, _MANIFEST).write_text(json.dumps({
        "profile": req.profile, "timestamp": ts, "n_taps": n_taps,
        "sample_rate": sr, "all_pass": all_pass,
        "files": {k: os.path.basename(v) for k, v in output_paths.items()},
    }, indent=1, sort_keys=True))

    # Generate PW filter-chain .conf (a reference artifact in the run dir
    # only; F-581: it is never deployed)
    if req.generate_pw_conf:
        pw_conf = generate_filter_chain_conf(
            req.profile,
            filter_paths={
                spk_key: str(output_paths.get(spk_key, ""))
                for spk_key in profile["speakers"]
            },
            gains_db=req.gains_db,
            delays_ms=req.delays_ms,
            profiles_dir=str(_profiles_dir()),
            identities_dir=str(_identities_dir()),
            validate=False,  # Already validated above
        )
        pw_conf_path = os.path.join(output_dir, REFERENCE_CONF_NAME)
        Path(pw_conf_path).write_text(REFERENCE_CONF_HEADER + pw_conf)
        result["pw_conf_path"] = pw_conf_path

    return result


@router.post("/generate")
async def generate_filters(req: FilterGenerateRequest):
    """Generate crossover FIR filters and PW config from a speaker profile.

    Runs the full pipeline: crossover generation, filter combination,
    WAV export, D-009/minimum-phase verification, and PW config generation.

    The computation runs in a thread pool to avoid blocking the event loop.
    """
    from room_correction.crossover import CrossoverSpecError

    try:
        result = await asyncio.to_thread(_run_pipeline, req)
    except FileNotFoundError as e:
        return JSONResponse(
            status_code=404,
            content={"error": "profile_not_found", "detail": str(e)},
        )
    except CrossoverSpecError as e:
        # F-374: an unsupported stored crossover is the user's to fix.
        return JSONResponse(
            status_code=400,
            content={"error": "invalid_crossover",
                     "detail": (f"Profile {req.profile}: {e}. "
                                f"Fix it in the speaker editor.")},
        )
    except Exception as e:
        log.exception("Filter generation failed for profile %r", req.profile)
        return JSONResponse(
            status_code=500,
            content={"error": "generation_failed", "detail": str(e)},
        )

    status = 200 if result["all_pass"] else 207  # 207 = Multi-Status (partial success)
    return JSONResponse(content=result, status_code=status)


@router.get("/target-curve")
async def get_target_curve(
    curve: str = "harman",
    phon: Optional[float] = None,
    reference: float = 80.0,
    n_points: int = 256,
):
    """Return a target curve as JSON frequency/dB pairs.

    Used by the spectrum display to render a visual overlay of the
    selected target curve, optionally with ISO 226 loudness compensation.

    Parameters
    ----------
    curve : str
        Target curve name: 'flat', 'harman', or 'pa'.
    phon : float, optional
        If provided, apply ISO 226 equal-loudness compensation for this
        playback level (20-90 phon).
    reference : float
        Reference loudness level (default 80 phon).
    n_points : int
        Number of frequency points in the response (default 256).
    """
    try:
        import numpy as np
        from room_correction.target_curves import get_target_curve as _get_curve

        freqs = np.logspace(np.log10(20), np.log10(20000), n_points)
        db = _get_curve(curve, freqs, target_phon=phon, reference_phon=reference)

        return {
            "curve": curve,
            "phon": phon,
            "reference": reference,
            "freqs": [round(float(f), 1) for f in freqs],
            "db": [round(float(d), 2) for d in db],
        }
    except ValueError as e:
        return JSONResponse(
            status_code=400,
            content={"error": "invalid_parameter", "detail": str(e)},
        )
    except Exception as e:
        log.exception("Failed to compute target curve")
        return JSONResponse(
            status_code=500,
            content={"error": "computation_failed", "detail": str(e)},
        )


@router.get("/target-curves")
async def list_target_curves():
    """List available target curve names for the profile form dropdown."""
    return {
        "curves": [
            {"name": "flat", "label": "Flat", "description": "Uniform response. Baseline reference."},
            {"name": "harman", "label": "Harman", "description": "Bass shelf +3dB, treble rolloff. Best for 75-85 dB SPL."},
            {"name": "pa", "label": "PA / Psytrance", "description": "Sub-bass +1.5dB, gentle treble rolloff. For 95-105 dB SPL."},
        ]
    }


@router.get("/profiles")
async def list_profiles():
    """List available speaker profiles for filter generation."""
    profiles = []
    pdir = _profiles_dir()
    if pdir.is_dir():
        for p in sorted(pdir.glob("*.yml")):
            profiles.append(p.stem)
    return {"profiles": profiles}


# ---------------------------------------------------------------------------
# Deploy, restart, generations (F-581; replaces US-090 T-090-2/3)
# ---------------------------------------------------------------------------

AMPS_OFF_TEXT = (
    "Amps off? New filters take effect when the audio engine restarts. The "
    "restart resets the USBStreamer, which can thump through the amps. "
    "Outputs stay muted afterwards; press MUTED · Apply venue levels… when "
    "you are ready.")
RESTART_NEEDED_TEXT = "Filters changed, restart needed."


def _store():
    from room_correction import coeffs_store
    return coeffs_store


def _inside(path: str, base: str) -> bool:
    real, rbase = os.path.realpath(path), os.path.realpath(base)
    return os.path.commonpath([real, rbase]) == rbase and real != rbase


def _run_deploy(req: FilterDeployRequest) -> dict:
    """Validate one generate run (AE thresholds) and publish it as g<N+1>.

    Called in a thread. The endpoint has already closed the gate.
    """
    from config_generator import load_profile_with_identities
    cs = _store()

    run_dir = req.output_dir
    if not os.path.isdir(run_dir):
        raise FileNotFoundError(f"Output directory not found: {run_dir}")
    try:
        manifest = json.loads(Path(run_dir, _MANIFEST).read_text())
    except (OSError, ValueError):
        return {"deployed": False, "reason": "no_filters",
                "detail": f"No generate run (manifest) in {run_dir}",
                "verification": []}

    profile, identities = load_profile_with_identities(
        manifest["profile"], profiles_dir=str(_profiles_dir()),
        identities_dir=str(_identities_dir()))
    try:
        slots = cs.plan(profile, identities)
    except cs.StoreError as exc:
        return {"deployed": False, "reason": "profile_does_not_fit",
                "detail": str(exc), "verification": []}

    files = {cs.DIRAC: str(_SHIPPED_COEFFS / cs.DIRAC)}
    labels = {}
    for name, slot in slots.items():
        spk = slot["speaker"]
        if spk is None:
            files[name] = str(_SHIPPED_COEFFS / "zero.wav")
            continue
        fname = manifest.get("files", {}).get(spk)
        if not fname or "/" in fname:
            return {"deployed": False, "reason": "no_filters",
                    "detail": f"run has no file for speaker {spk}",
                    "verification": []}
        files[name] = os.path.join(run_dir, fname)
        labels[spk] = fname

    ok, findings = cs.validate_set({n: files[n] for n in slots}, slots)
    if not ok:
        return {"deployed": False, "reason": "validation_failed",
                "detail": "Deployment refused: " + cs.refusal_text(findings),
                "verification": findings}
    if req.dry_run:
        return {"deployed": False, "dry_run": True, "verification": findings,
                "detail": "Dry run: the filters pass; nothing was changed."}

    # Limiter guard G2 (Arch d5131c54): each speaker channel's f_max, by the
    # same function the conf's limiter thresholds were computed with.
    from limiter_ceilings import fir_f_max
    f_max = {n: fir_f_max(files[n]) for n in slots}
    # F-348 C1/C5: the generation's limiter.json recomputed for these FIRs
    # and this profile, and its delays.json; GM applies them at open_gate.
    try:
        records = cs.records_for(files, manifest["profile"], profile, identities,
                                 _hardware_dir())
    except cs.StoreError as exc:
        return {"deployed": False, "reason": "records_refused",
                "detail": f"Deployment refused: {exc}", "verification": findings}
    gen = cs.publish(files, {
        "profile": manifest["profile"], "timestamp": manifest.get("timestamp"),
        "source_run": os.path.realpath(run_dir), "speakers": labels,
        "slots": {n: s["speaker"] for n, s in slots.items()},
        "f_max_hz": {n: None if v is None else round(v, 1) for n, v in f_max.items()}},
        records=records)
    return {
        "deployed": True,
        "dry_run": False,
        "generation": gen,
        "deployed_paths": [str(cs.root() / gen / n) for n in cs.NAMES],
        "verification": findings,
        "reload_required": True,
        "restart_required": True,
        "gate": "closed",
        "reload_warning": AMPS_OFF_TEXT,
    }


async def _close_gate_or_refuse(action: str) -> JSONResponse | None:
    muted = await gain_guard.mute_all()
    if muted.ok:
        return None
    log.warning("%s refused: the gate did not close (%s)", action, muted.error)
    return JSONResponse(status_code=409, content={
        "error": "gate_not_closed",
        "detail": f"{action} needs the gate closed first; MUTE failed "
                  f"({muted.error}: {muted.detail})",
        **muted.fields()})


@router.post("/deploy")
async def deploy_filters_endpoint(req: FilterDeployRequest):
    """Deploy one generate run (F-581).

    Closes the gate, validates every speaker file against the AE thresholds
    (format, D-009, high-pass / low-pass bounds), then writes a new
    generation and switches ``current``. PipeWire still runs the old
    filters until POST /reload-pw (the "Amps off?" step).
    """
    if not _inside(req.output_dir, DEFAULT_OUTPUT_DIR):
        return JSONResponse(
            status_code=400,
            content={
                "error": "invalid_output_dir",
                "detail": "output_dir must be within the server's output directory.",
            },
        )
    if not req.dry_run:
        refused = await _close_gate_or_refuse("Filter deploy")
        if refused is not None:
            return refused
    try:
        result = await asyncio.to_thread(_run_deploy, req)
    except FileNotFoundError as e:
        return JSONResponse(
            status_code=404,
            content={"error": "not_found", "detail": str(e)},
        )
    except Exception as e:
        log.exception("Filter deployment failed")
        return JSONResponse(
            status_code=500,
            content={"error": "deploy_failed", "detail": str(e)},
        )

    if not result["deployed"] and not result.get("dry_run"):
        return JSONResponse(status_code=422, content=result)

    return JSONResponse(content=result, status_code=200)


def _restart_pipewire() -> bool:
    from room_correction.deploy import reload_pipewire
    return reload_pipewire()


@router.post("/reload-pw")
async def reload_pw_endpoint(req: ReloadPWRequest):
    """Apply the current generation: close the gate, restart PipeWire.

    ``confirmed: true`` is the answer to "Amps off?" (F-581, owner-approved
    flow). PipeWire comes back with every gain at 0, so the gate stays
    closed until the owner opens it.
    """
    if not req.confirmed:
        return JSONResponse(
            status_code=400,
            content={"error": "confirmation_required", "detail": AMPS_OFF_TEXT},
        )
    refused = await _close_gate_or_refuse("Audio engine restart")
    if refused is not None:
        return refused

    log.warning("PipeWire restart requested via API (amps off confirmed)")
    try:
        success = await asyncio.to_thread(_restart_pipewire)
    except Exception as e:
        log.exception("PipeWire restart failed")
        return JSONResponse(
            status_code=500,
            content={"error": "reload_failed", "detail": str(e)},
        )

    if success:
        log.info("PipeWire restarted via API; gate closed")
        return {"reloaded": True, "restarted": True, "gate": "closed"}
    return JSONResponse(
        status_code=503,
        content={
            "error": "reload_unavailable",
            "detail": "The audio engine could not be restarted from here. "
                      "Restart it manually (amps off).",
        },
    )


def _list_all_versions(coeffs_dir: str) -> dict:
    """Generations grouped by speaker: {speaker: [{file, timestamp,
    generation, active, loaded}, ...]}, newest first."""
    cs = _store()
    base = Path(coeffs_dir)
    cur, loaded = cs.current_generation(base), cs.loaded_generation()
    channels: dict = {}
    for gen in reversed(cs.generations(base)):
        m = cs.meta(gen, base)
        for spk, fname in sorted((m.get("speakers") or {}).items()):
            channels.setdefault(spk, []).append({
                "file": fname, "timestamp": m.get("timestamp"),
                "generation": gen, "path": str(base / gen),
                "active": gen == cur, "loaded": gen == loaded})
    return channels


def _get_active_map(coeffs_dir: str) -> dict:
    """{speaker: generated file name} of the current generation."""
    cs = _store()
    base = Path(coeffs_dir)
    cur = cs.current_generation(base)
    return dict((cs.meta(cur, base).get("speakers") or {})) if cur else {}


def _generation_state(coeffs_dir: str) -> dict:
    cs = _store()
    base = Path(coeffs_dir)
    need = cs.restart_needed(base)
    return {"generation": cs.current_generation(base),
            "loaded_generation": cs.loaded_generation(),
            "restart_needed": need,
            "message": RESTART_NEEDED_TEXT if need else ""}


@router.get("/versions")
async def list_versions():
    """List coefficient generations per speaker (newest first)."""
    coeffs_dir = str(_store().root())
    try:
        channels = await asyncio.to_thread(_list_all_versions, coeffs_dir)
        state = await asyncio.to_thread(_generation_state, coeffs_dir)
    except Exception as e:
        log.exception("Failed to list filter versions")
        return JSONResponse(
            status_code=500,
            content={"error": "list_failed", "detail": str(e)},
        )
    return {"channels": channels, "coeffs_dir": coeffs_dir, **state}


@router.get("/active")
async def get_active_filters():
    """The current generation's files, and whether PipeWire still runs an
    older one ("Filters changed, restart needed")."""
    coeffs_dir = str(_store().root())
    try:
        active = await asyncio.to_thread(_get_active_map, coeffs_dir)
        state = await asyncio.to_thread(_generation_state, coeffs_dir)
    except Exception as e:
        log.exception("Failed to get active filters")
        return JSONResponse(
            status_code=500,
            content={"error": "active_failed", "detail": str(e)},
        )
    return {"active": active, "coeffs_dir": coeffs_dir, **state}


def _run_rollback(req: RollbackRequest) -> dict:
    """Re-point ``current`` at the generation deployed from run
    ``version_timestamp`` (or named "g<N>"). Called in a thread."""
    cs = _store()
    base = cs.root()
    ts = req.version_timestamp
    match = [g for g in reversed(cs.generations(base))
             if g == ts or cs.meta(g, base).get("timestamp") == ts]
    if not match:
        return {
            "rolled_back": False,
            "reason": "version_not_found",
            "detail": f"No generation for {ts} in {base}",
        }
    gen = match[0]
    if not cs.check_generation(gen, base):
        return {"rolled_back": False, "reason": "generation_damaged",
                "detail": f"{gen} does not match its SHA256SUMS"}
    if not req.dry_run:
        cs.set_current(gen, base)
    return {
        "rolled_back": True,
        "dry_run": req.dry_run,
        "version_timestamp": ts,
        "generation": gen,
        "files": sorted((cs.meta(gen, base).get("speakers") or {}).values()),
        "reload_required": True,
        "reload_warning": AMPS_OFF_TEXT,
    }


@router.post("/rollback")
async def rollback_filters(req: RollbackRequest):
    """Revert to an earlier generation (applies at the next restart)."""
    try:
        result = await asyncio.to_thread(_run_rollback, req)
    except FileNotFoundError as e:
        return JSONResponse(
            status_code=404,
            content={"error": "not_found", "detail": str(e)},
        )
    except Exception as e:
        log.exception("Filter rollback failed")
        return JSONResponse(
            status_code=500,
            content={"error": "rollback_failed", "detail": str(e)},
        )

    if not result["rolled_back"]:
        return JSONResponse(status_code=422, content=result)

    return JSONResponse(content=result, status_code=200)


def _run_cleanup(req: CleanupRequest) -> dict:
    """Remove old generations (never current or loaded). In a thread."""
    cs = _store()
    base = cs.root()
    if req.dry_run:
        protect = {cs.current_generation(base), cs.loaded_generation()}
        gens = cs.generations(base)
        removed = [g for g in (gens[:-req.keep] if len(gens) > req.keep else [])
                   if g not in protect]
    else:
        removed = cs.prune(base, keep=req.keep)
    return {
        "cleaned": True,
        "dry_run": req.dry_run,
        "keep": req.keep,
        "removed": removed,
        "removed_count": len(removed),
    }


@router.post("/cleanup")
async def cleanup_old_filters(req: CleanupRequest):
    """Remove old generations, keeping the N most recent.

    Requires ``confirmed: true``. Never deletes the current generation or
    the one PipeWire runs.
    """
    if not req.confirmed:
        return JSONResponse(
            status_code=400,
            content={
                "error": "confirmation_required",
                "detail": "Cleanup permanently deletes old filter files. "
                          "Set 'confirmed: true' to proceed.",
            },
        )

    try:
        result = await asyncio.to_thread(_run_cleanup, req)
    except Exception as e:
        log.exception("Filter cleanup failed")
        return JSONResponse(
            status_code=500,
            content={"error": "cleanup_failed", "detail": str(e)},
        )

    return JSONResponse(content=result, status_code=200)
