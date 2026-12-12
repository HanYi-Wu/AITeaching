"""Optional MySQL presence only. No grades, authentication or answers leave the platform DB."""
import hashlib
import logging
import os
import time
from contextlib import closing
from pathlib import Path

_retry_at = 0.0
_cleanup_at = 0.0


def enabled():
    return os.getenv("EH_PRESENCE_STORE") == "mysql"


def _connect():
    import pymysql

    return pymysql.connect(host="mysql", user="presence", database="originreach",
                           password=Path("/run/secrets/presence_password").read_text(encoding="utf8").strip(),
                           autocommit=True, connect_timeout=1, read_timeout=1, write_timeout=1)


def _run(operation):
    global _retry_at
    if time.monotonic() < _retry_at:
        return None
    try:
        with closing(_connect()) as db, db.cursor() as cursor:
            return operation(cursor)
    except Exception as exc:
        # A failed telemetry store cannot be allowed to stop exams.
        if time.monotonic() >= _retry_at:
            _retry_at = time.monotonic() + 30
            logging.getLogger(__name__).warning("Presence unavailable (%s), using local DB", type(exc).__name__)
        return None


def _key(attempt_id):
    return hashlib.sha256(attempt_id.encode()).hexdigest()


def touch(attempt_id):
    def write(cursor):
        global _cleanup_at
        cursor.execute("""INSERT INTO presence(attempt_hash,seen_at) VALUES (%s,UTC_TIMESTAMP(6))
                       ON DUPLICATE KEY UPDATE seen_at=UTC_TIMESTAMP(6)""", (_key(attempt_id),))
        if time.monotonic() >= _cleanup_at:
            cursor.execute("DELETE FROM presence WHERE seen_at < UTC_TIMESTAMP() - INTERVAL 1 DAY LIMIT 1000")
            _cleanup_at = time.monotonic() + 3600
        return True
    return _run(write)


def latest(attempt_ids):
    mapping = {_key(attempt): attempt for attempt in attempt_ids}
    if not mapping:
        return {}

    def read(cursor):
        placeholders = ",".join(["%s"] * len(mapping))
        cursor.execute(f"SELECT attempt_hash,seen_at FROM presence WHERE attempt_hash IN ({placeholders})",
                       tuple(mapping))
        return {mapping[key]: seen.isoformat() + "Z" for key, seen in cursor.fetchall()}
    return _run(read)
