"""Per-speaker limiter indicators (UX r2 b8717e63; AE facts c4c585e4).

Four chips, L R S1 S2, one per speaker channel, each showing its channel's
worst current state (most serious first):

    peak      1  the backstop caught a peak (red "L PEAK 2"), until cleared
    missing   2  the limiter is missing (red "L ✕"); GM keeps the gate closed
    mismatch  3  the limiter does not match the profile or filters (red "L ≠")
    unknown   7  grey "L ?": the limiter state can't be read
    off       D-123/D-124: the channel is silent (amber "L off"): no power
              data for its speaker, or no speaker on it (team-lead: the
              shipped sub 2 shows "S2 off")
    user_set  D-123: the owner set this channel's limiter (amber "L ✎")
    normal    6  grey "L"

The old 5b fail-safe state ("Safe but quieter") is gone: since the owner's
rule in #99 there is no fail-safe ceiling (GM always sends failsafe false).

State 4 (gate refused for another reason) leaves the chips as they are; the
Config refusal line shows GM's reason. State 5 (limiter acting) and the
Dashboard gain-reduction bars are not built (owner: "Hide until PW
upgrade"): PipeWire 1.6.2 does not list the LSP gain-reduction output
controls in the convolver's Props (#93 Pi check).

Sources:
    - GM ``get_state.limiter`` (limiter_guard::status_json): the record's
      per-channel ceilings and backstop levels, the fail-safe flag, and the
      last guard result (GM's 30-s check and every open_gate);
    - the hw-out level meter (level-bridge, after the backstop clamp): a peak
      above the channel's limiter threshold + 0.1 dB is a backstop hit
      (AE S5). Counted here, in the server, whether or not a browser is
      open, and logged with the channel, time and peak.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time

log = logging.getLogger(__name__)

# Chip -> (record node, USBStreamer channel index, limiter instance, name).
CHIPS = {
    "L": ("left_hp", 0, "limiter_mains", "Left"),
    "R": ("right_hp", 1, "limiter_mains", "Right"),
    "S1": ("sub1_lp", 2, "limiter_sub1", "Sub 1"),
    "S2": ("sub2_lp", 3, "limiter_sub2", "Sub 2"),
}
SLOT_FILES = {"combined_left_hp.wav": "L", "combined_right_hp.wav": "R",
              "combined_sub1_lp.wav": "S1", "combined_sub2_lp.wav": "S2"}

BACKSTOP_DB = 0.5        # limiter_ceilings.py BACKSTOP_DB (clamp = th + 0.5 dB)
HIT_MARGIN_DB = 0.1      # AE S5: a peak above th + 0.1 dB
POLL_S = 0.05            # level-bridge pushes at 10 Hz

# UX r2 wording.
WORDS = {
    "peak": "A peak got past the {name} limiter. The backstop caught it "
            "({count} {times}). Click to clear.",
    "missing": "Not applied: the {name} limiter is missing, so {name} is "
               "not protected.",
    "mismatch": "Not applied: the {name} limiter setting doesn't match "
                "{what}.",
    # D-123, UX addendum ade8f7c7 §2 and r4 ad396409 §1, verbatim.
    "off": "No power data for {speaker}: silent until you set its limiter or "
           "enter its power data.",
    # team-lead (facts only): with / without the speaker's power data; the
    # plain line when the loaded record can't be read.
    "user_set": "Limiter set by you: {value} dBFS.",
    "normal": "Limiter ready.",  # UX 9d38c226 (a)
    "unknown": "Limiter state can't be read.",
}
# UX 9d38c226 (c), verbatim: the stereo mains instance limits both.
MAINS_MISSING = ("Not applied: the mains limiter (Left and Right) is missing, "
                 "so Left and Right are not protected.")
USER_SET_NO_DATA = ("Limiter set by you: {value} dBFS. Not checked against "
                    "this speaker (no power data).")
USER_SET_WITH_DATA = "Limiter set by you: {value} dBFS (from speaker data: {data} dBFS)."
# GM's finding for a slot without a speaker (limiter_ceilings, #99).
NO_SPEAKER = "No speaker on {name}: this output stays silent."
WHAT_PROFILE = "the speaker profile"
WHAT_FILTERS = "the loaded filters"


def threshold_dbfs(backstop: float | None) -> float | None:
    """The backstop-hit threshold (dBFS) from a channel's clamp level."""
    if not backstop or backstop <= 0:
        return None
    return 20 * math.log10(backstop) - BACKSTOP_DB + HIT_MARGIN_DB


class BackstopDetector:
    """Counts backstop hits per chip from hw-out peak snapshots.

    A hit is a snapshot whose peak is above the threshold after one that
    was not (one event per excursion). Counts stay until cleared.
    """

    def __init__(self) -> None:
        self.counts = {c: 0 for c in CHIPS}
        self.last = {c: None for c in CHIPS}   # (wall time, peak dBFS)
        self._over = {c: False for c in CHIPS}

    def feed(self, peaks: list[float], thresholds: dict[str, float | None]) -> list[str]:
        hits = []
        for chip, (_, ch, _, name) in CHIPS.items():
            thr = thresholds.get(chip)
            peak = peaks[ch] if ch < len(peaks) else -120.0
            over = thr is not None and peak > thr
            if over and not self._over[chip]:
                self.counts[chip] += 1
                self.last[chip] = (time.time(), peak)
                hits.append(chip)
                log.error("BACKSTOP HIT: %s peak %.2f dBFS above the limiter "
                          "threshold + %.1f dB (%.2f dBFS); count %d",
                          name, peak, HIT_MARGIN_DB, thr, self.counts[chip])
            self._over[chip] = over
        return hits

    def clear(self, chip: str | None = None) -> None:
        for c in ([chip] if chip else list(CHIPS)):
            if c in self.counts:
                self.counts[c] = 0
                self.last[c] = None


def thresholds_from(gm_limiter: dict | None) -> dict[str, float | None]:
    channels = (gm_limiter or {}).get("channels") or {}
    return {chip: threshold_dbfs((channels.get(node) or {}).get("backstop"))
            for chip, (node, _, _, _) in CHIPS.items()}


def _classify(reason: str) -> tuple[str, set[str], str] | None:
    """(state, chips, what) for a guard refusal, or None if not a limiter fault."""
    m = re.match(r"limiter (missing|mismatch): (limiter_\w+)", reason)
    if m:
        chips = {c for c, v in CHIPS.items() if v[2] == m.group(2)}
        return m.group(1), chips or set(CHIPS), WHAT_PROFILE
    if (reason.startswith("filters") or reason.startswith("loaded filters")
            or reason.startswith("these filters")):
        named = {chip for f, chip in SLOT_FILES.items() if f in reason}
        return "mismatch", named or set(CHIPS), WHAT_FILTERS
    return None


def _fmt_dbfs(x) -> str:
    try:
        return f"{float(x):.2f}"
    except (TypeError, ValueError):
        return "?"


def chips(gm_limiter: dict | None, detector: BackstopDetector | None,
          speakers: dict[str, str] | None = None,
          data_dbfs: dict[str, float | None] | None = None) -> dict:
    """The /ws/system ``limiter`` section: one entry per chip.

    ``speakers``: chip -> the speaker's name (D-123 tooltips), from the
    loaded profile; the side name is used without it. ``data_dbfs``: chip
    -> the value computed from the speaker's power data (None: no data),
    from the loaded generation's record; a chip missing from it is unknown."""
    lim = gm_limiter or {}
    known = lim.get("record") == "ok" and lim.get("checked") is True
    fault = None
    if known and lim.get("ok") is False:
        fault = _classify(str(lim.get("reason") or ""))
        if fault is None:
            known = False   # e.g. a failed read: unknown, never "ready"
    channels = lim.get("channels") or {}
    out = {}
    for chip, (node, _, _, name) in CHIPS.items():
        count = detector.counts[chip] if detector else 0
        if count:
            state, what = "peak", None
        elif fault and chip in fault[1]:
            state, what = fault[0], fault[2]
        elif not known:
            state, what = "unknown", None
        elif (channels.get(node) or {}).get("limit") in ("no-data", "no-speaker"):
            state, what = "off", None
        elif (channels.get(node) or {}).get("limit") == "user-set":
            state, what = "user_set", None
        else:
            state, what = "normal", None
        words = WORDS[state].format(name=name, count=count,
                                    times="time" if count == 1 else "times",
                                    what=what,
                                    speaker=(speakers or {}).get(chip) or name,
                                    value=_fmt_dbfs((channels.get(node) or {}).get("dbfs")))
        if state == "user_set" and chip in (data_dbfs or {}):
            value = _fmt_dbfs((channels.get(node) or {}).get("dbfs"))
            d = data_dbfs[chip]
            words = (USER_SET_NO_DATA.format(value=value) if d is None
                     else USER_SET_WITH_DATA.format(value=value, data=_fmt_dbfs(d)))
        if state == "off" and (channels.get(node) or {}).get("limit") == "no-speaker":
            words = NO_SPEAKER.format(name=name)
        if state == "missing" and fault[1] == {"L", "R"}:
            words = MAINS_MISSING
        out[chip] = {"state": state, "count": count, "words": words}
    return {"chips": out}


def refusal_message(reason: str) -> tuple[str, str] | None:
    """(code, UX text) for an open_gate refusal caused by the limiters."""
    fault = _classify(reason)
    if fault is None:
        return None
    state, which, what = fault
    names = [CHIPS[c][3] for c in CHIPS if c in which]
    name = " and ".join(names) if len(names) <= 2 else "every speaker"
    if state == "missing" and which == {"L", "R"}:
        return "limiter_missing", MAINS_MISSING
    if state == "missing":
        verb = "is" if len(names) == 1 else "are"
        text = (f"Not applied: the {name} limiter is missing, so {name} "
                f"{verb} not protected.")
    else:
        text = WORDS["mismatch"].format(name=name, what=what)
    return f"limiter_{state}", text


async def run_detector(levels_hw_out, cdsp, detector: BackstopDetector) -> None:
    """Feed each new hw-out snapshot to the detector (dedup by graph clock)."""
    last_key = None
    while True:
        try:
            snap = levels_hw_out.snapshot()
            if snap is not None:
                key = (snap.get("pos"), snap.get("nsec"))
                if key != last_key:
                    last_key = key
                    gm = cdsp.get_gm_state() if cdsp else None
                    detector.feed(levels_hw_out.peak(),
                                  thresholds_from((gm or {}).get("limiter")))
        except Exception:
            log.exception("backstop detector")
        await asyncio.sleep(POLL_S)
