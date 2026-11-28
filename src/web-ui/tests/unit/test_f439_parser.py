"""pw_helpers.parse_gain_mults, the mute_all read-back parser (F-439 A2).

AE c9fce2ee: the value comes only from the line directly after the exact
``String "<name>:Mult"`` key; nan/inf are unparsable.  Real-format text
(PR63 session log 7b065085 l.579-647) via ``FakePipeWire.enum_text``.
Kills M9 (prefix match) and the "next Float anywhere" variant.
"""

import pytest

from app.pw_helpers import parse_gain_mults

from .f439_fakes import FakePipeWire, three_way_gains


def _text(mults, raw=None):
    pw = FakePipeWire()
    pw.mults = dict(mults)
    pw.enum_raw = raw or {}
    return pw.enum_text()


def test_parse_three_way_real_format():
    mults = three_way_gains()
    assert parse_gain_mults(_text(mults)) == mults


@pytest.mark.parametrize("order", ["short_first", "long_first"])
def test_parse_prefix_names_kept_apart(order):
    """gain_left_hp and gain_left_hp_x hold different values (M9)."""
    pair = [("gain_left_hp", 0.0), ("gain_left_hp_x", 0.5)]
    if order == "long_first":
        pair.reverse()
    assert parse_gain_mults(_text(dict(pair))) == {
        "gain_left_hp": 0.0, "gain_left_hp_x": 0.5}


def test_parse_only_the_next_line():
    """A key with no Float line directly after it is unparsable."""
    text = "\n".join([
        '        String "gain_a:Mult"',
        '        String "gain_a:Add"',
        "        Float 0.000000",
        '        String "gain_b:Mult"',
        "        Bool false",
        '        String "gain_c:Mult"',
    ])
    assert parse_gain_mults(text) == {"gain_a": None, "gain_b": None,
                                      "gain_c": None}


@pytest.mark.parametrize("raw", ["nan", "-nan", "inf", "-inf", "x1"])
def test_parse_non_finite_is_unparsable(raw):
    assert parse_gain_mults(_text({"gain_a": 0.0}, {"gain_a": raw})) == {
        "gain_a": None}


def test_parse_exact_quoted_key():
    text = "\n".join([
        '        String "gain_a:Mult_x"', "        Float 0.5",
        '        String "xgain_b:Mult"', "        Float 0.5",
        '        String "gain_c:Mult"', "        Float 0.000000",
    ])
    assert parse_gain_mults(text) == {"gain_c": 0.0}


def test_parse_conflicting_duplicate_is_unparsable():
    text = "\n".join([
        '        String "gain_a:Mult"', "        Float 0.000000",
        '        String "gain_a:Mult"', "        Float 0.500000",
    ])
    assert parse_gain_mults(text) == {"gain_a": None}


def test_parse_ignores_control_add_and_other_floats():
    mults = parse_gain_mults(_text({"gain_a": 0.25}))
    assert mults == {"gain_a": 0.25}
