"""Bounded answer batches and transactional student draft saves."""

from __future__ import annotations


import json
import secrets
from itertools import chain
from pathlib import Path
from typing import Any

from solaire.web.auth_service import utc_now
from solaire.web.papers import draft_versions
from solaire.web.platform_db import connect, commit_exam
from solaire.web.papers.exam_timing import _ensure_attempt_can_collect
from solaire.web.papers.snapshots import _load_attempt_question_payloads
from solaire.web.papers.student_sessions import (
    _student_for_user_in_connection, _student_and_attempt_for_user, _attempt_for_student_in_connection,
)


MAX_ANSWERS_PER_REQUEST = 200
MAX_ANSWER_TEXT_LENGTH = 100_000
MAX_IMAGES_PER_ANSWER = 10
MAX_IMAGE_DATA_URL_LENGTH = 5_000_000
MAX_ANSWER_BATCH_BYTES = 20_000_000


def save_student_answers(
    root: Path,
    project_root: Path,
    *,
    attempt_id: str,
    user: dict[str, Any],
    answers: list[dict[str, Any]],
    base_revision: int | None = None,
    commit=commit_exam,
) -> dict[str, Any]:
    student, initial_attempt = _student_and_attempt_for_user(root, user, attempt_id)
    questions, _answer_keys = _load_attempt_question_payloads(project_root, initial_attempt, root=root)
    _validate_answer_batch(answers, {str(item.get("question_id")) for item in questions})
    now = utc_now()
    digest = draft_versions.fingerprint(answers) if base_revision is not None else None
    rows, cleared_question_ids = _prepare_answer_mutations(attempt_id, answers, now)

    def save(con):
        locked_student = _student_for_user_in_connection(con, user)
        if str(locked_student["id"]) != str(student["id"]):
            raise PermissionError("No permission for this attempt")
        attempt = _attempt_for_student_in_connection(con, attempt_id, str(locked_student["id"]))
        if str(attempt.get("status")) == "submitted":
            raise ValueError("Attempt already submitted")
        _ensure_attempt_can_collect(attempt)
        current, replay = draft_versions.check(con, attempt_id, base_revision, digest)
        if replay:
            return {"answer_count": len(rows), "draft_revision": current}
        count = _apply_delta(con, attempt_id, base_revision, answers, rows, cleared_question_ids, now)
        draft_versions.advance(con, attempt_id, current, digest)
        return {"answer_count": count, "draft_revision": current + 1}

    return commit(root, connect, save)


def _apply_delta(con, attempt_id, base_revision, items, rows, cleared, now):
    # Omitted images in a versioned text delta preserve previously confirmed uploads.
    if base_revision is not None:
        keep = {item["question_id"].strip() for item in items if item.get("images") is None}
        if keep:
            placeholders = ",".join("?" for _ in keep)
            found = con.execute(
                f"SELECT question_id,answer_payload FROM student_answers WHERE attempt_id=? "
                f"AND question_id IN ({placeholders}) AND instr(answer_payload, '\"images\"')>0",
                (attempt_id, *keep),
            )
            photos = {qid: json.loads(payload).get("images") for qid, payload in found}
            if photos:
                merged = [{**item, "images": photos[item["question_id"].strip()]}
                           if item["question_id"].strip() in photos else item for item in items]
                rows, cleared = _prepare_answer_mutations(attempt_id, merged, now)
    _write_answer_mutations(con, attempt_id, rows, cleared)
    return len(rows)

def _prepare_answer_mutations(
    attempt_id: str,
    answers: list[dict[str, Any]],
    now: str,
) -> tuple[list[tuple[object, ...]], list[str]]:
    rows: list[tuple[object, ...]] = []
    cleared_question_ids: list[str] = []
    # Generate independent 128-bit opaque row IDs with just one entropy read.
    identifiers = secrets.token_hex(16 * len(answers))
    for answer in answers:
        qid = str(answer.get("question_id") or "").strip()
        if not qid:
            continue
        payload: dict[str, Any] = {}
        if "answer" in answer:
            raw_answer = answer.get("answer")
            if raw_answer is not None and str(raw_answer).strip():
                payload["answer"] = raw_answer
        images = answer.get("images")
        if isinstance(images, list):
            clean_images = [
                {
                    "name": str(item.get("name") or "image") if isinstance(item, dict) else "image",
                    "mime_type": str(item.get("mime_type") or "") if isinstance(item, dict) else "",
                    "data_url": str(item.get("data_url") or "") if isinstance(item, dict) else "",
                }
                for item in images
                if isinstance(item, dict) and str(item.get("data_url") or "").strip()
            ]
            if clean_images:
                payload["images"] = clean_images
        if not payload:
            cleared_question_ids.append(qid)
            continue
        offset = len(rows) * 32
        rows.append((identifiers[offset:offset+32], attempt_id, qid, json.dumps(payload, ensure_ascii=False), now))
    return rows, cleared_question_ids

def _validate_answer_batch(answers: list[dict[str, Any]], allowed_question_ids: set[str]) -> None:
    if len(answers) > MAX_ANSWERS_PER_REQUEST:
        raise ValueError("Too many answers in one request")
    serialized_size = len(json.dumps(answers, ensure_ascii=False).encode("utf-8"))
    if serialized_size > MAX_ANSWER_BATCH_BYTES:
        raise ValueError("Answer payload is too large")
    seen: set[str] = set()
    for item in answers:
        qid = str(item.get("question_id") or "").strip()
        if qid not in allowed_question_ids:
            raise ValueError(f"Question does not belong to this attempt: {qid or '(empty)'}")
        if qid in seen:
            raise ValueError(f"Duplicate answer for question: {qid}")
        seen.add(qid)
        answer = item.get("answer")
        if answer is not None and len(str(answer)) > MAX_ANSWER_TEXT_LENGTH:
            raise ValueError("Answer text is too large")
        images = item.get("images")
        if images is None:
            continue
        if not isinstance(images, list) or len(images) > MAX_IMAGES_PER_ANSWER:
            raise ValueError("Too many answer images")
        for image in images:
            if not isinstance(image, dict):
                raise ValueError("Answer image is invalid")
            if len(str(image.get("data_url") or "")) > MAX_IMAGE_DATA_URL_LENGTH:
                raise ValueError("Answer image is too large")

def _write_answer_mutations(
    con: Any,
    attempt_id: str,
    rows: list[tuple[object, ...]],
    cleared_question_ids: list[str],
) -> None:
    if cleared_question_ids:
        con.executemany(
            "DELETE FROM student_answers WHERE attempt_id = ? AND question_id = ?",
            [(attempt_id, question_id) for question_id in cleared_question_ids],
        )
    # One statement per chunk, even on SQLite builds limited to 999 parameters.
    for offset in range(0, len(rows), 80):
        chunk = rows[offset:offset + 80]
        values = ",".join(["(?,?,?,?,?)"] * len(chunk))
        con.execute(
            f"""
            INSERT INTO student_answers (id, attempt_id, question_id, answer_payload, responded_at)
            VALUES {values}
            ON CONFLICT(attempt_id, question_id) DO UPDATE SET
              answer_payload = excluded.answer_payload,
              responded_at = excluded.responded_at,
              is_correct = NULL,
              score = NULL,
              grading_status = 'pending',
              feedback = NULL,
              ai_suggested_score = NULL,
              ai_feedback = NULL,
              ai_ocr_text = NULL,
              graded_by = NULL,
              graded_at = NULL
            """,
            tuple(chain.from_iterable(chunk)),
        )
