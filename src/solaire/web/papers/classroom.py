"""Per-publication attendance signals and private spaced review."""
import json
from contextlib import closing
from datetime import UTC, datetime, timedelta

from solaire.web.platform_db import connect
from solaire.web.papers.student_sessions import _student_for_user_in_connection
from solaire.web.papers.exam_timing import _parse_datetime


def heartbeat(root, user, attempt_id):
    with closing(connect(root)) as db, db:
        student = _student_for_user_in_connection(db, user)
        db.execute("""
            INSERT INTO exam_presence(attempt_id,seen_at)
            SELECT sa.id, datetime('now') FROM student_attempts sa
            JOIN exam_publications ep ON sa.publication_id=ep.id
            WHERE sa.id=? AND sa.student_id=? AND sa.status='in_progress' AND ep.status='published'
            ON CONFLICT(attempt_id) DO UPDATE SET seen_at=excluded.seen_at
        """, (attempt_id, student["id"]))


def monitor(root, user, publication_id):
    if user.get("role") != "teacher":
        raise PermissionError("仅任课教师可查看")
    with closing(connect(root)) as db:
        publication = db.execute("""
            SELECT ep.id FROM exam_publications ep JOIN paper_records pr ON ep.paper_id=pr.id
            WHERE ep.id=? AND ep.teacher_id=? AND pr.owner_teacher_id=? AND ep.status!='revoked'
        """, (publication_id, user["id"], user["id"])).fetchone()
        if not publication:
            raise PermissionError("没有该发布记录的查看权限")
        rows = db.execute("""
            SELECT s.display_name, s.student_no, sa.id, sa.status, sa.started_at, sa.submitted_at, p.seen_at,
                (SELECT count(*) FROM student_answers a WHERE a.attempt_id=sa.id) AS saved,
                (SELECT count(*) FROM proctor_events pe WHERE pe.attempt_id=sa.id AND event_type='visibility_hidden') AS switches,
                (SELECT count(*) FROM student_review_signals r WHERE r.attempt_id=sa.id) AS signals
            FROM student_attempts sa JOIN students s ON s.id=sa.student_id
            LEFT JOIN exam_presence p ON p.attempt_id=sa.id
            WHERE sa.publication_id=? ORDER BY s.student_no
        """, (publication_id,)).fetchall()
    now = datetime.now(UTC)
    items = []
    for row in rows:
        item = dict(row)
        if item["submitted_at"]:
            item["status"] = "submitted"
        elif item["status"] == "in_progress":
            last = _parse_datetime(item["seen_at"] or item["started_at"])
            if not last or now - last > timedelta(seconds=75):
                item["status"] = "silent"
        items.append(item)
    return {"items": items, "checked_at": now.isoformat()}


_WRONG = """
    FROM student_attempts sa JOIN student_answers a ON a.attempt_id=sa.id
    JOIN exam_publications ep ON ep.id=sa.publication_id
    JOIN paper_records pr ON ep.paper_id=pr.id
    LEFT JOIN student_revision r ON r.answer_id=a.id
    WHERE sa.student_id=? AND sa.grading_completed_at IS NOT NULL AND sa.submitted_at IS NOT NULL
      AND a.is_correct=0 AND ep.status!='revoked'
"""


def mistakes(root, user):
    with closing(connect(root)) as db:
        student = _student_for_user_in_connection(db, user)
        rows = db.execute("""
            SELECT a.id, a.question_id, sa.id AS attempt_id, ep.title, COALESCE(ep.subject,pr.subject) AS subject,
                   sa.submitted_at, r.due_at, COALESCE(r.stage,0) AS stage, ep.recipient_scope,
                   COUNT(*) OVER (PARTITION BY pr.owner_teacher_id,a.question_id) AS frequency
        """ + _WRONG + " ORDER BY r.due_at IS NOT NULL, r.due_at, sa.submitted_at DESC, a.id",
                          (student["id"],)).fetchall()
        tags = {}
        for row in db.execute("SELECT DISTINCT sa.id, sa.question_payload_json " + _WRONG, (student["id"],)):
            try:
                questions = json.loads(row["question_payload_json"] or "[]")
                for q in questions:
                    tags[row["id"], q["question_id"]] = q.get("tags") or []
            except (ValueError, TypeError, KeyError):
                continue
        return [dict(row, tags=tags.get((row["attempt_id"], row["question_id"]), [])) for row in rows]


def revise(root, user, answer_id, understood):
    with closing(connect(root)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        student = _student_for_user_in_connection(db, user)
        row = db.execute("SELECT r.stage, r.due_at " + _WRONG + " AND a.id=?", (student["id"], answer_id)).fetchone()
        if not row:
            raise PermissionError("错题不可用")
        now = datetime.now(UTC)
        if understood and row["due_at"] and _parse_datetime(row["due_at"]) > now:
            return dict(row)
        stage = min(5, (row["stage"] or 0) + 1) if understood else 0
        due = now + (timedelta(days=[0, 1, 3, 7, 14, 30][stage]) if stage else timedelta(minutes=10))
        db.execute("INSERT OR REPLACE INTO student_revision(answer_id,stage,due_at) VALUES (?,?,?)",
                   (answer_id, stage, due.isoformat()))
        return {"stage": stage, "due_at": due.isoformat()}
