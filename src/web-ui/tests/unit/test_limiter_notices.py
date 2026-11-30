"""D-123 (owner): notices for speakers without power data and user-set limiters.

"For speakers without data, I want a fat warning and a way to adjust the
settings." and "The only safe value for an unknown speaker is negative
infinity." The notices (app/limiter_notices.py) feed the Speakers tab boxes,
the Activate result and the status-bar chip tooltips. Texts: UX r4 ad396409
+ team-lead's changes + the silent addendum ade8f7c7.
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
    "combined_left_hp.wav": {"speaker": "sat_left", "dbfs": -48.0, "limit": "no-data",
                             "amp_clip_cap_dbfs": -4.2},
    "combined_right_hp.wav": {"speaker": "sat_right", "dbfs": -48.0, "limit": "no-data",
                              "amp_clip_cap_dbfs": -4.2},
    "combined_sub1_lp.wav": {"speaker": "sub1", "dbfs": -2.9, "limit": "user-set",
                             "override_dbfs": 0.0, "override_clamped": True,
                             "data_dbfs": -14.87, "amp_clip_cap_dbfs": -2.9},
    "combined_sub2_lp.wav": {"speaker": None, "dbfs": -48.0, "limit": "no-speaker"},
}


def test_no_power_data_notice_text_and_merged_sides():
    n = ln.notices(SLOTS, PROFILE, IDENTITIES)
    nodata = [x for x in n if x["kind"] == "no_power_data"]
    assert len(nodata) == 1 and nodata[0]["chips"] == ["L", "R"]
    assert nodata[0]["speaker_keys"] == ["sat_left", "sat_right"]
    assert nodata[0]["text"] == (       # UX ade8f7c7 §1, verbatim
        "No power data for Wideband Self-Built v1 (Left, Right): this speaker stays "
        "silent until you set its limiter or enter its power data.")
    assert nodata[0]["cap_dbfs"] == -4.2
    assert nodata[0]["field_note"] == (  # owner via team-lead, verbatim
        "No power data for this speaker, so this value is not checked against it "
        "\u2014 only capped at the amp limit (-4.20 dBFS).")


def test_user_set_with_data_shows_both_and_the_cap():
    n = [x for x in ln.notices(SLOTS, PROFILE, IDENTITIES) if x["kind"] == "user_set"]
    assert len(n) == 1 and n[0]["chips"] == ["S1"] and n[0]["clamped"] is True
    assert n[0]["text"] == (
        "Limiter for S218 (Sub 1) set by you (you: -2.90 dBFS; from data: -14.87 dBFS). "
        "Your value, not checked against this speaker. Set to the amp limit, -2.90 dBFS.")
    assert n[0]["field_note"] is None    # it has data: the no-data sentence is not true


def test_user_set_without_data():
    slots = {"combined_left_hp.wav": {"speaker": "sat_left", "dbfs": -25.0, "limit": "user-set",
                                      "override_dbfs": -25.0, "data_dbfs": None,
                                      "amp_clip_cap_dbfs": -4.2}}
    n = ln.notices(slots, PROFILE, IDENTITIES)
    assert n[0]["text"] == ("Limiter for Wideband Self-Built v1 (Left) set by you: -25.00 dBFS. "
                            "Your value, not checked against this speaker.")
    assert n[0]["field_note"].startswith("No power data for this speaker")


def test_no_notice_for_data_backed_or_empty_slots():
    ok = {"combined_left_hp.wav": {"speaker": "sat_left", "dbfs": -33.85, "limit": "heat"},
          "combined_sub2_lp.wav": {"speaker": None, "dbfs": -48.0, "limit": "no-speaker"}}
    assert ln.notices(ok, PROFILE, IDENTITIES) == []


def test_status_notices_from_gm_channels():
    gm = {"record": "ok", "profile": "p-status", "channels": {
        "left_hp": {"dbfs": -48.0, "limit": "no-data"},
        "right_hp": {"dbfs": -48.0, "limit": "no-data"},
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


def test_user_set_chip_state():
    gm = {"record": "ok", "checked": True, "ok": True, "failsafe": False,
          "channels": {"sub1_lp": {"limit": "user-set", "dbfs": -20.0}, "left_hp": {"limit": "heat"}}}
    c = limiter_indicators.chips(gm, None)["chips"]
    assert c["S1"]["state"] == "user_set" and c["L"]["state"] == "normal"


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
    data, so both mains are silent and the preview says so (#99, D-123)."""
    r = client.get("/api/v1/speakers/profiles/pa-2way-80hz-s218/limiter-preview")
    assert r.status_code == 200, r.text
    body = r.json()
    left = body["slots"]["combined_left_hp.wav"]
    assert left["limit"] == "no-data"
    assert left["amp_clip_cap_dbfs"] > left["dbfs"]
    kinds = [n["kind"] for n in body["notices"]]
    assert kinds == ["no_power_data"]
    assert body["notices"][0]["chips"] == ["L", "R"]
    assert body["notices"][0]["cap_dbfs"] == left["amp_clip_cap_dbfs"]


def test_limiter_preview_endpoint_no_notice_for_the_boot_profile(client):
    r = client.get("/api/v1/speakers/profiles/2way-200hz-markaudio-ultimax/limiter-preview")
    assert r.status_code == 200, r.text
    assert r.json()["notices"] == []


def test_limiter_preview_unknown_profile_404(client):
    assert client.get("/api/v1/speakers/profiles/no-such-profile/limiter-preview").status_code == 404


def test_active_profile_endpoint(client, tmp_path, monkeypatch):
    monkeypatch.setenv("MUGGE_COEFFS_DIR", str(tmp_path))
    assert client.get("/api/v1/speakers/active-profile").json() == {"profile": None, "generation": None}
    (tmp_path / "g3").mkdir()
    (tmp_path / "g3" / "meta.json").write_text('{"profile": "pa-2way-80hz-s218"}')
    (tmp_path / "current").symlink_to("g3")
    assert client.get("/api/v1/speakers/active-profile").json() == {
        "profile": "pa-2way-80hz-s218", "generation": "g3"}


def test_loaded_data_dbfs_from_the_loaded_record(tmp_path):
    """The chips' Y comes from the loaded generation's limiter.json (what GM
    applies): user-set slots only; None = no power data; cached by name."""
    import json
    import types
    gen = tmp_path / "g4"
    gen.mkdir()
    (gen / "limiter.json").write_text(json.dumps({"slots": {
        "combined_left_hp.wav": {"limit": "user-set", "data_dbfs": None},
        "combined_right_hp.wav": {"limit": "user-set", "data_dbfs": -33.85},
        "combined_sub1_lp.wav": {"limit": "amp", "data_dbfs": -14.87},
        "combined_sub2_lp.wav": {"limit": "no-speaker"}}}))
    store = types.SimpleNamespace(loaded_generation=lambda: "g4", root=lambda: tmp_path)
    ln._RECORD_CACHE.clear()
    assert ln.loaded_data_dbfs(store) == {"L": None, "R": -33.85}
    (gen / "limiter.json").write_text("garbage")      # immutable: the cache holds
    assert ln.loaded_data_dbfs(store) == {"L": None, "R": -33.85}
    ln._RECORD_CACHE.clear()
    assert ln.loaded_data_dbfs(store) == {}            # unreadable: unknown
    none = types.SimpleNamespace(loaded_generation=lambda: None, root=lambda: tmp_path)
    assert ln.loaded_data_dbfs(none) == {}
