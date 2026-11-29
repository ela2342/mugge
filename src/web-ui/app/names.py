"""Names that end up in filesystem paths (F-596; same class as F-372/F-398).

team-lead (2026-11-29): no new character rule (what the owner may name a
profile is the owner's call). The MAIN fix is containment: a path built
from a name must resolve inside its expected folder (``contained``; the
profile loader does the same check). ``safe_profile_name`` rejects only
what can never be a plain name in one folder: empty, NUL, a "/" and a
leading "." (which also covers ".." and "."). Uppercase, spaces and other
characters stay allowed.
"""

from __future__ import annotations

import os


def safe_profile_name(name: str) -> str:
    """Return ``name`` or raise ValueError (pydantic turns it into a 422)."""
    if not isinstance(name, str) or not name:
        raise ValueError("profile name: empty")
    if "\x00" in name or "/" in name or name.startswith("."):
        raise ValueError("profile name: no '/', no NUL, no leading '.'")
    return name


def contained(base: str, *parts: str) -> str:
    """``base/parts...`` normalised, or ValueError if it leaves ``base``.

    Lexical on purpose (abspath + normpath, no symlink resolution): the
    F-566 merged profile view is made of symlinks into the store and the
    write dirs, which must keep working.
    """
    root = os.path.abspath(base)
    path = os.path.abspath(os.path.join(root, *parts))
    if os.path.commonpath([root, path]) != root or path == root:
        raise ValueError(f"path {os.path.join(*parts)!r} leaves {base}")
    return path
