"""Check a private database snapshot and create new, verified rehearsal copies only."""
from contextlib import closing
import hashlib
from pathlib import Path
import sqlite3

from solaire.web.platform_db import SCHEMA_VERSION, init_platform_db, platform_db_path


def _database(path: Path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def _manifest(path: Path):
    # Include BLOBs, timestamps, visibility and ownership, not just aggregate counts.
    result = {}
    with closing(_database(path)) as db, db:
        db.execute("BEGIN")
        if db.execute("PRAGMA quick_check").fetchone() != ("ok",) or db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("副本数据库完整性或外键检查失败")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"):
            if name == "attempt_draft_heads":
                continue
            identifier = '"' + name.replace('"', '""') + '"'
            digest = hashlib.sha256()
            count = 0
            for row in db.execute(f"SELECT * FROM {identifier} ORDER BY rowid"):
                for value in row:
                    raw = value if isinstance(value, bytes) else repr(value).encode()
                    digest.update(type(value).__name__.encode() + len(raw).to_bytes(8, "big"))
                    digest.update(raw)
                count += 1
            result[name] = (count, digest.digest())
    return version, result


def _copy(source, target):
    target.parent.mkdir(parents=True, exist_ok=False)
    with closing(_database(source)) as src, closing(sqlite3.connect(target)) as dst:
        src.backup(dst)
    target.chmod(0o600)


def verify_roundtrip(snapshot: Path, scratch: Path):
    """Only accepts an offline copy. Never points the migration at the live database."""
    original, manifest = _manifest(snapshot)
    if original not in (21, 22) or SCHEMA_VERSION != 22:
        raise ValueError("此演练仅支持数据库版本 21、22")
    upgraded_root = scratch / "upgrade"
    upgraded = platform_db_path(upgraded_root)
    _copy(snapshot, upgraded)
    init_platform_db(upgraded_root)
    if _manifest(upgraded) != (22, manifest):
        raise ValueError("升级副本的业务数据校验未通过")
    rollback = platform_db_path(scratch / "rollback")
    _copy(upgraded, rollback)
    # Strip only v22 metadata in the isolated rollback copy. Keep post-upgrade answers.
    with closing(sqlite3.connect(rollback)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DROP TABLE attempt_draft_heads")
        db.execute("PRAGMA user_version=21")
    if _manifest(rollback) != (21, manifest):
        raise ValueError("回退副本的业务数据校验未通过")
    return {"source_schema": original, "checked_tables": len(manifest), "rollback_schema": 21}
