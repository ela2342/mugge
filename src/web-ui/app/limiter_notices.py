"""D-123 (owner): warnings for speakers without power data, and user-set limiters.

Owner, verbatim: "For speakers without data, I want a fat warning and a way
to adjust the settings." and "The only safe value for an unknown speaker is
negative infinity."

A speaker slot whose identity has no usable power/impedance data is SILENT
(limiter_ceilings: limit "no-data", clamp 0) until the owner sets its limiter
(limit "user-set", capped at the amp-chain cap) or enters power data. This
module turns either into one notice per speaker, for the Speakers tab boxes,
the Activate result and the status-bar chip tooltips. Texts: UX r4 ad396409
with team-lead's two line changes, and the silent addendum ade8f7c7.

Inputs are per-slot facts in the shape of a limiter record's ``slots``:
``{slot file: {"speaker", "dbfs", "limit", "override_dbfs"?, "override_clamped"?,
"data_dbfs"?, "amp_clip_cap_dbfs"?}}``.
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
LIMIT_NODATA = "no-data"
LIMIT_USER_SET = "user-set"
KIND_NODATA = "no_power_data"
KIND_USER_SET = "user_set"

# UX addendum ade8f7c7 §1, verbatim (box, Activate result line).
NODATA_TEXT = ("No power data for {speaker}: this speaker stays silent until you "
               "set its limiter or enter its power data.")
# UX r4 §2 ("set by you" line); with power data, team-lead: the owner's
# value wins and the line shows both values.
USER_SET_TEXT = ("Limiter for {speaker} set by you: {value} dBFS. Your value, not "
                 "checked against this speaker.")
USER_SET_WITH_DATA_TEXT = ("Limiter for {speaker} set by you (you: {value} dBFS; from "
                           "data: {data} dBFS). Your value, not checked against this speaker.")
# UX r4 §2: never capped silently.
CAPPED_TEXT = " Set to the amp limit, {cap} dBFS."
# The field's note (owner via team-lead, verbatim; the only text under it).
FIELD_NOTE = ("No power data for this speaker, so this value is not checked against "
              "it \u2014 only capped at the amp limit ({cap} dBFS).")

def _fmt_db(x) -> str:
    return f"{float(x):.2f}"


def _speaker_label(speaker_key: str | None, profile: dict | None, identities: dict | None) -> str:
    spk = ((profile or {}).get("speakers") or {}).get(speaker_key or "") or {}
    ident = (identities or {}).get(spk.get("identity")) or {}
    return str(ident.get("name") or spk.get("identity") or speaker_key or "a speaker")


def notices(slots: dict, profile: dict | None = None, identities: dict | None = None) -> list[dict]:
    """One notice per (kind, speaker, level), the sides merged (Left, Right).

    Each notice: {"kind": "no_power_data"|"user_set", "speaker": label,
    "speaker_keys": [...], "identity", "chips", "slots", "dbfs",
    "override_dbfs", "data_dbfs", "cap_dbfs", "clamped", "text"}.
    """
    groups: dict[tuple, dict] = {}
    for slot, (chip, side) in SLOT_CHIPS.items():
        e = (slots or {}).get(slot) or {}
        limit = e.get("limit")
        if limit not in (LIMIT_NODATA, LIMIT_USER_SET) or not e.get("speaker"):
            continue
        kind = KIND_NODATA if limit == LIMIT_NODATA else KIND_USER_SET
        label = _speaker_label(e.get("speaker"), profile, identities)
        spk = ((profile or {}).get("speakers") or {}).get(e["speaker"]) or {}
        key = (kind, label, e.get("dbfs") if kind == KIND_USER_SET else None,
               e.get("override_dbfs"), e.get("data_dbfs"), bool(e.get("override_clamped")))
        g = groups.setdefault(key, {
            "kind": kind, "speaker": label, "identity": spk.get("identity"),
            "speaker_keys": [], "chips": [], "sides": [], "slots": [],
            "dbfs": e.get("dbfs") if kind == KIND_USER_SET else None,
            "override_dbfs": e.get("override_dbfs"), "data_dbfs": e.get("data_dbfs"),
            "cap_dbfs": None, "clamped": bool(e.get("override_clamped"))})
        g["speaker_keys"].append(e["speaker"])
        g["chips"].append(chip)
        g["sides"].append(side)
        g["slots"].append(slot)
        cap = e.get("amp_clip_cap_dbfs")
        if cap is not None:
            g["cap_dbfs"] = cap if g["cap_dbfs"] is None else min(g["cap_dbfs"], cap)
    out = []
    for g in groups.values():
        who = f"{g['speaker']} ({', '.join(g['sides'])})"
        if g["kind"] == KIND_NODATA:
            text = NODATA_TEXT.format(speaker=who)
        else:
            value = "?" if g["dbfs"] is None else _fmt_db(g["dbfs"])
            if g["data_dbfs"] is not None:
                text = USER_SET_WITH_DATA_TEXT.format(speaker=who, value=value,
                                                      data=_fmt_db(g["data_dbfs"]))
            else:
                text = USER_SET_TEXT.format(speaker=who, value=value)
            if g["clamped"]:
                text += CAPPED_TEXT.format(cap=value)
        g["text"] = text
        # The field note is true only without power data (owner: "IF I DON'T
        # HAVE DATA, HOW WOULD THE SYSTEM KNOW ...").
        no_data = g["kind"] == KIND_NODATA or g["data_dbfs"] is None
        g["field_note"] = (FIELD_NOTE.format(cap=_fmt_db(g["cap_dbfs"]))
                           if no_data and g["cap_dbfs"] is not None else None)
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
        if e.get("limit") == LIMIT_USER_SET and "override_dbfs" not in e:
            ov = sp.get("limiter_ceiling_override_dbfs")
            if ov is not None:
                out[slot]["override_dbfs"] = ov
    return out


# -- Status bar (/ws/system) ---------------------------------------------------

_RECORD_CACHE: dict[str, dict] = {}


def loaded_data_dbfs(store=None) -> dict:
    """chip -> data_dbfs of each USER-SET slot in the loaded generation's
    limiter.json (None = no power data), the record GM applies. A generation
    never changes, so it is cached by name. {} if it can't be read."""
    import json
    try:
        if store is None:
            from room_correction import coeffs_store as store
        gen = store.loaded_generation()
        if not gen:
            return {}
        if gen not in _RECORD_CACHE:
            rec = json.loads((store.root() / gen / "limiter.json").read_text())
            _RECORD_CACHE[gen] = rec.get("slots") or {}
        slots = _RECORD_CACHE[gen]
    except Exception:
        return {}
    out = {}
    for slot, (chip, _) in SLOT_CHIPS.items():
        e = slots.get(slot) or {}
        if e.get("limit") == LIMIT_USER_SET and "data_dbfs" in e:
            out[chip] = e["data_dbfs"]
    return out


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
    if not any(e.get("limit") in (LIMIT_NODATA, LIMIT_USER_SET) for e in slots.values()):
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
