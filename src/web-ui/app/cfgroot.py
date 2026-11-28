"""Merged config root for the shipped + user speaker/hardware data (F-566).

Architect b8fba3d3 C1-C5, C7 (C6 dropped: the editor keeps its existing
behaviour, owner decision pending).

The web UI and its consumers (thermal ceilings via ``parents[1]``, the PW
config generator, measurement) need ONE directory laid out like the repo:
``<root>/configs/{speakers,hardware}/...``. The shipped data is read-only in
the Nix store; the editor's writes go to ``/var/lib/mugge/{speakers,hardware}``.
This module builds the merged view:

    $MUGGE_CFGROOT                -> symlink to cfgroot.<n> (swapped atomically)
    cfgroot.<n>/configs/<kind>/<rel> -> symlink to the user file if one
                                        exists under that name, else to the
                                        shipped file

Rules:
- C2: build into a new sibling dir, then swap ONE symlink with rename(2);
  readers see the old or the new view, never a partial one. The previous
  view is kept until the NEXT rebuild (a reader that resolved the old link
  just before the swap still finds its files); older views are removed.
- C3: ``build()`` is the only builder; the unit's ExecStartPre and the
  after-write rebuild both call it.
- C4: fail closed. Any error removes the half-built dir and raises; the old
  view stays. An empty view is never published (the shipped tree must have
  files).
- C5: from the write dirs only regular files (no symlinks), only .yml/.yaml,
  only at the top level or one level down in a directory name the shipped
  tree also has. Everything else is skipped and logged.

Environment (set by nix/nixos/services/web-ui.nix):
    MUGGE_CFGROOT                 the view symlink path (in the unit's RuntimeDirectory)
    MUGGE_SPEAKERS_SHIPPED_DIR    store path of configs/speakers
    MUGGE_HARDWARE_SHIPPED_DIR    store path of configs/hardware
    MUGGE_SPEAKERS_WRITE_DIR      /var/lib/mugge/speakers
    MUGGE_HARDWARE_WRITE_DIR      /var/lib/mugge/hardware
"""

from __future__ import annotations

import logging
import os
import pathlib
import shutil
import sys
import time

log = logging.getLogger(__name__)

KINDS = ("speakers", "hardware")
SUFFIXES = (".yml", ".yaml")


class CfgrootError(RuntimeError):
    """The view could not be built; the old one (if any) stays."""


def _shipped_files(shipped: pathlib.Path) -> dict[str, pathlib.Path]:
    files = {}
    for p in sorted(shipped.rglob("*")):
        if p.suffix in SUFFIXES and p.is_file():
            files[p.relative_to(shipped).as_posix()] = p
    return files


def _user_files(write: pathlib.Path, shipped_dirs: set[str]) -> dict[str, pathlib.Path]:
    """C5: regular .yml/.yaml files, top level or one known subdir deep."""
    files: dict[str, pathlib.Path] = {}
    if not write.is_dir():
        return files
    for entry in sorted(write.iterdir()):
        if entry.is_symlink():
            log.warning("cfgroot: skipping symlink %s", entry)
            continue
        if entry.is_file():
            if entry.suffix in SUFFIXES:
                files[entry.name] = entry
            else:
                log.warning("cfgroot: skipping non-YAML file %s", entry)
            continue
        if entry.is_dir():
            if entry.name not in shipped_dirs:
                log.warning("cfgroot: skipping unknown directory %s", entry)
                continue
            for f in sorted(entry.iterdir()):
                if f.is_symlink() or not f.is_file() or f.suffix not in SUFFIXES:
                    log.warning("cfgroot: skipping %s", f)
                    continue
                files[f"{entry.name}/{f.name}"] = f
    return files


def build(root: pathlib.Path, shipped: dict[str, pathlib.Path],
          write: dict[str, pathlib.Path]) -> pathlib.Path:
    """Build a new view and swap ``root`` to it. Returns the new view dir.

    ``shipped`` / ``write`` map each kind ("speakers", "hardware") to its dir.
    """
    root = pathlib.Path(root)
    parent = root.parent
    parent.mkdir(parents=True, exist_ok=True)
    new = parent / f"{root.name}.{time.time_ns()}.{os.getpid()}"
    try:
        new.mkdir()
        for kind in KINDS:
            sdir = pathlib.Path(shipped[kind])
            sfiles = _shipped_files(sdir) if sdir.is_dir() else {}
            if not sfiles:
                raise CfgrootError(f"shipped {kind} dir {sdir} has no YAML files")
            sdirs = {rel.split("/", 1)[0] for rel in sfiles if "/" in rel}
            ufiles = _user_files(pathlib.Path(write[kind]), sdirs)
            view = new / "configs" / kind
            for rel, src in {**sfiles, **ufiles}.items():
                dst = view / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                os.symlink(src, dst)
        tmp = parent / f".{root.name}.swap.{os.getpid()}"
        if tmp.is_symlink() or tmp.exists():
            tmp.unlink()
        os.symlink(new.name, tmp)
        old = os.readlink(root) if root.is_symlink() else None
        os.replace(tmp, root)  # rename(2): the atomic swap
    except Exception as exc:
        shutil.rmtree(new, ignore_errors=True)
        if isinstance(exc, CfgrootError):
            raise
        raise CfgrootError(f"cfgroot build failed: {exc}") from exc
    keep = {new.name, old}
    for p in parent.iterdir():
        if p.name.startswith(f"{root.name}.") and p.is_dir() and not p.is_symlink() and p.name not in keep:
            shutil.rmtree(p, ignore_errors=True)
    log.info("cfgroot: %s -> %s", root, new.name)
    return new


def _env_dirs() -> tuple[pathlib.Path, dict, dict]:
    env = os.environ
    root = pathlib.Path(env["MUGGE_CFGROOT"])
    shipped = {"speakers": env["MUGGE_SPEAKERS_SHIPPED_DIR"],
               "hardware": env["MUGGE_HARDWARE_SHIPPED_DIR"]}
    write = {"speakers": env["MUGGE_SPEAKERS_WRITE_DIR"],
             "hardware": env["MUGGE_HARDWARE_WRITE_DIR"]}
    return root, shipped, write


def enabled() -> bool:
    """True when the unit runs with a merged view (on the Pi)."""
    return bool(os.environ.get("MUGGE_CFGROOT"))


def write_dir(kind: str) -> pathlib.Path | None:
    """The dir the editor writes ``kind`` files to, or None (dev/repo mode)."""
    if not enabled():
        return None
    v = os.environ.get(f"MUGGE_{kind.upper()}_WRITE_DIR")
    return pathlib.Path(v) if v else None


def rebuild_from_env() -> None:
    """Rebuild the view from the environment (after an editor write)."""
    root, shipped, write = _env_dirs()
    build(root, shipped, write)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        rebuild_from_env()
    except (CfgrootError, KeyError) as exc:
        print(f"cfgroot: FAILED: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
