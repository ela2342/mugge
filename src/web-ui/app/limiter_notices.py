"""D-123 (owner): warnings for speakers without power data, and user overrides.

Owner, verbatim: "For speakers without data, I want a fat warning and a way
to adjust the settings."

A speaker slot whose identity has no usable power/impedance data runs its
limiter at the fail-safe floor (limiter_ceilings: limit "fail-safe"); a slot
with a user ceiling override runs at it, clamped to the amp-chain cap (limit
"user-override"). This module turns either into one notice per speaker, for
the Speakers tab (limiter preview), the Activate result and the status bar.

Inputs are per-slot facts in the shape of a limiter record's ``slots``:
``{slot file: {"speaker", "dbfs", "limit", "override_dbfs"?, "override_clamped"?}}``.
"""

from __future__ import annotations

# Slot file -> (status-bar chip, side name), the order notices are listed in.
SLOT_CHIPS = {
    "combined_left_hp.wav": ("L", "Left"),
    "combined_right_hp.wav": ("R", "Right"),
    "combined_sub1_lp.wav": ("S1", "Sub 1"),
    "combined_sub2_lp.wav": ("S2", "Sub 2"),
}
NODE_TO_SLOT = {"left_hp": "combined_left_hp.wav", "right_hp": "combined_right_hp.wav",
                "sub1_lp": "combined_sub1_lp.wav", "sub2_lp": "combined_sub2_lp.wav"}
LIMIT_FAILSAFE = "fail-safe"
LIMIT_OVERRIDE = "user-override"

# team-lead's D-123 default text, verbatim (UX may refine).
NODATA_TEXT = ("No power data for {speaker}: limiter held at the safe floor "
               "({dbfs} dBFS), PA will be quieter than it can be.")
OVERRIDE_TEXT = "User override: the {speaker} limiter is set by hand to {dbfs} dBFS."
OVERRIDE_CLAMPED_TEXT = (" You asked for {asked} dBFS; it is clamped to the "
                         "amp-chain cap.")


def _fmt_db(x) -> str:
    return f"{float(x):.2f}"


def _speaker_label(speaker_key: str | None, profile: dict | None, identities: dict | None) -> str:
    spk = ((profile or {}).get("speakers") or {}).get(speaker_key or "") or {}
    ident = (identities or {}).get(spk.get("identity")) or {}
    return str(ident.get("name") or spk.get("identity") or speaker_key or "a speaker")


def notices(slots: dict, profile: dict | None = None, identities: dict | None = None) -> list[dict]:
    """One notice per (kind, speaker, level), the sides merged (Left, Right).

    Each notice: {"kind": "no_power_data"|"user_override", "speaker": label,
    "identity", "chips": [...], "slots": [...], "dbfs", "text", "clamped"}.
    """
    groups: dict[tuple, dict] = {}
    for slot, (chip, side) in SLOT_CHIPS.items():
        e = (slots or {}).get(slot) or {}
        limit = e.get("limit")
        if limit not in (LIMIT_FAILSAFE, LIMIT_OVERRIDE) or not e.get("speaker"):
            continue
        kind = "no_power_data" if limit == LIMIT_FAILSAFE else "user_override"
        label = _speaker_label(e.get("speaker"), profile, identities)
        spk = ((profile or {}).get("speakers") or {}).get(e["speaker"]) or {}
        key = (kind, label, e.get("dbfs"), e.get("override_dbfs"), bool(e.get("override_clamped")))
        g = groups.setdefault(key, {
            "kind": kind, "speaker": label, "identity": spk.get("identity"),
            "chips": [], "sides": [], "slots": [], "dbfs": e.get("dbfs"),
            "override_dbfs": e.get("override_dbfs"),
            "clamped": bool(e.get("override_clamped"))})
        g["chips"].append(chip)
        g["sides"].append(side)
        g["slots"].append(slot)
    out = []
    for g in groups.values():
        who = f"{g['speaker']} ({', '.join(g['sides'])})"
        dbfs = "?" if g["dbfs"] is None else _fmt_db(g["dbfs"])
        if g["kind"] == "no_power_data":
            text = NODATA_TEXT.format(speaker=who, dbfs=dbfs)
        else:
            text = OVERRIDE_TEXT.format(speaker=who, dbfs=dbfs)
            if g["clamped"] and g["override_dbfs"] is not None:
                text += OVERRIDE_CLAMPED_TEXT.format(asked=_fmt_db(g["override_dbfs"]))
        g["text"] = text
        del g["sides"]
        out.append(g)
    return out


def slots_from_gm_channels(channels: dict | None) -> dict:
    """GM get_state.limiter.channels (by node) -> slots by file, for notices().

    GM reports node, dbfs and limit per channel; the speaker key is not in
    GM's status, so notices() needs the profile to name the speaker (the
    caller maps channels to the profile's speakers)."""
    out = {}
    for node, ch in (channels or {}).items():
        slot = NODE_TO_SLOT.get(node)
        if slot:
            out[slot] = {"dbfs": ch.get("dbfs"), "limit": ch.get("limit")}
    return out


def attach_speakers(slots: dict, profile: dict | None) -> dict:
    """Fill each slot's speaker key from the profile's channel numbers."""
    by_ch = {s.get("channel"): k for k, s in ((profile or {}).get("speakers") or {}).items()}
    chan = {"combined_left_hp.wav": 0, "combined_right_hp.wav": 1,
            "combined_sub1_lp.wav": 2, "combined_sub2_lp.wav": 3}
    out = {}
    for slot, e in slots.items():
        k = by_ch.get(chan.get(slot))
        sp = (profile or {}).get("speakers", {}).get(k) or {}
        out[slot] = {**e, "speaker": k}
        if e.get("limit") == LIMIT_OVERRIDE and "override_dbfs" not in e:
            ov = sp.get("limiter_ceiling_override_dbfs")
            if ov is not None:
                out[slot]["override_dbfs"] = ov
    return out


# -- Status bar (/ws/system) ---------------------------------------------------

_PROFILE_CACHE: dict[str, tuple[float, dict, dict]] = {}
_CACHE_S = 10.0


def status_notices(gm_limiter: dict | None, read_yaml, now: float | None = None) -> list[dict]:
    """Notices for the loaded generation, from GM's limiter status.

    ``read_yaml(subdir, name)`` reads a speakers YAML (speaker_routes). The
    profile and its identities are cached for a few seconds, since /ws/system
    pushes often."""
    import time
    lim = gm_limiter or {}
    if lim.get("record") != "ok" or not lim.get("profile"):
        return []
    slots = slots_from_gm_channels(lim.get("channels"))
    if not any(e.get("limit") in (LIMIT_FAILSAFE, LIMIT_OVERRIDE) for e in slots.values()):
        return []
    now = time.monotonic() if now is None else now
    name = str(lim["profile"])
    hit = _PROFILE_CACHE.get(name)
    if hit and now - hit[0] < _CACHE_S:
        profile, identities = hit[1], hit[2]
    else:
        profile = read_yaml("profiles", name) or {}
        identities = {}
        for spk in (profile.get("speakers") or {}).values():
            i = spk.get("identity")
            if i and i not in identities:
                identities[i] = read_yaml("identities", i) or {}
        _PROFILE_CACHE[name] = (now, profile, identities)
    return notices(attach_speakers(slots, profile), profile, identities)
