"""Student-side online exam services."""

from __future__ import annotations

from contextlib import closing
import json
import re
import sqlite3
from itertools import chain
from datetime import UTC, datetime
from pathlib import Path
from collections.abc import Sequence
from typing import Any

from solaire.web.auth_service import utc_now
from solaire.web.papers.scoring import (
    normalise_answer as _normalise_answer, question_score_map, rounded_total,
    score_objective_answer,
)
from solaire.web.papers.answer_batches import (
    MAX_ANSWERS_PER_REQUEST, MAX_ANSWER_TEXT_LENGTH, MAX_IMAGES_PER_ANSWER,
    MAX_IMAGE_DATA_URL_LENGTH, MAX_ANSWER_BATCH_BYTES,
    save_student_answers, _prepare_answer_mutations, _validate_answer_batch, _apply_delta,
)
from solaire.web.papers.exam_timing import (
    _parse_datetime, _publication_availability, _publication_datetime,
    _time_limit_exceeded, _remaining_seconds, _ensure_attempt_can_collect,
    _ensure_attempt_can_submit, attempt_deadline,
)
from solaire.web.papers.student_sessions import (
    _new_id, _student_for_user, _student_for_user_in_connection, _student_and_attempt_for_user, _score_percent, _saved_answer_payloads,
    _ensure_assigned_attempt, _attempt_for_student, _attempt_for_student_in_connection,
    _attempt_payload, list_student_papers, start_student_publication,
)
from solaire.web.papers.frozen_question_reads import FrozenQuestionReadContext
from solaire.web.papers.snapshots import (
    _normalize_exam_question_refs, _load_exam_question_payloads,
    _is_placeholder_question, _load_attempt_question_payloads, public_snapshot_identity,
)
from solaire.web.platform_db import commit_exam, connect, init_platform_db, row_to_dict
from solaire.common.answer_logic import PREFIX as ANSWER_LOGIC_PREFIX, matches as matches_answer_logic, decode as decode_answer_logic, valid_choice_key


PROCTOR_EVENT_TYPES = {
    "visibility_hidden",
    "window_blur",
    "fullscreen_exit",
    "copy",
    "paste",
    "context_menu",
}
MAX_PROCTOR_EVENTS_PER_ATTEMPT = 1_000
MAX_PROCTOR_EVENTS_PER_MINUTE = 120


def _record_answer_rhythm(root: Path, attempt_id: str, student_id: str, payload: dict) -> dict:
    if set(payload) != {"idle_seconds", "burst_seconds", "changed_questions", "context_signal"}:
        raise ValueError("Invalid answer rhythm payload")
    for key, low, high in (("idle_seconds", 45, 600), ("burst_seconds", 0, 12), ("changed_questions", 3, 12)):
        if type(payload[key]) is not int or not low <= payload[key] <= high:
            raise ValueError("Answer rhythm measurements are out of range")
    if payload["context_signal"] not in ("none", "visibility", "paste"):
        raise ValueError("Unsupported answer rhythm context")
    with closing(connect(root)) as con, con:
        con.execute("BEGIN IMMEDIATE")
        attempt = _attempt_for_student_in_connection(con, attempt_id, student_id)
        if attempt.get("status") != "in_progress":
            raise ValueError("Review signals require an in-progress attempt")
        count, recent = con.execute(
            "SELECT COUNT(*), MAX(datetime(occurred_at) >= datetime('now','-30 seconds')) "
            "FROM student_review_signals WHERE attempt_id = ?", (attempt_id,),
        ).fetchone()
        if count >= 30 or recent:
            return {"recorded": False}
        context_signal = payload["context_signal"]
        if context_signal != "none":
            event_type, window = ("paste", "-35 seconds") if context_signal == "paste" else ("visibility_hidden", "-11 minutes")
            corroborated = con.execute(
                "SELECT 1 FROM proctor_events WHERE attempt_id = ? AND event_type = ? "
                "AND datetime(occurred_at) >= datetime('now', ?) LIMIT 1", (attempt_id, event_type, window),
            ).fetchone()
            if not corroborated:
                context_signal = "none"
        identity, now = _new_id(), utc_now()
        con.execute(
            "INSERT INTO student_review_signals VALUES (?, ?, ?, ?, ?, ?, ?)",
            (identity, attempt_id, now, payload["idle_seconds"], payload["burst_seconds"],
             payload["changed_questions"], context_signal),
        )
    return {"recorded": True, "id": identity, "occurred_at": now}





def ensure_student_resource_access(root: Path, project_root: Path, user: dict[str, Any], target: Path) -> None:
    """Only images in this student's opened papers or released analysis are readable."""
    student = _student_for_user(root, user)
    with closing(connect(root)) as con, con:
        rows = con.execute(
            "SELECT sa.*, pr.exam_id FROM student_attempts sa "
            "JOIN exam_publications ep ON ep.id = sa.publication_id "
            "JOIN paper_records pr ON pr.id = ep.paper_id "
            "WHERE sa.student_id = ? AND sa.status <> 'not_started' "
            "AND ep.status IN ('published', 'paused', 'closed')", (student['id'],),
        ).fetchall()
    for row in rows:
        attempt = dict(row)
        try:
            questions, _ = _load_attempt_question_payloads(project_root, attempt)
        except (ValueError, FileNotFoundError):
            continue
        for question in questions:
            texts = [str(question.get('content') or ''), *[str(v) for v in (question.get('options') or {}).values()]]
            if attempt.get('grading_completed_at'):
                texts.append(str(question.get('analysis') or ''))
            for text in texts:
                for rel in re.findall(r':::[A-Z_]*IMG:([^:]+):::', text):
                    if (project_root / 'resource' / rel.strip().replace('\\', '/')).resolve() == target:
                        return
    raise PermissionError('该图片不属于当前学生可查看的试卷')


def record_student_proctor_event(
    root: Path,
    *,
    attempt_id: str,
    user: dict[str, Any],
    event_type: str,
    duration_ms: int | None = None,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    student = _student_for_user(root, user)
    attempt = _attempt_for_student(root, attempt_id, str(student["id"]))
    if str(attempt.get("status")) != "in_progress":
        raise ValueError("Proctor events require an in-progress attempt")
    now = utc_now()
    event_id = _new_id()
    clean_type = event_type.strip() or "unknown"
    if clean_type == "answer_resume_burst":
        return _record_answer_rhythm(root, attempt_id, str(student["id"]), payload or {})
    if clean_type not in PROCTOR_EVENT_TYPES:
        raise ValueError(f"Unsupported proctor event type: {clean_type}")
    clean_duration = int(duration_ms or 0)
    if clean_duration < 0 or clean_duration > 86_400_000:
        raise ValueError("Proctor event duration is out of range")
    payload_json = json.dumps(payload or {}, ensure_ascii=False, sort_keys=True)
    if len(payload_json.encode("utf-8")) > 4096:
        raise ValueError("Proctor event payload is too large")
    with closing(connect(root)) as con, con:
        con.execute("BEGIN IMMEDIATE")
        current = _attempt_for_student_in_connection(con, attempt_id, str(student["id"]))
        if str(current.get("status")) != "in_progress":
            raise ValueError("Proctor events require an in-progress attempt")
        total_count = int(
            con.execute("SELECT COUNT(*) FROM proctor_events WHERE attempt_id = ?", (attempt_id,)).fetchone()[0]
        )
        if total_count >= MAX_PROCTOR_EVENTS_PER_ATTEMPT:
            raise ValueError("Proctor event limit exceeded")
        recent_count = int(
            con.execute(
                "SELECT COUNT(*) FROM proctor_events WHERE attempt_id = ? AND datetime(occurred_at) >= datetime('now', '-1 minute')",
                (attempt_id,),
            ).fetchone()[0]
        )
        if recent_count >= MAX_PROCTOR_EVENTS_PER_MINUTE:
            raise ValueError("Proctor event rate limit exceeded")
        previous = con.execute(
            """
            SELECT * FROM proctor_events
            WHERE attempt_id = ? AND event_type = ? AND payload_json = ?
            ORDER BY occurred_at DESC LIMIT 1
            """,
            (attempt_id, clean_type, payload_json),
        ).fetchone()
        previous_payload = row_to_dict(previous)
        if previous_payload is not None:
            occurred_at = _parse_datetime(previous_payload.get("occurred_at"))
            if occurred_at is not None and (datetime.now(UTC) - occurred_at).total_seconds() < 2:
                previous_payload["deduplicated"] = True
                return previous_payload
        con.execute(
            """
            INSERT INTO proctor_events (
              id, attempt_id, student_id, publication_id, event_type, occurred_at, duration_ms, payload_json
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id,
                attempt_id,
                student["id"],
                attempt["publication_id"],
                clean_type,
                now,
                clean_duration,
                payload_json,
            ),
        )
        row = con.execute("SELECT * FROM proctor_events WHERE id = ?", (event_id,)).fetchone()
    event = row_to_dict(row)
    if event is None:
        raise RuntimeError("failed to record proctor event")
    return event


def _save_scores(con, attempt_id, scores):
    if sqlite3.sqlite_version_info < (3, 33, 0) or len(scores) < 4:
        con.executemany(
            "UPDATE student_answers SET is_correct=?, score=?, grading_status=? WHERE attempt_id=? AND question_id=?",
            [(correct, score, status, attempt_id, qid) for qid, correct, score, status in scores],
        )
        return
    for offset in range(0, len(scores), 100):
        chunk = scores[offset:offset + 100]
        values = ",".join(["(?,?,?,?)"] * len(chunk))
        con.execute(
            f"""WITH grades(qid, correct, points, state) AS (VALUES {values})
                UPDATE student_answers AS a SET is_correct=g.correct, score=g.points, grading_status=g.state
                FROM grades AS g WHERE a.attempt_id=? AND a.question_id=g.qid""",
            (*chain.from_iterable(chunk), attempt_id),
        )


def submit_student_attempt(
    root: Path,
    project_root: Path,
    *,
    attempt_id: str,
    user: dict[str, Any],
    time_spent_seconds: int | None = None,
    answers: list[dict[str, Any]] | None = None,
    expired_only: bool = False,
    base_revision: int | None = None,
    commit=commit_exam,
) -> dict[str, Any]:
    student, attempt = _student_and_attempt_for_user(root, user, attempt_id)
    if str(attempt.get("status")) == "submitted":
        return {**_attempt_payload(attempt), "submitted_answers_accepted": False}
    # An expired timer blocks further answer edits, but the client must still be
    # able to finalize the saved answers when its countdown reaches zero.
    _ensure_attempt_can_submit(attempt)
    questions, answer_keys = _load_attempt_question_payloads(project_root, attempt, root=root)
    if answers is not None:
        _validate_answer_batch(answers, {str(item.get("question_id")) for item in questions})
    qtype_by_id = {str(q["question_id"]): str(q.get("type") or "") for q in questions}
    score_by_id = question_score_map(questions)
    max_score = rounded_total(score_by_id.values())
    auto_release = bool(questions) and str(attempt.get('submission_mode')) == 'online' and all(
        str(question.get('type')) in {'single_choice', 'multiple_choice', 'choice'}
        and valid_choice_key(answer_keys.get(str(question['question_id'])), question.get('options'), str(question.get('type')) == 'multiple_choice')
        for question in questions
    )

    now = utc_now()
    submitted_rows, cleared_question_ids = _prepare_answer_mutations(attempt_id, answers or [], now)
    delta = answers

    def finalize(con):
        locked_student = _student_for_user_in_connection(con, user)
        if str(locked_student["id"]) != str(student["id"]):
            raise PermissionError("No permission for this attempt")
        attempt = _attempt_for_student_in_connection(con, attempt_id, str(locked_student["id"]))
        if str(attempt.get("status")) == "submitted":
            return {**_attempt_payload(attempt), "submitted_answers_accepted": False}
        _ensure_attempt_can_submit(attempt)
        expired = _time_limit_exceeded(attempt)
        if expired_only and not expired:
            raise ValueError("Deadline changed")
        now = utc_now()
        if expired:
            now = attempt_deadline(attempt).isoformat()
        if not expired:
            from solaire.web.papers import draft_versions
            draft_versions.check(con, attempt_id, base_revision)
        if delta and not expired:
            _apply_delta(con, attempt_id, base_revision, delta, submitted_rows, cleared_question_ids, now)
        answer_rows = con.execute(
            "SELECT question_id, answer_payload FROM student_answers WHERE attempt_id = ?",
            (attempt_id,),
        ).fetchall()
        answers: dict[str, Any] = {}
        for row in answer_rows:
            try:
                payload = json.loads(str(row["answer_payload"] or "{}"))
            except json.JSONDecodeError:
                payload = {}
            answers[str(row["question_id"])] = payload.get("answer")

        for raw_answer in answers.values():
            if isinstance(raw_answer, str) and raw_answer.startswith(ANSWER_LOGIC_PREFIX):
                decode_answer_logic(raw_answer)

        if auto_release:
            # Unanswered choices count as zero, including an entirely blank paper.
            missing_rows = []
            for qid in qtype_by_id:
                if qid not in answers:
                    missing_rows.append((_new_id(), attempt_id, qid, '{}', 'pending', now))
                    answers[qid] = None
            con.executemany(
                'INSERT INTO student_answers (id, attempt_id, question_id, answer_payload, grading_status, responded_at) VALUES (?, ?, ?, ?, ?, ?)',
                missing_rows,
            )

        scored_any = False
        total = 0.0
        score_updates = []
        for qid, raw_answer in answers.items():
            expected = answer_keys.get(qid)
            qtype = qtype_by_id.get(qid)
            is_correct, score = score_objective_answer(
                raw_answer, expected, qtype, score_by_id.get(qid, 0.0), zero_unanswered=auto_release,
            )
            if score is not None:
                total += score
                scored_any = True
            score_updates.append((qid, is_correct, score, "auto_scored" if score is not None else "pending"))
        _save_scores(con, attempt_id, score_updates)
        submitted_at = _parse_datetime(now) or datetime.now(UTC)
        started_at = _parse_datetime(attempt.get("started_at"))
        if started_at is None:
            authoritative_time_spent = 0
        else:
            authoritative_time_spent = max(0, int((submitted_at - started_at).total_seconds()))
            time_limit_seconds = max(0, int(attempt.get("time_limit_minutes") or 0)) * 60
            if time_limit_seconds:
                authoritative_time_spent = min(authoritative_time_spent, time_limit_seconds)
        final_score: float | None = rounded_total([total]) if scored_any or auto_release else None
        con.execute(
            """
            UPDATE student_attempts
            SET status = 'submitted', submitted_at = ?, score = ?, max_score = ?, time_spent_seconds = ?,
                started_at = COALESCE(NULLIF(started_at, ''), ?),
                grading_completed_at = CASE WHEN ? THEN ? ELSE grading_completed_at END,
                grading_completed_by = CASE WHEN ? THEN NULL ELSE grading_completed_by END
            WHERE id = ?
            """,
            (now, final_score, max_score, authoritative_time_spent, now, auto_release, now, auto_release, attempt_id),
        )
        final_attempt = _attempt_for_student_in_connection(con, attempt_id, str(student["id"]))
        return {**_attempt_payload(final_attempt), "submitted_answers_accepted": not expired}

    return commit(root, connect, finalize)


def _load_student_answers_for_attempts(
    con: Any,
    attempt_ids: Sequence[str],
    *,
    chunk_size: int = 500,
) -> dict[str, list[dict[str, Any]]]:
    answers_by_attempt: dict[str, list[dict[str, Any]]] = {str(aid): [] for aid in attempt_ids}
    if not attempt_ids:
        return answers_by_attempt
    for i in range(0, len(attempt_ids), chunk_size):
        chunk = list(attempt_ids[i : i + chunk_size])
        placeholders = ",".join("?" for _ in chunk)
        rows = con.execute(
            f"SELECT * FROM student_answers WHERE attempt_id IN ({placeholders}) ORDER BY rowid",
            chunk,
        ).fetchall()
        for row in rows:
            record = row_to_dict(row) or {}
            attempt_id = str(record.get("attempt_id"))
            answers_by_attempt.setdefault(attempt_id, []).append(record)
    return answers_by_attempt


def student_result_summaries(root: Path, user: dict[str, Any]) -> list[dict[str, Any]]:
    student = _student_for_user(root, user)
    with closing(connect(root)) as db:
        rows = db.execute("""
            SELECT sa.id, sa.publication_id, sa.status, sa.started_at, sa.submitted_at, sa.score, sa.max_score,
                   sa.grading_completed_at, sa.time_spent_seconds, ep.title, ep.recipient_scope, ep.submission_mode,
                   ep.status AS publication_status, pr.id AS paper_id, pr.exam_id, COALESCE(ep.subject,pr.subject) AS subject,
                   COUNT(a.id) AS answered, SUM(a.is_correct=1) AS correct, SUM(a.is_correct=0) AS wrong,
                   MAX(a.graded_at) AS last_graded
            FROM student_attempts sa JOIN exam_publications ep ON ep.id=sa.publication_id
            JOIN paper_records pr ON pr.id=ep.paper_id LEFT JOIN student_answers a ON a.attempt_id=sa.id
            WHERE sa.student_id=? AND (sa.status='submitted' OR sa.submitted_at IS NOT NULL)
            GROUP BY sa.id ORDER BY sa.submitted_at DESC, sa.id
        """, (student["id"],)).fetchall()
    items = []
    for row in rows:
        item = _attempt_payload(dict(row))
        item.update(attempt_id=row["id"], summary_only=True, answers=[], analysis={
            "answered_count": row["answered"],
            "correct_count": (row["correct"] or 0) if item["show_results"] else None,
            "wrong_count": (row["wrong"] or 0) if item["show_results"] else None,
        }, revision=row["last_graded"] if item["show_results"] else None)
        items.append(item)
    return items


def list_student_results(root: Path, project_root: Path, user: dict[str, Any], *, attempt_id: str | None = None) -> list[dict[str, Any]]:
    student = _student_for_user(root, user)
    with closing(connect(root)) as con, con:
        rows = con.execute(
            """
            SELECT sa.*, ep.title, ep.description, ep.status AS publication_status, ep.show_results_immediately,
                   ep.submission_mode, ep.recipient_scope, ep.max_screen_switches, ep.start_at, ep.end_at, ep.time_limit_minutes,
                   pr.exam_id, COALESCE(ep.subject, pr.subject) AS subject, pr.id AS paper_id, pr.title AS paper_title,
                   COALESCE((SELECT COUNT(*) FROM proctor_events pe WHERE pe.attempt_id = sa.id AND pe.event_type = 'visibility_hidden'), 0) AS screen_switch_count,
                   COALESCE((SELECT SUM(duration_ms) FROM proctor_events pe WHERE pe.attempt_id = sa.id), 0) AS screen_switch_duration_ms
            FROM student_attempts sa
            JOIN exam_publications ep ON ep.id = sa.publication_id
            JOIN paper_records pr ON pr.id = ep.paper_id
            WHERE sa.student_id = ? AND (sa.status = 'submitted' OR sa.submitted_at IS NOT NULL)
              AND (? IS NULL OR sa.id=?)
            ORDER BY sa.submitted_at DESC
            """,
            (str(student["id"]), attempt_id, attempt_id),
        ).fetchall()
        attempt_ids = [str(row["id"]) for row in rows if row["id"] is not None]
        answers_by_attempt = _load_student_answers_for_attempts(con, attempt_ids)

    results: list[dict[str, Any]] = []
    read_context = FrozenQuestionReadContext()
    for row in rows:
        attempt = row_to_dict(row) or {}
        payload = _attempt_payload(attempt)
        show_results = bool(payload["show_results"])
        question_order: list[str] = []
        question_by_id: dict[str, dict[str, Any]] = {}
        try:
            questions, answer_keys = _load_attempt_question_payloads(
                project_root,
                attempt,
                root=root,
                read_context=read_context,
            )
            question_order = [str(q["question_id"]) for q in questions]
            _questions, question_by_id, _order_index = read_context.indexed_questions(
                attempt.get("question_payload_json"),
                questions,
            )
        except Exception:
            pass
        answer_rows = answers_by_attempt.get(str(attempt["id"]), [])
        answers: list[dict[str, Any]] = []
        correct_count = 0
        wrong_count = 0
        for answer_row in answer_rows:
            answer = answer_row if isinstance(answer_row, dict) else (row_to_dict(answer_row) or {})
            try:
                answer_payload = json.loads(str(answer.get("answer_payload") or "{}"))
            except json.JSONDecodeError:
                answer_payload = {}
            is_correct_raw = answer.get("is_correct")
            is_correct = None if is_correct_raw is None else bool(is_correct_raw)
            if is_correct is True:
                correct_count += 1
            elif is_correct is False:
                wrong_count += 1
            item = {
                "question_id": answer.get("question_id"),
                "answer": answer_payload.get("answer"),
                "images": answer_payload.get("images") if isinstance(answer_payload.get("images"), list) else [],
                "score": answer.get("score") if show_results else None,
                "is_correct": is_correct if show_results else None,
                "feedback": answer.get("feedback") if show_results else None,
                "responded_at": answer.get("responded_at"),
            }
            question = question_by_id.get(str(answer.get("question_id") or ""), {})
            if show_results:
                item.update(
                    {
                        "header": question.get("header"),
                        "content": question.get("content"),
                        "type": question.get("type"),
                        "options": question.get("options"),
                        "section_id": question.get("section_id"),
                        "score_per_item": question.get("score_per_item"),
                        "tags": question.get("tags") or [],
                        "correct_answer": answer_keys.get(str(answer.get("question_id") or "")),
                        "analysis": question.get("analysis"),
                    }
                )
            answers.append(item)
        order_index = {qid: index for index, qid in enumerate(question_order)}
        answers.sort(key=lambda item: order_index.get(str(item.get("question_id")), 999999))
        payload.update(
            {
                "attempt_id": attempt["id"],
                "publication_id": attempt["publication_id"],
                "answers": answers if show_results else [],
                "analysis": {
                    "correct_count": correct_count if show_results else None,
                    "wrong_count": wrong_count if show_results else None,
                    "answered_count": len(answer_rows),
                    "average_time_per_question_seconds": (
                        round(int(attempt.get("time_spent_seconds") or 0) / max(1, len(question_order)), 1)
                        if show_results and question_order
                        else None
                    ),
                },
            }
        )
        results.append(payload)
    return results
