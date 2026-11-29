"""Per-speaker limiter indicators (UX r2 b8717e63; app/limiter_indicators.py)."""

import math

import pytest

from app import limiter_indicators as li

# GM get_state.limiter for the shipped record (limiter_guard::status_json).
CHANNELS = {
    "left_hp": {"node": "left_hp", "dbfs": -33.85, "limit": "heat", "backstop": 0.0215061},
    "right_hp": {"node": "right_hp", "dbfs": -33.85, "limit": "heat", "backstop": 0.0215061},
    "sub1_lp": {"node": "sub1_lp", "dbfs": -14.82, "limit": "amp", "backstop": 0.192276},
    "sub2_lp": {"node": "sub2_lp", "dbfs": -14.82, "limit": "same-kind", "backstop": 0.192276},
}


def gm(ok=True, reason=None, checked=True, failsafe=False, record="ok"):
    return {"record": record, "checked": checked, "ok": ok if checked else None,
            "reason": reason, "failsafe": failsafe, "channels": CHANNELS}


def states(section):
    return {c: v["state"] for c, v in section["chips"].items()}


class TestChips:

    def test_normal(self):
        out = li.chips(gm(), li.BackstopDetector())
        assert states(out) == dict.fromkeys(li.CHIPS, "normal")
        assert out["chips"]["L"]["words"] == "Limiter ready."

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
        assert states(out) == {"L": "missing", "R": "missing", "S1": "normal", "S2": "normal"}
        assert out["chips"]["L"]["words"] == out["chips"]["R"]["words"] == (
            "Gate not opened: the mains limiter (Left and Right) is missing, so "
            "Left and Right are not protected.")

    def test_mismatch_profile(self):
        out = li.chips(gm(ok=False, reason="limiter mismatch: limiter_sub2 th 1 vs record 0.18"), None)
        assert states(out)["S2"] == "mismatch"
        assert states(out)["S1"] == "normal"
        assert out["chips"]["S2"]["words"] == (
            "Gate not opened: the Sub 2 limiter setting doesn't match the speaker profile.")

    def test_mismatch_filters_named_slot(self):
        out = li.chips(gm(ok=False, reason=(
            "these filters need a limiter update (rebuild): combined_sub1_lp.wav "
            "f_max Some(2000.0) Hz > built Some(1122.1) Hz")), None)
        assert states(out) == {"L": "normal", "R": "normal", "S1": "mismatch", "S2": "normal"}
        assert out["chips"]["S1"]["words"].endswith("doesn't match the loaded filters.")

    def test_mismatch_filters_all(self):
        out = li.chips(gm(ok=False, reason="filters changed, restart needed (loaded g1, current g2)"), None)
        assert states(out) == dict.fromkeys(li.CHIPS, "mismatch")

    def test_failsafe_all_four(self):
        out = li.chips(gm(failsafe=True), None)
        assert states(out) == dict.fromkeys(li.CHIPS, "failsafe")
        assert out["chips"]["R"]["words"].startswith("Safe but quieter")

    def test_peak_is_most_serious(self):
        det = li.BackstopDetector()
        det.counts["S1"] = 2
        out = li.chips(gm(ok=False, reason="limiter missing: limiter_sub1 (x)", failsafe=True), det)
        assert out["chips"]["S1"]["state"] == "peak"
        assert out["chips"]["S1"]["count"] == 2
        assert out["chips"]["S1"]["words"] == (
            "A peak got past the Sub 1 limiter. The backstop caught it (2 times). "
            "Click to clear.")
        assert out["chips"]["L"]["state"] == "failsafe"


class TestBackstopDetector:

    def thresholds(self):
        return li.thresholds_from(gm())

    def test_threshold_is_th_plus_0_1_db(self):
        thr = self.thresholds()
        # mains th -33.85 dBFS (0.0203031), clamp th + 0.5 dB
        assert thr["L"] == pytest.approx(20 * math.log10(0.0203031) + 0.1, abs=0.01)
        assert thr["S2"] == pytest.approx(-14.82 + 0.1, abs=0.01)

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
        peaks[2] = -14.82    # the limiter holding the ceiling exactly
        assert det.feed(peaks, thr) == []

    def test_no_record_no_hits(self):
        det = li.BackstopDetector()
        assert det.feed([0.0] * 8, li.thresholds_from(None)) == []


class TestRefusalMessage:

    def test_missing_mains(self):
        assert li.refusal_message("limiter missing: limiter_mains (not in the running convolver)") == (
            "limiter_missing",
            "Gate not opened: the mains limiter (Left and Right) is missing, so "
            "Left and Right are not protected.")

    def test_mismatch_filters(self):
        code, text = li.refusal_message("loaded filters do not match their checksums: g1/combined_left_hp.wav")
        assert code == "limiter_mismatch"
        assert text == ("Gate not opened: the Left limiter setting doesn't match "
                        "the loaded filters.")

    @pytest.mark.parametrize("reason", ["watchdog latched", "gate state unknown: x",
                                        "no venue loaded"])
    def test_other_reasons_are_not_limiter(self, reason):
        assert li.refusal_message(reason) is None
