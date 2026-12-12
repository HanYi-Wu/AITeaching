"""Per-publication attendance signals and private spaced review."""
import json
from contextlib import closing
from datetime import UTC, datetime, timedelta

from solaire.web.platform_db import connect, exam_db
from solaire.web.papers import presence_store
from solaire.web.papers.student_sessions import _student_for_user_in_connection
from solaire.web.papers.exam_timing import _parse_datetime


def heartbeat(root, user, attempt_id):
    if presence_store.enabled():
        with exam_db(root, connect) as db:
            student = _student_for_user_in_connection(db, user)
            allowed = db.execute("""SELECT 1 FROM student_attempts sa JOIN exam_publications ep
                ON sa.publication_id=ep.id WHERE sa.id=? AND sa.student_id=?
                AND sa.status='in_progress' AND ep.status='published'""",
                                 (attempt_id, student["id"])).fetchone()
        if not allowed or presence_store.touch(attempt_id):
            return
    with exam_db(root, connect, write=True) as db:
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
    with exam_db(root, connect) as db:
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
    live = presence_store.latest(r["id"] for r in rows if r["status"] == "in_progress") if presence_store.enabled() else {}
    now = datetime.now(UTC)
    items = []
    for row in rows:
        item = dict(row)
        if item["submitted_at"]:
            item["status"] = "submitted"
        elif item["status"] == "in_progress":
            last = _parse_datetime(item["seen_at"] or item["started_at"])
            newer = (live or {}).get(item["id"])
            if newer and (not last or _parse_datetime(newer) > last):
                last = _parse_datetime(newer)
                item["seen_at"] = newer
            if not last or now - last > timedelta(seconds=75):
                item["status"] = "silent"
        items.append(item)
    return {"items": items, "checked_at": now.isoformat(), "presence_degraded": live is None}


def compare_versions(root, user, paper_id, before, after):
    if user.get("role") != "teacher":
        raise PermissionError("仅任课教师可查看")
    if before == after:
        raise ValueError("请选择不同的发布批次")
    with closing(connect(root)) as db:
        def snapshot(publication_id):
            rows = db.execute("""
                SELECT DISTINCT sa.question_payload_json,sa.answer_key_json FROM student_attempts sa
                JOIN exam_publications ep ON ep.id=sa.publication_id JOIN paper_records pr ON pr.id=ep.paper_id
                WHERE ep.id=? AND ep.paper_id=? AND ep.teacher_id=? AND pr.owner_teacher_id=? LIMIT 2
            """, (publication_id, paper_id, user["id"], user["id"])).fetchall()
            if not rows:
                raise PermissionError("没有可用的试卷快照")
            if len(rows) != 1:
                raise ValueError("该批次包含多种个性化试卷，不能当作统一卷比较。")
            try:
                questions = json.loads(rows[0][0])
                answers = json.loads(rows[0][1] or "{}")
                return {q["question_id"]: {**q, "key": answers.get(q["question_id"]), "position": i}
                        for i, q in enumerate(questions)}
            except (AttributeError, ValueError, KeyError, TypeError) as exc:
                raise ValueError("历史试卷快照不完整") from exc

        old, new = snapshot(before), snapshot(after)
    changes = []
    for key in dict.fromkeys([*old, *new]):
        a, b = old.get(key), new.get(key)
        if a == b:
            continue
        fields = []
        if a and b:
            fields = [label for field, label in (("key","答案"), ("content","题干"), ("options","选项"),
                      ("score_per_item","分值"), ("position","题序"), ("analysis","解析"), ("section_id","小节"))
                      if a.get(field) != b.get(field)]
        changes.append({"question_id": key, "change": "新增" if not a else "移除" if not b else "、".join(fields) or "其他内容",
                        "old": (a or {}).get("score_per_item"), "new": (b or {}).get("score_per_item")})
    return {"before": len(old), "after": len(new), "changes": changes}


_WRONG = """
    FROM student_attempts sa JOIN student_answers a ON a.attempt_id=sa.id
    JOIN exam_publications ep ON ep.id=sa.publication_id
    JOIN paper_records pr ON ep.paper_id=pr.id
    LEFT JOIN student_revision r ON r.answer_id=a.id
    WHERE sa.student_id=? AND sa.grading_completed_at IS NOT NULL AND (sa.submitted_at IS NOT NULL OR sa.status='submitted')
      AND a.is_correct=0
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
