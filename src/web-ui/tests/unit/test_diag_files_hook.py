"""F-639: the diag_files fixture + makereport hook (tests/conftest.py).

On a FAILED phase with E2E_DIAG_DIR set, the files a test listed are copied
into E2E_DIAG_DIR/<test id>/ (the F-629 CI artifact); otherwise nothing
happens, and a diagnostics problem never changes the test outcome.
"""

import importlib.util
import os
import types
from pathlib import Path

# The ROOT conftest by path (a bare "import conftest" could resolve to
# tests/unit/conftest.py); its fixture is in scope for this module anyway.
_spec = importlib.util.spec_from_file_location(
    "web_ui_tests_root_conftest", Path(__file__).resolve().parents[1] / "conftest.py")
root = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(root)


def _item(nodeid, files):
    return types.SimpleNamespace(nodeid=nodeid, _diag_files=files)


def _rep(failed):
    return types.SimpleNamespace(failed=failed)


def test_failed_test_copies_its_files(tmp_path, monkeypatch):
    diag = tmp_path / "diag"
    cap = tmp_path / "capture.wav"
    cap.write_bytes(b"RIFF....")
    rec = tmp_path / "limiter.json"
    rec.write_text("{}")
    monkeypatch.setenv(root.DIAG_DIR_ENV, str(diag))
    nodeid = "tests/x/test_a.py::test_b[open]"
    root._after_report(_item(nodeid, [str(cap), str(rec), str(tmp_path / "missing")]),
                       _rep(failed=True))
    out = diag / "tests_x_test_a.py__test_b_open_"
    assert sorted(p.name for p in out.iterdir()) == ["capture.wav", "limiter.json"]
    assert (out / "capture.wav").read_bytes() == b"RIFF...."


def test_passed_test_copies_nothing(tmp_path, monkeypatch):
    diag = tmp_path / "diag"
    f = tmp_path / "a.txt"
    f.write_text("x")
    monkeypatch.setenv(root.DIAG_DIR_ENV, str(diag))
    root._after_report(_item("t::ok", [str(f)]), _rep(failed=False))
    assert not diag.exists()


def test_no_env_is_a_no_op(tmp_path, monkeypatch):
    f = tmp_path / "a.txt"
    f.write_text("x")
    monkeypatch.delenv(root.DIAG_DIR_ENV, raising=False)
    assert root._copy_diag_files("t::x", [str(f)], os.environ.get(root.DIAG_DIR_ENV)) == []
    root._after_report(_item("t::x", [str(f)]), _rep(failed=True))   # no error


def test_item_without_the_fixture_is_ignored(tmp_path, monkeypatch):
    monkeypatch.setenv(root.DIAG_DIR_ENV, str(tmp_path / "diag"))
    root._after_report(types.SimpleNamespace(nodeid="t::y"), _rep(failed=True))
    assert not (tmp_path / "diag").exists()


def test_the_fixture_registers_its_list(diag_files, request):
    diag_files.append("/tmp/whatever")
    assert request.node._diag_files is diag_files
