"""Root conftest — shared marker registration and path setup.

Mock mode env vars, SessionConfig patch, and the ``client`` fixture live
in ``tests/unit/conftest.py``.  Browser fixtures live in
``tests/integration/conftest.py``.  Real-stack E2E fixtures live in
``tests/e2e/conftest.py``.
"""

import os
import re
import shutil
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


# ---------------------------------------------------------------------------
# Failure diagnostics as CI artifacts (F-639, F-629)
# ---------------------------------------------------------------------------

#: Set by scripts/test-e2e.sh (and ci.yml F-629 to $RUNNER_TEMP/e2e-diag);
#: ci.yml uploads that dir when the e2e suite fails. Unset = no copying.
DIAG_DIR_ENV = "E2E_DIAG_DIR"


@pytest.fixture()
def diag_files(request):
    """A list a test appends file paths to (a capture WAV, a record JSON...).

    If the test FAILS and E2E_DIAG_DIR is set, the files that exist are
    copied into E2E_DIAG_DIR/<test id>/, so the CI artifact carries them.
    Opt-in, one line per test: ``diag_files.append(path)``.
    """
    files: list = []
    request.node._diag_files = files
    return files


def _diag_subdir(nodeid: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", nodeid)


def _copy_diag_files(nodeid, files, diag_dir):
    """Copy the existing ``files`` into diag_dir/<test id>/; return the copies.

    Never raises: a diagnostics problem must not change the test outcome.
    """
    if not diag_dir or not files:
        return []
    out = os.path.join(diag_dir, _diag_subdir(nodeid))
    copied = []
    for f in files:
        try:
            if os.path.isfile(f):
                os.makedirs(out, exist_ok=True)
                dst = os.path.join(out, os.path.basename(f))
                shutil.copy2(f, dst)
                copied.append(dst)
        except OSError as exc:
            print(f"[e2e-diag] could not copy {f}: {exc}")
    if copied:
        print(f"[e2e-diag] {nodeid}: {len(copied)} file(s) -> {out}")
    return copied


def _after_report(item, rep):
    """The hook's body: copy the test's diag files after a failed phase."""
    if rep.failed:
        _copy_diag_files(item.nodeid, getattr(item, "_diag_files", None),
                         os.environ.get(DIAG_DIR_ENV))


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    _after_report(item, outcome.get_result())

