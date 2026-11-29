"""F-596: one profile-name check for every path the name ends up in."""

import pathlib

import pytest
from pydantic import ValidationError

from app.filter_routes import FilterGenerateRequest
from app.measurement.routes import StartRequest
from app.names import check_profile_name

REPO = pathlib.Path(__file__).resolve().parents[4]
BAD = ["", "../etc", "a/b", ".hidden", "..", "x\n", "x\x00", "a b", "-lead", "x" * 65, "ü-profile"]


@pytest.mark.parametrize("name", BAD)
def test_bad_names_refused(name):
    with pytest.raises(ValueError):
        check_profile_name(name)


def test_every_committed_profile_name_passes():
    names = [p.stem for p in (REPO / "configs/speakers/profiles").glob("*.yml")]
    assert names
    for n in names:
        assert check_profile_name(n) == n


@pytest.mark.parametrize("name", ["../../etc/passwd", "a/b", "x\n"])
def test_generate_request_refuses(name):
    with pytest.raises(ValidationError):
        FilterGenerateRequest(profile=name)


def test_measurement_start_refuses_and_allows_none():
    with pytest.raises(ValidationError):
        StartRequest(channels=[], profile_name="../x")
    assert StartRequest(channels=[], profile_name=None).profile_name is None
    assert StartRequest(channels=[], profile_name="2way-80hz-sealed").profile_name == "2way-80hz-sealed"
