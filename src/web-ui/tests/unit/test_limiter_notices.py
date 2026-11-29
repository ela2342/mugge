"""D-123 (owner): notices for speakers without power data and user overrides.

"For speakers without data, I want a fat warning and a way to adjust the
settings." The notices (app/limiter_notices.py) feed the Speakers tab
(limiter preview), the Activate result and the status bar (/ws/system).
"""

import pytest

from app import limiter_indicators, limiter_notices as ln
from app.speaker_routes import _validate_identity, _validate_profile

PROFILE = {"speakers": {
    "sat_left": {"identity": "wb", "role": "satellite", "channel": 0},
    "sat_right": {"identity": "wb", "role": "satellite", "channel": 1},
    "sub1": {"identity": "sub", "role": "subwoofer", "channel": 2,
             "limiter_ceiling_override_dbfs": 0.0},
}}
IDENTITIES = {"wb": {"name": "Wideband Self-Built v1"}, "sub": {"name": "S218"}}
SLOTS = {
    "combined_left_hp.wav": {"speaker": "sat_left", "dbfs": -33.85, "limit": "fail-safe"},
    "combined_right_hp.wav": {"speaker": "sat_right", "dbfs": -33.85, "limit": "fail-safe"},
    "combined_sub1_lp.wav": {"speaker": "sub1", "dbfs": -14.87, "limit": "user-override",
                             "override_dbfs": 0.0, "override_clamped": True},
    "combined_sub2_lp.wav": {"speaker": None, "dbfs": -14.87, "limit": "same-kind"},
}


def test_no_power_data_notice_text_and_merged_sides():
    n = ln.notices(SLOTS, PROFILE, IDENTITIES)
    nodata = [x for x in n if x["kind"] == "no_power_data"]
    assert len(nodata) == 1 and nodata[0]["chips"] == ["L", "R"]
    assert nodata[0]["text"] == (
        "No power data for Wideband Self-Built v1 (Left, Right): limiter held at "
        "the safe floor (-33.85 dBFS), PA will be quieter than it can be.")


def test_override_notice_says_it_was_clamped():
    n = [x for x in ln.notices(SLOTS, PROFILE, IDENTITIES) if x["kind"] == "user_override"]
    assert len(n) == 1 and n[0]["chips"] == ["S1"] and n[0]["clamped"] is True
    assert "-14.87 dBFS" in n[0]["text"] and "clamped to the amp-chain cap" in n[0]["text"]


def test_no_notice_for_data_backed_or_empty_slots():
    ok = {"combined_left_hp.wav": {"speaker": "sat_left", "dbfs": -33.85, "limit": "heat"},
          "combined_sub2_lp.wav": {"speaker": None, "dbfs": -14.87, "limit": "fail-safe"}}
    assert ln.notices(ok, PROFILE, IDENTITIES) == []


def test_status_notices_from_gm_channels():
    gm = {"record": "ok", "profile": "p-status", "channels": {
        "left_hp": {"dbfs": -33.85, "limit": "fail-safe"},
        "right_hp": {"dbfs": -33.85, "limit": "fail-safe"},
        "sub1_lp": {"dbfs": -14.87, "limit": "amp"}}}
    reads = []

    def read_yaml(sub, name):
        reads.append((sub, name))
        return PROFILE if sub == "profiles" else IDENTITIES.get(name)

    n = ln.status_notices(gm, read_yaml, now=1000.0)
    assert [x["kind"] for x in n] == ["no_power_data"]
    assert n[0]["speaker"] == "Wideband Self-Built v1"
    ln.status_notices(gm, read_yaml, now=1001.0)          # cached
    assert reads.count(("profiles", "p-status")) == 1


def test_status_notices_empty_without_record_or_issue():
    assert ln.status_notices(None, lambda *a: None) == []
    assert ln.status_notices({"record": "ok", "profile": "x", "channels": {
        "left_hp": {"limit": "heat"}}}, lambda *a: None) == []


def test_override_chip_state():
    gm = {"record": "ok", "checked": True, "ok": True, "failsafe": False,
          "channels": {"sub1_lp": {"limit": "user-override"}, "left_hp": {"limit": "heat"}}}
    c = limiter_indicators.chips(gm, None)["chips"]
    assert c["S1"]["state"] == "override" and c["L"]["state"] == "normal"


@pytest.mark.parametrize("bad", [0, -5, "500", True])
def test_identity_power_must_be_positive_or_empty(bad):
    ident = {"name": "x", "type": "sealed", "impedance_ohm": 8, "sensitivity_db_spl": 90,
             "max_boost_db": 0, "mandatory_hpf_hz": 20, "max_power_watts": bad}
    assert "max_power_watts" in (_validate_identity(ident) or "")


def test_identity_power_empty_is_allowed():
    ident = {"name": "x", "type": "sealed", "impedance_ohm": 8, "sensitivity_db_spl": 90,
             "max_boost_db": 0, "mandatory_hpf_hz": 20, "max_power_watts": None,
             "min_impedance_ohm": 6.5}
    assert _validate_identity(ident) is None


@pytest.mark.parametrize("bad", [1.0, "loud", float("inf"), True])
def test_profile_override_must_be_at_most_0_dbfs(bad):
    prof = {"name": "p", "topology": "2way",
            "crossover": {"frequency_hz": 80, "slope_db_per_oct": 48, "type": "linkwitz-riley"},
            "speakers": {"sat_left": {"identity": "wb", "role": "satellite", "channel": 0,
                                      "limiter_ceiling_override_dbfs": bad}}}
    assert "limiter_ceiling_override_dbfs" in (_validate_profile(prof) or "")


def test_limiter_preview_endpoint_flags_the_wideband_mains(client):
    """The shipped pa-2way-80hz-s218 profile: its mains identity has no power
    data, so both mains run at the safe floor and the preview says so."""
    r = client.get("/api/v1/speakers/profiles/pa-2way-80hz-s218/limiter-preview")
    assert r.status_code == 200, r.text
    body = r.json()
    left = body["slots"]["combined_left_hp.wav"]
    assert left["limit"] == "fail-safe" and left["dbfs"] == pytest.approx(-33.85, abs=0.01)
    assert left["amp_clip_cap_dbfs"] > left["dbfs"]
    kinds = [n["kind"] for n in body["notices"]]
    assert kinds == ["no_power_data"]
    assert body["notices"][0]["chips"] == ["L", "R"]


def test_limiter_preview_endpoint_no_notice_for_the_boot_profile(client):
    r = client.get("/api/v1/speakers/profiles/2way-200hz-markaudio-ultimax/limiter-preview")
    assert r.status_code == 200, r.text
    assert r.json()["notices"] == []


def test_limiter_preview_unknown_profile_404(client):
    assert client.get("/api/v1/speakers/profiles/no-such-profile/limiter-preview").status_code == 404
