"""F-566 merged config root (Architect b8fba3d3 C2-C5, C7)."""

import os
import sys
import pathlib
import threading
import time

import pytest

from app import cfgroot


def _tree(base: pathlib.Path, files: dict) -> pathlib.Path:
    for rel, text in files.items():
        p = base / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    return base


@pytest.fixture
def dirs(tmp_path):
    shipped = {
        "speakers": _tree(tmp_path / "ship-speakers", {"profiles/p.yml": "shipped-p", "identities/i.yml": "shipped-i"}),
        "hardware": _tree(tmp_path / "ship-hardware", {"amplifiers/a.yml": "shipped-a", "amp-x.yml": "shipped-x"}),
    }
    write = {"speakers": tmp_path / "w-speakers", "hardware": tmp_path / "w-hardware"}
    root = tmp_path / "run" / "cfgroot"
    return root, shipped, write


def read(root, kind, rel):
    return (root / "configs" / kind / rel).read_text()


def test_read_falls_back_to_shipped(dirs):
    root, shipped, write = dirs
    cfgroot.build(root, shipped, write)
    assert read(root, "speakers", "profiles/p.yml") == "shipped-p"
    assert read(root, "hardware", "amp-x.yml") == "shipped-x"
    # parents[1] of the speakers dir is the view root (thermal_ceiling, F-566)
    assert (root / "configs" / "speakers").parents[1] == root


def test_user_file_shadows_and_new_names_appear(dirs):
    root, shipped, write = dirs
    _tree(write["speakers"], {"profiles/p.yml": "user-p", "profiles/new.yml": "user-new"})
    cfgroot.build(root, shipped, write)
    assert read(root, "speakers", "profiles/p.yml") == "user-p"
    assert read(root, "speakers", "profiles/new.yml") == "user-new"
    assert read(root, "speakers", "identities/i.yml") == "shipped-i"


def test_write_dir_hygiene(dirs, tmp_path):
    root, shipped, write = dirs
    _tree(write["speakers"], {"profiles/ok.yml": "ok", "profiles/notes.txt": "x", "evil/x.yml": "x"})
    (write["speakers"] / "profiles" / "link.yml").symlink_to(tmp_path / "ship-speakers" / "profiles" / "p.yml")
    cfgroot.build(root, shipped, write)
    v = root / "configs" / "speakers"
    assert (v / "profiles" / "ok.yml").exists()
    assert not (v / "profiles" / "notes.txt").exists()
    assert not (v / "profiles" / "link.yml").exists(), "C5: symlinks in the write dir are skipped"
    assert not (v / "evil").exists(), "C5: unknown subdirectories are skipped"


def test_swap_is_atomic_and_old_view_removed(dirs):
    root, shipped, write = dirs
    first = cfgroot.build(root, shipped, write)
    second = cfgroot.build(root, shipped, write)
    assert os.readlink(root) == second.name
    assert first.exists(), "the previous view stays until the next rebuild"
    third = cfgroot.build(root, shipped, write)
    assert not first.exists() and second.exists() and os.readlink(root) == third.name
    # a reader resolving during repeated rebuilds always sees a complete view
    stop = threading.Event(); seen = []
    def reader():
        while not stop.is_set():
            try:
                seen.append(read(root, "speakers", "profiles/p.yml"))
            except OSError as exc:
                seen.append(repr(exc))
    t = threading.Thread(target=reader); t.start()
    # rebuilds come after editor saves, far apart; a view is only removed two
    # rebuilds later, so a reader that resolved it is long done
    for _ in range(20):
        cfgroot.build(root, shipped, write)
        time.sleep(0.02)
    stop.set(); t.join()
    if sys.platform == "darwin":
        # macOS returns EINVAL for a path lookup that races rename(2) of a
        # symlink, even with no directory removed (checked with a bare
        # two-symlink loop). Linux, the Pi, resolves it atomically.
        seen = [x for x in seen if "Errno 22" not in x and "(22," not in x]
    assert seen and all(s == "shipped-p" for s in seen), "never missing, never partial"


def test_fail_closed_keeps_old_view(dirs, monkeypatch):
    root, shipped, write = dirs
    good = cfgroot.build(root, shipped, write)
    monkeypatch.setattr(cfgroot.os, "symlink", lambda *a, **k: (_ for _ in ()).throw(OSError("boom")))
    with pytest.raises(cfgroot.CfgrootError):
        cfgroot.build(root, shipped, write)
    monkeypatch.undo()
    assert os.readlink(root) == good.name
    assert read(root, "speakers", "profiles/p.yml") == "shipped-p"
    leftovers = [p for p in root.parent.iterdir() if p.name.startswith("cfgroot.") and p != good]
    assert leftovers == [], "the half-built view is removed"


def test_empty_shipped_tree_is_refused(dirs, tmp_path):
    root, shipped, write = dirs
    shipped = dict(shipped, hardware=tmp_path / "empty")
    (tmp_path / "empty").mkdir()
    with pytest.raises(cfgroot.CfgrootError):
        cfgroot.build(root, shipped, write)
    assert not root.exists(), "C4: an empty view is never published"


def test_editor_write_and_delete_go_to_the_write_dir(dirs, monkeypatch):
    """F-566: speaker_routes writes/deletes in the write dir and rebuilds the view."""
    root, shipped, write = dirs
    monkeypatch.setenv("MUGGE_CFGROOT", str(root))
    monkeypatch.setenv("MUGGE_SPEAKERS_SHIPPED_DIR", str(shipped["speakers"]))
    monkeypatch.setenv("MUGGE_HARDWARE_SHIPPED_DIR", str(shipped["hardware"]))
    monkeypatch.setenv("MUGGE_SPEAKERS_WRITE_DIR", str(write["speakers"]))
    monkeypatch.setenv("MUGGE_HARDWARE_WRITE_DIR", str(write["hardware"]))
    cfgroot.rebuild_from_env()
    from app import hardware_routes, speaker_routes
    p = speaker_routes._write_yaml("profiles", "mine", {"name": "Mine"})
    assert p == write["speakers"] / "profiles" / "mine.yml" and p.is_file()
    assert "Mine" in read(root, "speakers", "profiles/mine.yml")
    # an edit of a shipped name lands in the write dir and shadows it
    speaker_routes._write_yaml("profiles", "p", {"name": "Edited"})
    assert "Edited" in read(root, "speakers", "profiles/p.yml")
    assert (shipped["speakers"] / "profiles" / "p.yml").read_text() == "shipped-p"
    # deleting the user copy brings the shipped file back; a shipped-only file can't be deleted
    assert speaker_routes._delete_yaml("profiles", "p") is True
    assert read(root, "speakers", "profiles/p.yml") == "shipped-p"
    assert speaker_routes._delete_yaml("profiles", "p") is False
    assert speaker_routes._delete_yaml("profiles", "mine") is True
    assert not (root / "configs" / "speakers" / "profiles" / "mine.yml").exists()
    # hardware the same way
    hp = hardware_routes._write_yaml("amplifiers", "new-amp", {"name": "N"})
    assert hp == write["hardware"] / "amplifiers" / "new-amp.yml"
    assert "N" in read(root, "hardware", "amplifiers/new-amp.yml")
