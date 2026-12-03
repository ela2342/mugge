"""F-635: per-channel hw-out expectations derived from the signal + profile.

tests/fixtures/backend.py no longer hard-codes which stimulus channels sound
after Open Gate; hw_out_expectations() derives it from the stimulus frequency
and the active (boot) profile: silent = a slot GM hard-zeroes (D-124,
limiter_ceilings SILENT), sound = the stimulus an octave inside the slot's
pass band, no_control = the stimulus in its stopband.
"""

import sys
from pathlib import Path

_tests_dir = str(Path(__file__).resolve().parent.parent)
if _tests_dir not in sys.path:
    sys.path.insert(0, _tests_dir)

from fixtures import backend  # noqa: E402


def test_the_1khz_tone_on_the_shipped_boot_profile():
    """The mains (200 Hz high-pass) carry 1 kHz; sub 1 (200 Hz low-pass) is
    no control for it; sub 2 has no speaker, so it is silent (D-124)."""
    assert backend.tone().TONE_FREQ_HZ == 1000
    assert backend.hw_out_expectations() == {
        0: "sound", 1: "sound", 2: "no_control", 3: "silent"}


def test_a_sub_band_stimulus_flips_mains_and_sub():
    assert backend.hw_out_expectations(50.0) == {
        0: "no_control", 1: "no_control", 2: "sound", 3: "silent"}


def test_near_the_crossover_nothing_is_a_control():
    exp = backend.hw_out_expectations(250.0)    # within an octave of 200 Hz
    assert exp[0] == exp[1] == exp[2] == "no_control" and exp[3] == "silent"


def test_the_old_names_are_derived():
    assert backend.SOUNDING_AFTER_OPEN_HW_OUT_CHANNELS == (0, 1)
    assert backend.SILENT_AFTER_OPEN_HW_OUT_CHANNELS == (3,)
    assert backend.LOWPASSED_HW_OUT_CHANNELS == (2,)
    assert backend.SILENT_AFTER_OPEN_GAIN_NODES == ("gain_sub2_lp",)
    from fixtures.backend import SOUNDING_AFTER_OPEN_HW_OUT_CHANNELS as via_import
    assert via_import == (0, 1)


def test_every_stimulus_channel_has_one_expectation():
    exp = backend.hw_out_expectations()
    assert sorted(exp) == list(backend.STIMULUS_HW_OUT_CHANNELS)
    assert set(exp.values()) <= {"sound", "silent", "no_control"}


def test_pass_band_rules():
    p = backend._passes
    assert p("highpass", [200.0], None, 400.0) and not p("highpass", [200.0], None, 399.0)
    assert p("lowpass", [200.0], None, 100.0) and not p("lowpass", [200.0], None, 101.0)
    assert p("bandpass", [300.0, 2000.0], (300.0, 2000.0), 1000.0)
    assert not p("bandpass", [300.0, 2000.0], (300.0, 2000.0), 1500.0)
    assert p("fullrange", [], None, 20.0)
