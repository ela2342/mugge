#!/usr/bin/env python3
"""Declarative Mixxx settings for the Pi 5 DJ autostart (US-183).

Two subcommands, stdlib only:

  build-db --schema <res/schema.xml> --music-dir <dir> --out <mixxxdb.sqlite>
      Runs at Nix build time. Replays Mixxx's own schema revisions 1..N on an
      empty SQLite file, in the same way SchemaManager::upgradeToSchemaVersion
      does, and adds one row to `directories`. Without a library directory,
      Mixxx opens a "Choose music library directory" file dialog at every
      start (CoreServices: loadRootDirs() empty).

  install --home <~/.mixxx> --soundconfig <xml> --managed-cfg <cfg> --db <sqlite>
      Runs at every boot before Mixxx (the mixxx-preseed user unit).
      - soundconfig.xml is REPLACED. The repo file is the only source.
      - mixxx.cfg: the managed keys are set and every other key is kept
        (Mixxx rewrites this file on exit with the user's preferences).
      - mixxxdb.sqlite is copied ONLY IF ABSENT, so the user's library is
        never overwritten.
"""

import argparse
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import xml.etree.ElementTree as ET


# ---------------------------------------------------------------------------
# build-db
# ---------------------------------------------------------------------------

def replay_schema(db, schema_path):
    """Apply every revision in schema.xml, oldest first. Returns the last version."""
    root = ET.parse(schema_path).getroot()
    revs = {int(r.get("version")): r for r in root.findall("revision")}
    versions = sorted(revs)
    if not versions or versions != list(range(1, versions[-1] + 1)):
        raise ValueError(f"schema revisions are not 1..N: {versions[:3]}...")
    cur = db.cursor()
    for v in versions:
        r = revs[v]
        sql = (r.find("sql").text or "") if r.find("sql") is not None else ""
        min_compat = r.get("min_compatible") or str(v)
        cur.execute("BEGIN")
        for stmt in sql.split(";"):
            stmt = stmt.strip()
            if not stmt:
                continue
            try:
                cur.execute(stmt)
            except sqlite3.OperationalError as e:
                # Mixxx tolerates re-adding a column that an earlier revision
                # already created (SchemaManager does the same).
                if "duplicate column name" in str(e):
                    continue
                cur.execute("ROLLBACK")
                raise ValueError(f"schema revision {v} failed: {e}: {stmt[:80]}") from e
        for key, val in (("mixxx.schema.version", v),
                         ("mixxx.schema.last_used_version", v),
                         ("mixxx.schema.min_compatible_version", min_compat)):
            cur.execute("INSERT OR REPLACE INTO settings (name, value) VALUES (?, ?)", (key, str(val)))
        cur.execute("COMMIT")
    return versions[-1]


def build_db(schema, music_dir, out):
    if os.path.exists(out):
        raise FileExistsError(out)
    db = sqlite3.connect(out, isolation_level=None)
    try:
        version = replay_schema(db, schema)
        db.execute("INSERT INTO directories (directory) VALUES (?)", (music_dir,))
        rows = db.execute("SELECT directory FROM directories").fetchall()
        if rows != [(music_dir,)]:
            raise ValueError(f"directories read-back: {rows}")
    finally:
        db.close()
    for ext in ("-journal", "-wal", "-shm"):
        if os.path.exists(out + ext):
            raise ValueError(f"leftover {out + ext}")
    return version


# ---------------------------------------------------------------------------
# mixxx.cfg merge
# ---------------------------------------------------------------------------
# Mixxx's ConfigObject format: "[Group]" lines, then "key value" lines (the
# value is the rest of the line). Blank lines separate groups.

def parse_cfg(text):
    """[(group, [(key, value)])] in file order. Lines before any group are dropped."""
    groups, cur = [], None
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("[") and s.endswith("]"):
            cur = (s, [])
            groups.append(cur)
        elif cur is not None:
            key, _, value = s.partition(" ")
            cur[1].append((key, value))
    return groups


def render_cfg(groups):
    out = []
    for g, items in groups:
        out.append("")
        out.append(g)
        out.extend(f"{k} {v}" for k, v in items)
    return "\n".join(out) + "\n"


def merge_cfg(current, managed):
    """Set every managed (group, key) to its value; keep all other keys and their order."""
    groups = parse_cfg(current)
    for mg, mitems in parse_cfg(managed):
        target = next((g for g in groups if g[0] == mg), None)
        if target is None:
            target = (mg, [])
            groups.append(target)
        for mk, mv in mitems:
            for i, (k, _) in enumerate(target[1]):
                if k == mk:
                    target[1][i] = (mk, mv)
                    break
            else:
                target[1].append((mk, mv))
    return render_cfg(groups)


def atomic_write(path, data, mode=0o644):
    d = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".preseed-")
    try:
        with os.fdopen(fd, "w", newline="\n") as f:
            f.write(data)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def version_tuple(v):
    """'2.5.6' / '2.7.0-alpha' -> (2, 5, 6) / (2, 7, 0); None if it does not start with a number."""
    m = re.match(r"\s*(\d+)(?:\.(\d+))?(?:\.(\d+))?", v or "")
    return tuple(int(x or 0) for x in m.groups()) if m else None


def cfg_value(groups, group, key):
    for g, items in groups:
        if g == group:
            for k, v in items:
                if k == key:
                    return v
    return None


REPAIR_GROUP, REPAIR_KEY = "[TrackCollection]", "RepairDatabaseOnNextRestart"


def repair_flag(current, managed):
    """Architect a222e188: the managed Version skips Mixxx's 2.5->2.6 config upgrade, which also
    schedules a one-off DB repair (mixxx PR 16578). Do that part once: when the EXISTING cfg is older
    than 2.6.0 and the managed Version is 2.6.0 or newer. Read before the managed Version is written."""
    old = version_tuple(cfg_value(parse_cfg(current), "[Config]", "Version"))
    new = version_tuple(cfg_value(parse_cfg(managed), "[Config]", "Version"))
    if old is None or new is None:   # fresh cfg (first run, seeded DB) or no managed Version
        return ""
    if old < (2, 6, 0) <= new:
        return f"{REPAIR_GROUP}\n{REPAIR_KEY} 1\n"
    return ""


def install(home, soundconfig, managed_cfg, db):
    os.makedirs(home, exist_ok=True)
    with open(soundconfig) as f:
        atomic_write(os.path.join(home, "soundconfig.xml"), f.read())
    cfg_path = os.path.join(home, "mixxx.cfg")
    current = open(cfg_path).read() if os.path.exists(cfg_path) else ""
    with open(managed_cfg) as f:
        managed = f.read()
    repair = repair_flag(current, managed)
    merged = merge_cfg(current, managed)
    if repair:
        merged = merge_cfg(merged, repair)
        print("mixxx-preseed: old config < 2.6.0: set [TrackCollection] RepairDatabaseOnNextRestart 1 (once)")
    atomic_write(cfg_path, merged)
    db_path = os.path.join(home, "mixxxdb.sqlite")
    if not os.path.exists(db_path):
        shutil.copyfile(db, db_path)
        os.chmod(db_path, 0o644)
        print(f"mixxx-preseed: seeded {db_path}")
    else:
        print(f"mixxx-preseed: kept existing {db_path}")
    print(f"mixxx-preseed: wrote soundconfig.xml, merged managed keys into {cfg_path}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build-db")
    b.add_argument("--schema", required=True)
    b.add_argument("--music-dir", required=True)
    b.add_argument("--out", required=True)
    i = sub.add_parser("install")
    i.add_argument("--home", required=True)
    i.add_argument("--soundconfig", required=True)
    i.add_argument("--managed-cfg", required=True)
    i.add_argument("--db", required=True)
    a = ap.parse_args(argv)
    if a.cmd == "build-db":
        v = build_db(a.schema, a.music_dir, a.out)
        print(f"mixxx-preseed: schema version {v}, directory {a.music_dir}")
    else:
        install(a.home, a.soundconfig, a.managed_cfg, a.db)
    return 0


if __name__ == "__main__":
    sys.exit(main())
