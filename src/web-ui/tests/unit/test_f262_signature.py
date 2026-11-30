"""The F-262 xfail signature (tests/fixtures/f262.py; QE ruling, F-631).

Only a session that ended in "error" with the F-631 text and ONLY
minimum-phase failures counts as F-262; everything else must fail the
full-session tests, never hide behind the xfail.
"""

import os
import sys

import pytest

# tests/ on sys.path for the fixtures package (as test_read_back_gains.py).
_tests_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _tests_dir not in sys.path:
    sys.path.insert(0, _tests_dir)

from fixtures.f262 import F262Signature, failed_checks, raise_if_f262  # noqa: E402

MP = ("minimum phase: energy in the first half 50.0% (needs > 90%), peak at "
      "sample 3000 = 18.3% of the length (needs < 10%)")


def _err(msg):
    return {"state": "error", "error_message": msg}


def test_min_phase_only_is_f262():
    with pytest.raises(F262Signature):
        raise_if_f262(_err(f"Filter verification failed: sat_left: {MP}"))
    with pytest.raises(F262Signature):
        raise_if_f262(_err(f"Filter verification failed: sat_left: {MP} | sub1: {MP}"))


@pytest.mark.parametrize("msg", [
    # another check failed too, on the same or another channel
    f"Filter verification failed: sat_left: {MP}; D-009: Max gain: 0.42dB at 31.2Hz",
    f"Filter verification failed: sat_left: {MP} | sub1: format: Tap count 8192",
    "Filter verification failed: sub1: D-009: Max gain: 0.42dB at 31.2Hz",
    # the old text, without the F-631 details
    "Filter verification failed — see verification results",
    "Filter verification failed",
    # any other error
    "Recording too quiet on channel 0",
    None,
])
def test_anything_else_is_not_f262(msg):
    raise_if_f262(_err(msg))          # no exception: the test then FAILS


@pytest.mark.parametrize("state", ["complete", "aborted", "idle", None])
def test_non_error_states_are_not_f262(state):
    raise_if_f262({"state": state, "error_message": f"Filter verification failed: a: {MP}"})


def test_failed_checks_parses_the_f631_text():
    assert failed_checks(f"Filter verification failed: a: {MP}; format: x | b: D-009: y") == [
        ("a", MP), ("a", "format: x"), ("b", "D-009: y")]
    assert failed_checks("Filter verification failed: garbage") is None
