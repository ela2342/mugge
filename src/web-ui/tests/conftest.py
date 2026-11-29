"""Root conftest — shared marker registration and path setup.

Mock mode env vars, SessionConfig patch, and the ``client`` fixture live
in ``tests/unit/conftest.py``.  Browser fixtures live in
``tests/integration/conftest.py``.  Real-stack E2E fixtures live in
``tests/e2e/conftest.py``.
"""

import os
import sys

import pytest

# Add room-correction scripts to sys.path (shared across all test tiers).
_RC_DIR = os.path.normpath(os.path.join(
    os.path.dirname(__file__), "..", "..", "room-correction"))
if _RC_DIR not in sys.path:
    sys.path.insert(0, _RC_DIR)

_MOCK_DIR = os.path.join(_RC_DIR, "mock")
if _MOCK_DIR not in sys.path:
    sys.path.insert(0, _MOCK_DIR)

_MEAS_DIR = os.path.normpath(os.path.join(
    os.path.dirname(__file__), "..", "..", "measurement"))
if _MEAS_DIR not in sys.path:
    sys.path.insert(0, _MEAS_DIR)


# ---------------------------------------------------------------------------
# Real-stack guard (F-614, QE rulings e2988620)
# ---------------------------------------------------------------------------

#: Set by scripts/test-e2e.sh (CI and ``nix run .#test-e2e``). A real-stack
#: runner guarantees the stack is up, so an unreachable stack is a failure.
REQUIRE_STACK_ENV = "PI4AUDIO_REQUIRE_STACK"


@pytest.fixture(scope="session")
def require_stack():
    """Return ``guard(reason)`` for "the stack is not reachable".

    With ``PI4AUDIO_REQUIRE_STACK=1`` (the real-stack runner) the guard FAILS
    the test, so a stack that never came up turns the job red instead of
    skipping every test silently. Without it (a developer running pytest
    without a stack) the guard skips, as before.
    """
    def guard(reason: str):
        if os.environ.get(REQUIRE_STACK_ENV) == "1":
            pytest.fail(f"{reason} ({REQUIRE_STACK_ENV}=1: the runner "
                        "requires the stack)", pytrace=False)
        pytest.skip(reason)
    return guard


# ---------------------------------------------------------------------------
# Marker registration (all tiers)
# ---------------------------------------------------------------------------

def pytest_configure(config):
    config.addinivalue_line("markers", "needs_pw: requires running PipeWire")
    config.addinivalue_line("markers", "needs_usb_audio: requires USB audio hardware")
    config.addinivalue_line("markers", "needs_acoustic: requires acoustic environment")
    config.addinivalue_line("markers", "audio_producing: test produces audible output")
