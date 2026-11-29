"""Names that end up in filesystem paths (F-596; same class as F-372/F-398).

A speaker profile name becomes ``<profiles>/<name>.yml``, the generator's
``<output>/<name>/<run>`` and the measurement session's dirs. One check for
every such use: the same character rule as the profile editor
(speaker_routes: a letter or digit first, then letters, digits, ``.``,
``_``, ``-``), matched over the WHOLE string (``fullmatch``: no trailing
newline), at most 64 characters. So no ``/``, no leading ``.`` (no
``..``), no NUL.
"""

from __future__ import annotations

import re

PROFILE_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


def check_profile_name(name: str) -> str:
    """Return ``name`` or raise ValueError (pydantic turns it into a 422)."""
    if not isinstance(name, str) or not PROFILE_NAME_RE.fullmatch(name):
        raise ValueError(
            "profile name: 1-64 characters, a letter or digit first, then "
            "letters, digits, '.', '_' or '-'")
    return name
