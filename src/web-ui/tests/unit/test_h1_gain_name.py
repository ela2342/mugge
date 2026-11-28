"""SecSpec 504c4a93 H-1: a gain name must never reach the pw-cli param string
unless it is a well-formed gain_* name that exists on the convolver.

The name is formatted into ``{ params = [ "<name>:Mult" <value> ] }``.  A
name with a quote injected extra params: with value 0 (the always-allowed
zero path, no gate check) ``gain_left_hp:Mult" 10.0 "gain_zz`` became
``[ "gain_left_hp:Mult" 10.0 "gain_zz:Mult" 0 ]``, Mult 10.0 past the D-009
cap.  Fix: F1 exact membership in the discovered gain params (pw-dump plus
enum-params, F-057), else 404 before any write; F2 the name regex at
GainRequest (422) and at the single writer.  Fakes at the process boundary
(``f439_fakes``), as in test_f439_repro.

    F3a  the injected key -> 422 and no pw-cli call at all
    F3b  the writer refuses a malformed name and runs no pw-cli
    F3c  a well-formed unknown name -> 404 gain_not_found and no write
"""

import asyncio

import pytest

from app import config_routes, gain_guard, pw_helpers

from .test_f439_repro import client, fake_pw, gm  # noqa: F401

INJECTED = 'gain_left_hp:Mult" 10.0 "gain_zz'
MALFORMED = [INJECTED, 'gain_left_hp"', "gain_a b", "gain_", "gain_x\n",
             "gain_left_hp:Mult", "Gain_left_hp", "xgain_left_hp"]


def _post(client, gains):
    return client.post("/api/v1/config/gain", json={"gains": gains})


@pytest.mark.parametrize("name", MALFORMED)
def test_F3a_malformed_name_is_422_and_runs_no_pw_cli(gm, fake_pw, client,
                                                     name):
    fake_pw.mults["gain_left_hp"] = 0.001
    resp = _post(client, {name: 0.0})
    assert resp.status_code == 422, resp.text
    assert fake_pw.calls == []
    assert fake_pw.mults["gain_left_hp"] == 0.001


@pytest.mark.parametrize("name", MALFORMED)
def test_F3b_writer_refuses_a_malformed_name(fake_pw, name):
    assert pw_helpers._set_mult_sync(42, name, 0.0) is None
    assert asyncio.run(pw_helpers.set_mult(42, name, 0.0)) is False
    result = asyncio.run(gain_guard.guarded_set_mult(42, name, 0.0))
    assert not result.ok
    assert fake_pw.calls == []


def test_F3c_unknown_name_is_404_and_writes_nothing(gm, fake_pw, client):
    """The whole request is refused, also the known name in it."""
    resp = _post(client, {"gain_left_hp": 0.0, "gain_zz": 0.0})
    assert resp.status_code == 404, resp.text
    assert resp.json() == {"ok": False, "error": "gain_not_found",
                           "names": ["gain_zz"]}
    assert fake_pw.writes == []


def test_F1_enum_only_name_is_accepted(gm, fake_pw, client):
    """F-057: a gain that pw-dump leaves out is found via enum-params."""
    fake_pw.dump_omits = {"gain_left_hp"}
    resp = _post(client, {"gain_left_hp": 0.0})
    assert resp.status_code == 200, resp.text
    assert fake_pw.writes == [("gain_left_hp", "0")]


def test_F1_known_name_still_written(gm, fake_pw, client):
    resp = _post(client, {"gain_left_hp": 0.0005})
    assert resp.status_code == 200, resp.text
    assert fake_pw.writes == [("gain_left_hp", "0.0005")]


def test_F1_mock_mode_unknown_name_is_404(monkeypatch, client):
    monkeypatch.setattr(config_routes, "MOCK_MODE", True)
    before = dict(config_routes._mock_gains)
    resp = _post(client, {"gain_zz": 0.0})
    assert resp.status_code == 404, resp.text
    assert config_routes._mock_gains == before
