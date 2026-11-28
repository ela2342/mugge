"""Passkey RP origins (D-098, SecSpec c53acc44): exact https origins only.

WebAuthn verification compares the client's origin exactly against
EXPECTED_ORIGINS.  With the LAN on 443 only, the default is
https://<RP_ID> (no :8080).  An http:// origin or one with a wildcard is
dropped, never widened; if nothing valid is left the list is empty and
every verification fails (fail closed).
"""

import pytest

from app.auth import webauthn


def _origins(monkeypatch, raw):
    if raw is None:
        monkeypatch.delenv("PI4AUDIO_RP_ORIGIN", raising=False)
    else:
        monkeypatch.setenv("PI4AUDIO_RP_ORIGIN", raw)
    return webauthn._get_expected_origins()


def test_default_is_443_without_port(monkeypatch):
    assert _origins(monkeypatch, None) == [f"https://{webauthn.RP_ID}"]
    assert all(":8080" not in o for o in _origins(monkeypatch, None))


def test_production_value_is_exactly_one_origin(monkeypatch):
    assert _origins(monkeypatch, "https://mugge.local") == ["https://mugge.local"]


def test_list_is_split_and_trimmed(monkeypatch):
    assert _origins(monkeypatch, " https://a.example , https://b.example:8443 ,") == [
        "https://a.example", "https://b.example:8443"]


@pytest.mark.parametrize("bad", ["http://mugge.local", "https://*.local", "*",
                                 "mugge.local", "HTTP://mugge.local"])
def test_non_exact_https_origin_is_dropped(monkeypatch, bad):
    assert _origins(monkeypatch, f"https://mugge.local,{bad}") == ["https://mugge.local"]


def test_nothing_valid_left_fails_closed(monkeypatch):
    assert _origins(monkeypatch, "http://mugge.local,*") == []
