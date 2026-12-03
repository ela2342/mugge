"""Per-speaker limiter indicators (UX r2 b8717e63; app/limiter_indicators.py)."""

import math

import pytest

from app import limiter_indicators as li

# GM get_state.limiter for the shipped record (limiter_guard::status_json):
# since #99 sub 2 has no speaker and is silent (clamp 0); no fail-safe.
CHANNELS = {
    "left_hp": {"node": "left_hp", "dbfs": -33.85, "limit": "heat", "backstop": 0.0215061},
    "right_hp": {"node": "right_hp", "dbfs": -33.85, "limit": "heat", "backstop": 0.0215061},
    "sub1_lp": {"node": "sub1_lp", "dbfs": -14.87, "limit": "amp", "backstop": 0.191136},
    "sub2_lp": {"node": "sub2_lp", "dbfs": -48.0, "limit": "no-speaker", "backstop": 0.0},
}


def gm(ok=True, reason=None, checked=True, record="ok", channels=None):
    return {"record": record, "checked": checked, "ok": ok if checked else None,
            "reason": reason, "failsafe": False, "channels": channels or CHANNELS}


def states(section):
    return {c: v["state"] for c, v in section["chips"].items()}


class TestChips:

    def test_normal(self):
        """The shipped record: sub 2 has no speaker, so it is silent: "S2 off"
        (team-lead), with GM's no-speaker text."""
        out = li.chips(gm(), li.BackstopDetector())
        assert states(out) == {"L": "normal", "R": "normal", "S1": "normal", "S2": "off"}
        assert out["chips"]["L"]["words"] == "Limiter ready."
        assert out["chips"]["S2"]["words"] == "No speaker on Sub 2: this output stays silent."

    @pytest.mark.parametrize("lim", [None, {}, gm(checked=False), gm(record="none"),
                                     gm(record="unreadable")])
    def test_unknown_never_ready(self, lim):
        out = li.chips(lim, None)
        assert states(out) == dict.fromkeys(li.CHIPS, "unknown")
        assert out["chips"]["S1"]["words"] == "Limiter state can't be read."

    def test_failed_read_is_unknown(self):
        assert states(li.chips(gm(ok=False, reason="pw-dump timeout"), None)) == \
            dict.fromkeys(li.CHIPS, "unknown")

    def test_missing_names_the_channels(self):
        out = li.chips(gm(ok=False, reason="limiter missing: limiter_mains (not in the running convolver)"), None)
        assert states(out) == {"L": "missing", "R": "missing", "S1": "normal", "S2": "off"}
        assert out["chips"]["L"]["words"] == out["chips"]["R"]["words"] == (
            "Not applied: the mains limiter (Left and Right) is missing, so "
            "Left and Right are not protected.")

    def test_mismatch_profile(self):
        out = li.chips(gm(ok=False, reason="limiter mismatch: limiter_sub2 th 1 vs record 0.18"), None)
        assert states(out)["S2"] == "mismatch"
        assert states(out)["S1"] == "normal"
        assert out["chips"]["S2"]["words"] == (
            "Not applied: the Sub 2 limiter setting doesn't match the speaker profile.")

    def test_mismatch_filters_named_slot(self):
        out = li.chips(gm(ok=False, reason=(
            "these filters need a limiter update (rebuild): combined_sub1_lp.wav "
            "f_max Some(2000.0) Hz > built Some(1122.1) Hz")), None)
        assert states(out) == {"L": "normal", "R": "normal", "S1": "mismatch", "S2": "off"}
        assert out["chips"]["S1"]["words"].endswith("doesn't match the loaded filters.")

    def test_mismatch_filters_all(self):
        out = li.chips(gm(ok=False, reason="filters changed, restart needed (loaded g1, current g2)"), None)
        assert states(out) == dict.fromkeys(li.CHIPS, "mismatch")

    def test_no_failsafe_state_any_more(self):
        """#99: GM always sends failsafe false; the 5b state is gone."""
        assert "failsafe" not in li.WORDS
        lim = {**gm(), "failsafe": True}
        assert "failsafe" not in states(li.chips(lim, None)).values()

    def test_no_data_is_off(self):
        """D-123 (UX ade8f7c7 §2): amber "L off", the speaker named."""
        ch = {**CHANNELS, "left_hp": {**CHANNELS["left_hp"], "limit": "no-data", "dbfs": -48.0}}
        out = li.chips(gm(channels=ch), None, {"L": "Wideband Self-Built v1"})
        assert states(out)["L"] == "off" and states(out)["R"] == "normal"
        assert out["chips"]["L"]["words"] == (
            "No power data for Wideband Self-Built v1: silent until you set its "
            "limiter or enter its power data.")

    def test_user_set(self):
        """D-123 (UX r4 §1): amber "L ✎", never "ready". The tooltip states
        facts only (team-lead): without power data, with it, or (record
        unreadable) just the value."""
        ch = {**CHANNELS, "sub1_lp": {**CHANNELS["sub1_lp"], "limit": "user-set", "dbfs": -20.0}}
        out = li.chips(gm(channels=ch), None)
        assert states(out)["S1"] == "user_set"
        assert out["chips"]["S1"]["words"] == "Limiter set by you: -20.00 dBFS."
        out = li.chips(gm(channels=ch), None, None, {"S1": None})
        assert out["chips"]["S1"]["words"] == (
            "Limiter set by you: -20.00 dBFS. Not checked against this speaker "
            "(no power data).")
        out = li.chips(gm(channels=ch), None, None, {"S1": -14.87})
        assert out["chips"]["S1"]["words"] == (
            "Limiter set by you: -20.00 dBFS (from speaker data: -14.87 dBFS).")

    def test_faults_beat_off(self):
        ch = {**CHANNELS, "sub1_lp": {**CHANNELS["sub1_lp"], "limit": "no-data"}}
        out = li.chips(gm(ok=False, reason="limiter missing: limiter_sub1 (x)", channels=ch), None)
        assert states(out)["S1"] == "missing"

    def test_peak_is_most_serious(self):
        det = li.BackstopDetector()
        det.counts["S1"] = 2
        out = li.chips(gm(ok=False, reason="limiter missing: limiter_sub1 (x)"), det)
        assert out["chips"]["S1"]["state"] == "peak"
        assert out["chips"]["S1"]["count"] == 2
        assert out["chips"]["S1"]["words"] == (
            "A peak got past the Sub 1 limiter. The backstop caught it (2 times). "
            "Click to clear.")
        assert out["chips"]["L"]["state"] == "normal"


class TestBackstopDetector:

    def thresholds(self):
        return li.thresholds_from(gm())

    def test_threshold_is_th_plus_0_1_db(self):
        thr = self.thresholds()
        # mains th -33.85 dBFS (0.0203031), clamp th + 0.5 dB
        assert thr["L"] == pytest.approx(20 * math.log10(0.0203031) + 0.1, abs=0.01)
        assert thr["S1"] == pytest.approx(20 * math.log10(0.191136) - 0.5 + 0.1, abs=0.01)
        assert thr["S2"] is None            # silent: clamp 0, no threshold

    def test_one_hit_per_excursion_and_clear(self):
        det, thr = li.BackstopDetector(), self.thresholds()
        quiet = [-60.0] * 8
        hot = list(quiet)
        hot[0] = -33.6   # above -33.75, below the clamp at -33.35
        assert det.feed(quiet, thr) == []
        assert det.feed(hot, thr) == ["L"]
        assert det.feed(hot, thr) == []      # same excursion
        det.feed(quiet, thr)
        assert det.feed(hot, thr) == ["L"]
        assert det.counts["L"] == 2
        assert det.last["L"][1] == -33.6
        det.clear("L")
        assert det.counts["L"] == 0

    def test_at_the_threshold_is_no_hit(self):
        det, thr = li.BackstopDetector(), self.thresholds()
        peaks = [-60.0] * 8
        peaks[2] = -14.87    # the limiter holding the ceiling exactly
        assert det.feed(peaks, thr) == []

    def test_no_record_no_hits(self):
        det = li.BackstopDetector()
        assert det.feed([0.0] * 8, li.thresholds_from(None)) == []


class TestRefusalMessage:

    def test_missing_mains(self):
        assert li.refusal_message("limiter missing: limiter_mains (not in the running convolver)") == (
            "limiter_missing",
            "Not applied: the mains limiter (Left and Right) is missing, so "
            "Left and Right are not protected.")

    def test_mismatch_filters(self):
        code, text = li.refusal_message("loaded filters do not match their checksums: g1/combined_left_hp.wav")
        assert code == "limiter_mismatch"
        assert text == ("Not applied: the Left limiter setting doesn't match "
                        "the loaded filters.")

    @pytest.mark.parametrize("reason", ["watchdog latched", "gate state unknown: x",
                                        "no venue loaded"])
    def test_other_reasons_are_not_limiter(self, reason):
        assert li.refusal_message(reason) is None
