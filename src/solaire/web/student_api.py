"""FastAPI routes for student online exams."""

from __future__ import annotations

import sqlite3
import hashlib
import json
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from solaire.web import state
from solaire.web.papers import classroom
from solaire.web.auth_api import current_platform_user, require_platform_root
from solaire.web.project_layout import ensure_project_layout
from solaire.web.student_service import (
    list_student_papers,
    list_student_results,
    student_result_summaries,
    record_student_proctor_event,
    save_student_answers,
    start_student_publication,
    submit_student_attempt,
)

router = APIRouter()


@router.post("/student/attempts/{attempt_id}/heartbeat")
def heartbeat(attempt_id: str, user: Annotated[dict, Depends(current_platform_user)]):
    classroom.heartbeat(require_platform_root(), user, attempt_id)
    return {"ok": True}


@router.get("/student/mistakes")
def wrong_book(user: Annotated[dict, Depends(current_platform_user)]):
    return {"items": classroom.mistakes(require_platform_root(), user)}


@router.post("/student/mistakes/{answer_id}")
def revise(answer_id: str, understood: bool, user: Annotated[dict, Depends(current_platform_user)]):
    return classroom.revise(require_platform_root(), user, answer_id, understood)


class StudentAnswerIn(BaseModel):
    question_id: str = Field(..., min_length=1)
    answer: Any = None
    images: list[dict[str, Any]] | None = None


class StudentAnswersBody(BaseModel):
    answers: list[StudentAnswerIn] = Field(default_factory=list, max_length=200)


class StudentSubmitBody(BaseModel):
    time_spent_seconds: int | None = Field(default=None, ge=0)
    answers: list[StudentAnswerIn] | None = Field(default=None, max_length=200)


class StudentProctorEventBody(BaseModel):
    event_type: str = Field(..., min_length=1)
    duration_ms: int | None = Field(default=None, ge=0)
    payload: dict[str, Any] | None = None


def _content_root():
    root = state.get_content_root()
    ensure_project_layout(root)
    return root


def _raise_api_error(exc: Exception) -> None:
    if isinstance(exc, PermissionError):
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if isinstance(exc, FileNotFoundError):
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if isinstance(exc, (ValueError, sqlite3.IntegrityError)):
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    raise exc


def _feed(key: str, entries: list[dict], since: str | None):
    # A countdown changes every second; send again only when availability changes.
    stable = [{k: v for k, v in item.items() if k != "remaining_seconds"} for item in entries]
    version = hashlib.sha256(json.dumps(stable, sort_keys=True).encode()).hexdigest()
    return {"version": version, "unchanged": True} if since == version else {key: entries, "version": version}


@router.get("/student/papers")
def student_papers(user: Annotated[dict[str, Any], Depends(current_platform_user)], pending: bool = False, since: str | None = None) -> dict[str, Any]:
    root = require_platform_root()
    project_root = _content_root()
    try:
        papers = list_student_papers(root, project_root, user, pending_only=pending)
    except (PermissionError, FileNotFoundError, ValueError, sqlite3.IntegrityError) as e:
        _raise_api_error(e)
    return _feed("papers", papers, since) if pending else {"papers": papers}


@router.post("/student/publications/{publication_id}/start")
def student_publication_start(
    publication_id: str,
    user: Annotated[dict[str, Any], Depends(current_platform_user)],
) -> dict[str, Any]:
    root = require_platform_root()
    project_root = _content_root()
    try:
        return start_student_publication(root, project_root, publication_id=publication_id, user=user)
    except (PermissionError, FileNotFoundError, ValueError, sqlite3.IntegrityError) as e:
        _raise_api_error(e)
    raise RuntimeError("unreachable")


@router.post("/student/attempts/{attempt_id}/answers")
def student_attempt_answers(
    attempt_id: str,
    body: StudentAnswersBody,
    user: Annotated[dict[str, Any], Depends(current_platform_user)],
) -> dict[str, Any]:
    root = require_platform_root()
    project_root = _content_root()
    try:
        return save_student_answers(
            root,
            project_root,
            attempt_id=attempt_id,
            user=user,
            answers=[item.model_dump(mode="json") for item in body.answers],
        )
    except (PermissionError, FileNotFoundError, ValueError, sqlite3.IntegrityError) as e:
        _raise_api_error(e)
    raise RuntimeError("unreachable")


@router.post("/student/attempts/{attempt_id}/proctor-events")
def student_attempt_proctor_event(
    attempt_id: str,
    body: StudentProctorEventBody,
    user: Annotated[dict[str, Any], Depends(current_platform_user)],
) -> dict[str, Any]:
    root = require_platform_root()
    try:
        event = record_student_proctor_event(
            root,
            attempt_id=attempt_id,
            user=user,
            event_type=body.event_type,
            duration_ms=body.duration_ms,
            payload=body.payload,
        )
    except (PermissionError, FileNotFoundError, ValueError, sqlite3.IntegrityError) as e:
        _raise_api_error(e)
    return {"event": event}


@router.post("/student/attempts/{attempt_id}/submit")
def student_attempt_submit(
    attempt_id: str,
    body: StudentSubmitBody,
    user: Annotated[dict[str, Any], Depends(current_platform_user)],
) -> dict[str, Any]:
    root = require_platform_root()
    project_root = _content_root()
    try:
        attempt = submit_student_attempt(
            root,
            project_root,
            attempt_id=attempt_id,
            user=user,
            time_spent_seconds=body.time_spent_seconds,
            answers=[item.model_dump(mode="json") for item in body.answers] if body.answers is not None else None,
        )
    except (PermissionError, FileNotFoundError, ValueError, sqlite3.IntegrityError) as e:
        _raise_api_error(e)
    return {"attempt": attempt}


@router.get("/student/results")
def student_results(user: Annotated[dict[str, Any], Depends(current_platform_user)], summary: bool = False,
                    since: str | None = None, attempt_id: str | None = None) -> dict[str, Any]:
    root = require_platform_root()
    project_root = _content_root()
    try:
        if summary:
            return _feed("results", student_result_summaries(root, user), since)
        results = list_student_results(root, project_root, user, attempt_id=attempt_id)
        if attempt_id:
            for result in results:
                for answer in result["answers"]:
                    answer["image_count"] = len(answer.pop("images", []))
    except (PermissionError, FileNotFoundError, ValueError, sqlite3.IntegrityError) as e:
        _raise_api_error(e)
    return {"results": results}


@router.get("/student/result-image")
def student_result_image(user: Annotated[dict[str, Any], Depends(current_platform_user)],
                         attempt_id: str, question_id: str, index: int, thumbnail: bool = True):
    import base64
    from contextlib import closing
    from io import BytesIO
    from PIL import Image, ImageOps
    from fastapi.responses import Response
    from solaire.web.platform_db import connect
    from solaire.web.papers.student_sessions import _student_for_user_in_connection

    with closing(connect(require_platform_root())) as db:
        student = _student_for_user_in_connection(db, user)
        row = db.execute("""
            SELECT a.answer_payload FROM student_answers a JOIN student_attempts sa ON sa.id=a.attempt_id
            WHERE sa.student_id=? AND sa.id=? AND sa.grading_completed_at IS NOT NULL
              AND (sa.submitted_at IS NOT NULL OR sa.status='submitted') AND a.question_id=?
        """, (student["id"], attempt_id, question_id)).fetchone()
    if not row or index < 0:
        raise HTTPException(404, "答题图不可用")
    try:
        data = json.loads(row[0])["images"][index]["data_url"].split(",", 1)[1]
        with Image.open(BytesIO(base64.b64decode(data, validate=True))) as image:
            if image.width * image.height > 24_000_000:
                raise ValueError
            if thumbnail:
                image.thumbnail((360, 360))
            stream = BytesIO()
            ImageOps.exif_transpose(image).convert("RGB").save(stream, "JPEG", quality=82 if thumbnail else 95)
    except (OSError, ValueError, TypeError, IndexError, AttributeError, KeyError, Image.DecompressionBombError) as exc:
        raise HTTPException(422, "无法读取答题图") from exc
    return Response(stream.getvalue(), media_type="image/jpeg", headers={"Cache-Control": "private, no-store"})
