"""F-596: profile names in filesystem paths (team-lead's rule, 2026-11-29).

No new character rule: only empty, NUL, "/" and a leading "." are refused;
the main fix is containment (the resolved path stays in its folder).
"""

import os
import pathlib

import pytest
from pydantic import ValidationError

from app.filter_routes import FilterGenerateRequest
from app.measurement.routes import StartRequest
from app.names import contained, safe_profile_name
from config_generator import load_profile

REPO = pathlib.Path(__file__).resolve().parents[4]
BAD = ["", "a/b", "../etc", "..", ".", ".hidden", "x\x00y", "/abs"]
FREE = ["My Profile", "PA-2way", "über", "a..b", "x_1.v2", "name with  spaces"]


@pytest.mark.parametrize("name", BAD)
def test_refused(name):
    with pytest.raises(ValueError):
        safe_profile_name(name)


@pytest.mark.parametrize("name", FREE)
def test_no_new_character_rule(name):
    assert safe_profile_name(name) == name


def test_every_committed_profile_and_venue_name_passes():
    names = [p.stem for d in ("configs/speakers/profiles", "configs/venues")
             for p in (REPO / d).glob("*.yml")]
    assert len(names) > 5
    for n in names:
        assert safe_profile_name(n) == n, n


def test_contained():
    assert contained("/base", "p", "20261129_010203") == "/base/p/20261129_010203"
    for bad in (("..",), ("a", "..", ".."), ("/etc",), ("",)):
        with pytest.raises(ValueError):
            contained("/base", *bad)


def test_loader_refuses_names_that_leave_the_folder(tmp_path):
    (tmp_path / "ok.yml").write_text("name: ok\n")
    assert load_profile("ok", profiles_dir=str(tmp_path)) == {"name": "ok"}
    with pytest.raises(ValueError):
        load_profile("../ok", profiles_dir=str(tmp_path / "sub"))


def test_loader_follows_a_symlinked_profile(tmp_path):
    """The F-566 merged view: profiles are symlinks into other dirs."""
    real = tmp_path / "store" / "p.yml"
    real.parent.mkdir()
    real.write_text("name: p\n")
    view = tmp_path / "view"
    view.mkdir()
    os.symlink(real, view / "p.yml")
    assert load_profile("p", profiles_dir=str(view)) == {"name": "p"}


@pytest.mark.parametrize("name", ["../../etc/passwd", "a/b", ".x"])
def test_generate_request_refuses(name):
    with pytest.raises(ValidationError):
        FilterGenerateRequest(profile=name)


def test_measurement_start_refuses_and_allows_none():
    with pytest.raises(ValidationError):
        StartRequest(channels=[], profile_name="../x")
    assert StartRequest(channels=[], profile_name=None).profile_name is None
    assert StartRequest(channels=[], profile_name="My Profile").profile_name == "My Profile"
