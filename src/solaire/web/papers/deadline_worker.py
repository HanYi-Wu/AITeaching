"""Finalize timed papers even when the browser is no longer running."""
import asyncio
import logging
from contextlib import closing
from pathlib import Path

from solaire.web import state
from solaire.web.papers.exam_timing import _time_limit_exceeded
from solaire.web.platform_db import connect, default_platform_root, platform_db_path
from solaire.web.student_service import submit_student_attempt

log = logging.getLogger(__name__)


def seal_due(root: Path, project: Path) -> int:
    if not platform_db_path(root).is_file():
        return 0
    with closing(connect(root)) as db:
        candidates = db.execute("""
            SELECT sa.id, sa.started_at, e.end_at, e.time_limit_minutes, s.user_id
            FROM student_attempts sa JOIN exam_publications e ON e.id=sa.publication_id
            JOIN students s ON s.id=sa.student_id JOIN users u ON s.user_id=u.id
            WHERE sa.status='in_progress' AND e.status='published'
              AND (e.time_limit_minutes>0 OR e.end_at IS NOT NULL)
              AND u.status='active' AND s.status='active'
        """).fetchall()
    count = 0
    for row in candidates:
        try:
            if not _time_limit_exceeded(dict(row)):
                continue
            submit_student_attempt(root, project, attempt_id=row["id"],
                                   user={"id": row["user_id"], "role": "student"}, expired_only=True)
            count += 1
        except Exception:
            log.exception("Unable to seal attempt %s", row["id"])
    return count


async def run_deadlines():
    while True:
        await asyncio.sleep(5)
        try:
            await asyncio.to_thread(seal_due, default_platform_root(), state.get_content_root())
        except Exception:
            log.exception("Deadline scan failed")
