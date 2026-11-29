"""Versioned FIR coefficient store + deploy validator (F-581).

Architect 7c602b64 as simplified by 627ba451 (no root service; owner
"yes to all questions"), AE thresholds fbbbd4ba; M3/S4 per the AE ruling (b): f_hpf = the protection
HPF corner (-0.5 dB at f_hpf, -12 dB below f_hpf/2, -24 dB below f_hpf/4).

Layout (``$MUGGE_COEFFS_DIR``, default /var/lib/mugge/coeffs, ela-owned)::

    g1/ g2/ ...   one generation each: the 5 WAVs the single filter-chain
                  conf names, plus SHA256SUMS and meta.json (all read-only)
    current       symlink -> g<N>; the conf's 8 filenames point through it

The web UI generates, runs :func:`validate_set` in-process, then
:func:`publish` writes g<N+1> and re-points ``current`` with one rename(2).
New filters take effect only at the next PipeWire start; the unit's
ExecStartPre records the generation PipeWire loads (``$MUGGE_COEFFS_LOADED``).
``current != loaded`` = "filters changed, restart needed".
The last :data:`KEEP` generations are kept (never ``current`` or the loaded
one), so a rollback = re-point ``current`` + restart.
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import shutil
import stat
import time

import numpy as np
import soundfile as sf

# The conf's speaker slots (USBStreamer AUX0-3) and the shared identity file
# of the HP/IEM channels (AUX4-7). Names = the conf's filenames.
SLOTS = (
    ("combined_left_hp.wav", 0, "highpass"),
    ("combined_right_hp.wav", 1, "highpass"),
    ("combined_sub1_lp.wav", 2, "lowpass"),
    ("combined_sub2_lp.wav", 3, "lowpass"),
)
DIRAC = "dirac.wav"
NAMES = tuple(s[0] for s in SLOTS) + (DIRAC,)
# F-348 r2 §3: a generation's own records, listed in its SHA256SUMS (GM's G1
# checks them like the WAVs). Older generations (the seed) have none.
LIMITER_JSON = "limiter.json"
DELAYS_JSON = "delays.json"
RECORD_NAMES = (LIMITER_JSON, DELAYS_JSON)
# The conf's builtin delays: "max-delay" (s), r2 §4 C5.
MAX_DELAY_S = 0.05
# Speaker slot -> the node name GM writes (delay_<node>, clamp_<node>).
SLOT_NODE = {"combined_left_hp.wav": "left_hp", "combined_right_hp.wav": "right_hp",
             "combined_sub1_lp.wav": "sub1_lp", "combined_sub2_lp.wav": "sub2_lp"}

TAPS = 16384          # fixed (owner: never shorten speaker FIRs)
RATE = 48000
NFFT = 65536          # AE: |H(f)| from a 65,536-point FFT
KEEP = 3

_GEN_RE = re.compile(r"^g([1-9][0-9]*)$")


class StoreError(RuntimeError):
    """The store could not be changed; the previous state stays."""


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

def root() -> pathlib.Path:
    return pathlib.Path(os.environ.get("MUGGE_COEFFS_DIR", "/var/lib/mugge/coeffs"))


def loaded_marker() -> pathlib.Path:
    v = os.environ.get("MUGGE_COEFFS_LOADED")
    if v:
        return pathlib.Path(v)
    return pathlib.Path(f"/run/user/{os.getuid()}/mugge-coeffs-loaded")


def _gen_n(name: str) -> int | None:
    m = _GEN_RE.match(name)
    return int(m.group(1)) if m else None


def generations(base: pathlib.Path | None = None) -> list[str]:
    """Generation dir names, oldest first."""
    base = base or root()
    if not base.is_dir():
        return []
    gens = [p.name for p in base.iterdir()
            if _gen_n(p.name) is not None and p.is_dir() and not p.is_symlink()]
    return sorted(gens, key=_gen_n)


def current_generation(base: pathlib.Path | None = None) -> str | None:
    link = (base or root()) / "current"
    if not link.is_symlink():
        return None
    name = os.path.basename(os.readlink(link).rstrip("/"))
    return name if _gen_n(name) is not None else None


def loaded_generation() -> str | None:
    """The generation PipeWire loaded at its last start (None = unknown)."""
    try:
        name = os.path.basename(loaded_marker().read_text().strip().rstrip("/"))
    except OSError:
        return None
    return name if _gen_n(name) is not None else None


def restart_needed(base: pathlib.Path | None = None) -> bool:
    cur, loaded = current_generation(base), loaded_generation()
    return cur is not None and loaded is not None and cur != loaded


def same_filters(gen_a: str, gen_b: str, base: pathlib.Path | None = None) -> bool:
    """True if both generations pass their SHA256SUMS and every filter file
    (all NAMES) holds the same audio: equal samples, rate, channel count and
    subtype. Not a byte compare: libsndfile writes a PEAK chunk with a
    timestamp, so two runs of the same FIRs never match byte for byte."""
    base = base or root()
    if not (check_generation(gen_a, base) and check_generation(gen_b, base)):
        return False
    for n in NAMES:
        ia, ib = sf.info(str(base / gen_a / n)), sf.info(str(base / gen_b / n))
        if (ia.samplerate, ia.channels, ia.subtype) != (ib.samplerate, ib.channels, ib.subtype):
            return False
        da, _ = sf.read(str(base / gen_a / n), dtype="float64", always_2d=True)
        db, _ = sf.read(str(base / gen_b / n), dtype="float64", always_2d=True)
        if da.shape != db.shape or not np.array_equal(da, db):
            return False
    return True


def adopt_if_same_filters(gen: str, base: pathlib.Path | None = None) -> bool:
    """D-123 (Architect): if g<N> carries the same filters PipeWire already
    runs (the loaded generation's, :func:`same_filters`), record g<N> as
    loaded, so no audio-engine restart is needed: GM's G1 (loaded ==
    current) then accepts it and the next Open Gate applies g<N>'s
    limiter.json. Any filter change keeps the restart mandatory. Returns
    True if adopted."""
    base = base or root()
    loaded = loaded_generation()
    if loaded is None or gen == loaded or current_generation(base) != gen:
        return False
    if not same_filters(loaded, gen, base):
        return False
    marker = loaded_marker()
    tmp = marker.with_name(f".{marker.name}.{os.getpid()}")
    tmp.write_text(gen + "\n")
    os.replace(tmp, marker)
    return True


def meta(gen: str, base: pathlib.Path | None = None) -> dict:
    try:
        return json.loads(((base or root()) / gen / "meta.json").read_text())
    except (OSError, ValueError):
        return {}


# ---------------------------------------------------------------------------
# Validator (AE fbbbd4ba)
# ---------------------------------------------------------------------------

def _finding(file, check, ok, value_db=None, limit_db=None, freq_hz=None, detail=""):
    return {"file": file, "check": check, "pass": bool(ok),
            "value_db": None if value_db is None else round(float(value_db), 2),
            "limit_db": limit_db,
            "freq_hz": None if freq_hz is None else round(float(freq_hz), 1),
            "detail": detail}


def _read_format(path: str, name: str) -> tuple[np.ndarray | None, list[dict]]:
    try:
        info = sf.info(path)
    except Exception as exc:  # noqa: BLE001 - any unreadable file is a refusal
        return None, [_finding(name, "format", False, detail=f"unreadable: {exc}")]
    problems = []
    if info.channels != 1:
        problems.append(f"{info.channels} channels (need mono)")
    if info.samplerate != RATE:
        problems.append(f"{info.samplerate} Hz (need {RATE})")
    if info.frames != TAPS:
        problems.append(f"{info.frames} taps (need {TAPS})")
    if info.subtype != "FLOAT":
        problems.append(f"subtype {info.subtype} (need FLOAT)")
    if problems:
        return None, [_finding(name, "format", False, detail="; ".join(problems))]
    data, _ = sf.read(path, dtype="float64")
    if not np.all(np.isfinite(data)):
        return None, [_finding(name, "format", False, detail="non-finite samples (NaN/Inf)")]
    return data, [_finding(name, "format", True)]


def _mag_db(x: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    h = np.abs(np.fft.rfft(x, NFFT))
    f = np.fft.rfftfreq(NFFT, 1.0 / RATE)
    return f, 20.0 * np.log10(np.maximum(h, 1e-20))


def _bound(name, check, f, db, mask, limit):
    if not np.any(mask):
        return _finding(name, check, True, limit_db=limit, detail="no bins in range")
    i = np.flatnonzero(mask)[np.argmax(db[mask])]
    return _finding(name, check, db[i] <= limit, db[i], limit, f[i])


def _protection_hpf(name, check, f, db, f_hpf):
    """AE ruling (b): f_hpf is the protection highpass CORNER (D-031)."""
    at = np.zeros_like(f, dtype=bool)
    at[int(np.argmin(np.abs(f - f_hpf)))] = True
    return [_bound(name, f"{check}a", f, db, at, -0.5),
            _bound(name, f"{check}b", f, db, f <= f_hpf / 2, -12.0),
            _bound(name, f"{check}c", f, db, f <= f_hpf / 4, -24.0)]


def validate_file(path: str, name: str, slot: dict) -> list[dict]:
    """All checks for one speaker slot file. ``slot`` from :func:`plan`."""
    data, out = _read_format(path, name)
    if data is None:
        return out
    if slot["kind"] == "muted":
        out.append(_finding(name, "muted", not np.any(data),
                            detail="a channel without a speaker must be all-zero"))
        return out
    if not np.any(data):
        out.append(_finding(name, "zero", False,
                            detail="all-zero file on a channel with a speaker"))
        return out
    f, db = _mag_db(data)
    out.append(_bound(name, "D-009", f, db, np.ones_like(f, dtype=bool), -0.5))
    fx = float(slot["f_xo"])
    if slot["kind"] == "highpass":
        fh = slot.get("f_hpf") or fx / 2.5
        out += [_bound(name, "M1", f, db, f <= fx, -3.0),
                _bound(name, "M2", f, db, f <= fx / 2, -18.0),
                *_protection_hpf(name, "M3", f, db, fh),
                _bound(name, "M4", f, db, f <= 10.0, -60.0)]
    else:
        out += [_bound(name, "S1", f, db, f >= fx, -3.0),
                _bound(name, "S2", f, db, f >= 2 * fx, -18.0),
                _bound(name, "S3", f, db, f >= 8 * fx, -40.0)]
        # F-348 (AE 2e316366): the sub role's maximum f_max is a real limit,
        # since the amp cap's K_isp is computed at it (all-zero passes above).
        from limiter_ceilings import SUB_ROLE_F_MAX_HZ, fir_f_max
        fm = fir_f_max(path)
        out.append(_finding(name, "S5", fm is None or fm <= SUB_ROLE_F_MAX_HZ,
                            freq_hz=fm, detail=f"a sub filter must pass nothing above "
                            f"{SUB_ROLE_F_MAX_HZ:g} Hz (-60 dB); f_max {fm and round(fm, 1)} Hz"))
        if slot.get("f_hpf"):
            out += _protection_hpf(name, "S4", f, db, slot["f_hpf"])
    return out


def plan(profile: dict, identities: dict) -> dict:
    """Map the profile onto the conf's 4 speaker slots.

    Raises StoreError when the profile does not fit the deployed convolver
    (a speaker beyond AUX3, a band-pass, a list crossover, or a highpass on
    a sub slot / lowpass on a main slot: AE "an HP file never on a sub").
    """
    xo = profile.get("crossover", {}).get("frequency_hz")
    if not isinstance(xo, (int, float)):
        raise StoreError(f"crossover {xo!r}: only a single crossover fits the deployed 2-way convolver")
    by_ch = {}
    for key, spk in profile.get("speakers", {}).items():
        by_ch[spk.get("channel")] = (key, spk)
    slots = {}
    for name, ch, kind in SLOTS:
        if ch not in by_ch:
            slots[name] = {"kind": "muted", "speaker": None}
            continue
        key, spk = by_ch.pop(ch)
        if spk.get("filter_type") != kind:
            raise StoreError(f"speaker {key} on channel {ch} is {spk.get('filter_type')}, "
                             f"the deployed convolver expects {kind} there")
        ident = identities.get(spk.get("identity"), {}) or {}
        slots[name] = {"kind": kind, "speaker": key, "f_xo": float(xo),
                       "f_hpf": ident.get("mandatory_hpf_hz")}
    if by_ch:
        raise StoreError(f"speakers on channels {sorted(by_ch)} do not fit the deployed convolver (AUX0-3)")
    return slots


def validate_set(files: dict[str, str], slots: dict) -> tuple[bool, list[dict]]:
    """Validate the 4 speaker slot files. ``files`` maps slot name -> path."""
    findings = []
    for name, _, _ in SLOTS:
        if name not in files:
            findings.append(_finding(name, "present", False, detail="file missing"))
            continue
        findings += validate_file(files[name], name, slots[name])
    return all(x["pass"] for x in findings), findings


def refusal_text(findings: list[dict]) -> str:
    bad = [x for x in findings if not x["pass"]]
    parts = []
    for x in bad:
        s = f"{x['file']} {x['check']}"
        if x["freq_hz"] is not None:
            s += f" at {x['freq_hz']} Hz: {x['value_db']} dB (limit {x['limit_db']} dB)"
        elif x["detail"]:
            s += f": {x['detail']}"
        parts.append(s)
    return "; ".join(parts)


# ---------------------------------------------------------------------------
# Store changes
# ---------------------------------------------------------------------------

def _sha256(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _fsync_dir(path: pathlib.Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _copy_regular(src: str, dst: pathlib.Path) -> None:
    """Copy one regular file without following a symlink at ``src``."""
    fd = os.open(src, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise StoreError(f"{src} is not a regular file")
        with os.fdopen(os.dup(fd), "rb") as fin, open(dst, "wb") as fout:
            shutil.copyfileobj(fin, fout)
            fout.flush()
            os.fsync(fout.fileno())
    finally:
        os.close(fd)


def check_generation(gen: str, base: pathlib.Path | None = None) -> bool:
    """True if g<N> has all 5 files (and, F-348, either both record files or
    neither) and they match its SHA256SUMS."""
    d = (base or root()) / gen
    try:
        sums = dict(line.split("  ", 1)[::-1] for line in
                    (d / "SHA256SUMS").read_text().splitlines() if line)
    except (OSError, ValueError):
        return False
    if set(sums) not in (set(NAMES), set(NAMES) | set(RECORD_NAMES)):
        return False
    return all(
        (d / n).is_file() and not (d / n).is_symlink() and _sha256(d / n) == sums[n]
        for n in sums)


def delays_from_profile(profile: dict) -> dict[str, float]:
    """F-348: each speaker slot's delay in SECONDS from the profile's
    ``delay_ms`` (0 for a slot without a speaker). C5: refused if < 0,
    above max-delay or not finite."""
    import math
    by_ch = {spk.get("channel"): (key, spk) for key, spk in (profile.get("speakers") or {}).items()}
    out = {}
    for name, ch, _ in SLOTS:
        key, spk = by_ch.get(ch, (None, {}))
        raw = spk.get("delay_ms", 0.0) if spk else 0.0
        try:
            d = float(raw or 0.0) / 1000.0
        except (TypeError, ValueError):
            raise StoreError(f"{key}: delay_ms {raw!r} is not a number")
        if not math.isfinite(d) or d < 0 or d > MAX_DELAY_S:
            raise StoreError(f"{key}: delay {raw} ms outside 0..{MAX_DELAY_S * 1000:g} ms")
        out[SLOT_NODE[name]] = d
    return out


def identity_review_hook(profile: dict, identities: dict) -> None:
    """F-348 r2 §3 C1: the identity-review refusal (only shipped / AE-reviewed
    speaker identities) is OUT until the owner decides (D-100). A no-op that
    accepts every identity.

    TODO(D-100): if the owner decides for it, raise StoreError here for an
    identity that is not shipped or AE-reviewed.
    """
    return None


def records_for(files: dict[str, str], profile_name: str, profile: dict, identities: dict,
                hw_dir: pathlib.Path, handed_limiter: dict | None = None) -> dict[str, bytes]:
    """F-348 C1: the generation's limiter.json RECOMPUTED by limiter_ceilings
    from the profile, the hardware and these speaker FIRs, and its
    delays.json (C5). A handed-in record that differs is refused: the store
    never trusts it."""
    from limiter_ceilings import profile_record
    identity_review_hook(profile, identities)
    try:
        rec = profile_record(profile_name, profile, identities, pathlib.Path(hw_dir),
                             {n: files[n] for n, *_ in SLOTS})
    except ValueError as exc:   # incl. CeilingError, a bad D-123 override
        raise StoreError(f"the limiter ceilings can't be computed: {exc}") from exc
    if handed_limiter is not None and handed_limiter != rec:
        raise StoreError("the limiter record does not match its recomputation for "
                         "these filters and this profile; not published")
    return {
        LIMITER_JSON: (json.dumps(rec, indent=1, sort_keys=True) + "\n").encode(),
        DELAYS_JSON: (json.dumps(delays_from_profile(profile), indent=1, sort_keys=True) + "\n").encode(),
    }


def set_current(gen: str, base: pathlib.Path | None = None) -> None:
    """Re-point ``current`` at an existing, intact generation (one rename)."""
    base = base or root()
    if _gen_n(gen) is None or not check_generation(gen, base):
        raise StoreError(f"generation {gen!r} missing or damaged")
    tmp = base / f".current.{os.getpid()}.{time.time_ns()}"
    os.symlink(gen, tmp)
    try:
        os.replace(tmp, base / "current")
    except OSError:
        tmp.unlink(missing_ok=True)
        raise
    _fsync_dir(base)


def publish(files: dict[str, str], info: dict, base: pathlib.Path | None = None,
            records: dict[str, bytes] | None = None) -> str:
    """Write a new generation from ``files`` (all 5 NAMES) and make it current.

    The caller has validated the speaker files. ``records`` (F-348: from
    :func:`records_for`) are written as limiter.json + delays.json and listed
    in SHA256SUMS. Returns "g<N>". On any error the half-written dir is
    removed and ``current`` is unchanged.
    """
    base = base or root()
    if set(files) != set(NAMES):
        raise StoreError(f"need exactly {NAMES}, got {sorted(files)}")
    base.mkdir(parents=True, exist_ok=True)
    tmp = base / f".new.{os.getpid()}.{time.time_ns()}"
    tmp.mkdir()
    try:
        shas = {}
        for name in NAMES:
            _copy_regular(files[name], tmp / name)
            shas[name] = _sha256(tmp / name)
        if records is not None:
            if set(records) != set(RECORD_NAMES):
                raise StoreError(f"need exactly {RECORD_NAMES}, got {sorted(records)}")
            for name in RECORD_NAMES:
                (tmp / name).write_bytes(records[name])
                shas[name] = _sha256(tmp / name)
        listed = NAMES + (RECORD_NAMES if records is not None else ())
        (tmp / "SHA256SUMS").write_text(
            "".join(f"{shas[n]}  {n}\n" for n in listed))
        n = max((_gen_n(g) for g in generations(base)), default=0) + 1
        gen = f"g{n}"
        (tmp / "meta.json").write_text(json.dumps(
            {**info, "generation": gen, "created": time.time(), "sha256": shas},
            indent=1, sort_keys=True))
        for p in tmp.iterdir():
            os.chmod(p, 0o444)
        _fsync_dir(tmp)
        os.rename(tmp, base / gen)
        _fsync_dir(base)
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    set_current(gen, base)
    prune(base)
    return gen


def prune(base: pathlib.Path | None = None, keep: int = KEEP) -> list[str]:
    """Remove the oldest generations beyond ``keep``; never current/loaded."""
    base = base or root()
    protect = {current_generation(base), loaded_generation()}
    gens = generations(base)
    removed = []
    for g in gens[:-keep] if len(gens) > keep else []:
        if g in protect:
            continue
        shutil.rmtree(base / g)
        removed.append(g)
    return removed
