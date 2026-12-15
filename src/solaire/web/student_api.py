"""FastAPI routes for student online exams."""

from __future__ import annotations

import asyncio
from collections import deque
from concurrent.futures import Future
from contextvars import copy_context
import sqlite3
import hashlib
import json
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from solaire.web import state
from solaire.web.platform_db import commit_exam, run_exam_group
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
def heartbeat(request: Request, attempt_id: str, user: Annotated[dict, Depends(current_platform_user)]):
    classroom.heartbeat(require_platform_root(), user, attempt_id)
    return {"ok": True, "submit_estimate_ms": request.app.state.measurements.submit_estimate()}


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
    base_revision: int | None = Field(default=None, ge=0)
    answers: list[StudentAnswerIn] = Field(default_factory=list, max_length=200)


class StudentSubmitBody(BaseModel):
    expired_only: bool = False
    base_revision: int | None = Field(default=None, ge=0)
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
    from solaire.web.papers.draft_versions import DraftConflict
    if isinstance(exc, DraftConflict):
        raise HTTPException(status_code=409, detail=str(exc)) from exc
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
    request: Request,
    publication_id: str,
    user: Annotated[dict[str, Any], Depends(current_platform_user)],
) -> dict[str, Any]:
    root = require_platform_root()
    project_root = _content_root()
    try:
        result = start_student_publication(root, project_root, publication_id=publication_id, user=user)
        result["attempt"]["atomic_text_submit"] = True
        result["attempt"]["submit_estimate_ms"] = request.app.state.measurements.submit_estimate()
        return result
    except (PermissionError, FileNotFoundError, ValueError, sqlite3.IntegrityError) as e:
        _raise_api_error(e)
    raise RuntimeError("unreachable")


class ExamWrites:
    def __init__(self):
        self.pending = deque()
        self.lock = asyncio.Lock()
        self.running = set()

    async def _dispatch(self, batch):
        try:
            await run_in_threadpool(run_exam_group, batch)
        except Exception as exc:
            for _, _, _, result in batch:
                if not result.done():
                    result.set_exception(exc)

    async def execute(self, operation, args):
        # Only small, already validated bodies. Keep uploads out of this queue.
        if len(self.pending) >= 256:
            raise HTTPException(503, "正在集中收卷，请稍后重试", headers={"Retry-After": "2"})
        result = Future()
        job = (copy_context(), operation, args, result)
        self.pending.append(job)
        try:
            async with self.lock:
                while not result.done() and self.pending:
                    if job not in self.pending:
                        break
                    if len(self.pending) == 1:
                        await asyncio.sleep(.004)
                    batch = [self.pending.popleft() for _ in range(min(16, len(self.pending)))]
                    # A disconnect by the first caller cannot cancel the other
                    # students' writes once a batch has left the queue.
                    task = asyncio.create_task(self._dispatch(batch))
                    self.running.add(task)
                    task.add_done_callback(self.running.discard)
                    await asyncio.shield(task)
            if result.done():
                return result.result()
            return await asyncio.shield(asyncio.wrap_future(result))
        finally:
            if not result.done() and job in self.pending:
                self.pending.remove(job)


async def _write_exam(request, operation, *args):
    writer = getattr(request.app.state, "exam_writes", None)
    size = request.headers.get("content-length", "")
    if writer is None or not size.isdecimal() or int(size) > 64 * 1024:
        return await run_in_threadpool(operation, *args)
    try:
        return await writer.execute(operation, args)
    except (PermissionError, FileNotFoundError, ValueError, sqlite3.IntegrityError) as exc:
        _raise_api_error(exc)


@router.post("/student/attempts/{attempt_id}/answers")
async def student_attempt_answers(
    request: Request,
    attempt_id: str,
    body: StudentAnswersBody,
    user: Annotated[dict[str, Any], Depends(current_platform_user)],
) -> dict[str, Any]:
    return await _write_exam(request, _save_draft, attempt_id, body, user)


def _save_draft(attempt_id: str, body: StudentAnswersBody, user: dict[str, Any], *, commit=commit_exam):
    root = require_platform_root()
    project_root = _content_root()
    try:
        return save_student_answers(
            root,
            project_root,
            commit=commit,
            attempt_id=attempt_id,
            user=user,
            answers=[item.model_dump(mode="json") for item in body.answers],
            base_revision=body.base_revision,
        )
    except (PermissionError, FileNotFoundError, ValueError, sqlite3.IntegrityError) as e:
        _raise_api_error(e)
    raise RuntimeError("unreachable")


@router.post("/student/attempts/{attempt_id}/answer-images")
def upload_answer_images(
    attempt_id: str,
    user: Annotated[dict[str, Any], Depends(current_platform_user)],
    question_id: Annotated[str, Form(min_length=1)],
    base_revision: Annotated[int, Form(ge=0)],
    files: Annotated[list[UploadFile], File()],
    answer: Annotated[str, Form(max_length=100_000)] = "",
) -> dict[str, Any]:
    """Binary on the wire, the same atomic question mutation and stored format as JSON."""
    import base64
    from PIL import Image
    from solaire.web.papers.answer_batches import MAX_IMAGES_PER_ANSWER, MAX_IMAGE_DATA_URL_LENGTH

    if not 1 <= len(files) <= MAX_IMAGES_PER_ANSWER:
        raise HTTPException(413, "每题最多上传 10 张图片")
    remaining = 14_500_000
    images = []
    for upload in files:
        limit = min(remaining, (MAX_IMAGE_DATA_URL_LENGTH - 48) * 3 // 4)
        raw = upload.file.read(limit + 1)
        if len(raw) > limit:
            raise HTTPException(413, "图片过大，请压缩后重试")
        remaining -= len(raw)
        try:
            upload.file.seek(0)
            with Image.open(upload.file) as image:
                mime = Image.MIME.get(image.format)
                if mime not in {"image/jpeg", "image/png", "image/webp"} or image.width * image.height > 24_000_000:
                    raise ValueError
                image.verify()
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
            raise HTTPException(422, "图片无效或尺寸过大，请转换为较小的 JPG、PNG 或 WebP。") from exc
        images.append({"name": (upload.filename or "image")[:255], "mime_type": mime,
                       "data_url": f"data:{mime};base64," + base64.b64encode(raw).decode("ascii")})
    try:
        return save_student_answers(require_platform_root(), _content_root(), attempt_id=attempt_id, user=user,
                                    base_revision=base_revision,
                                    answers=[{"question_id": question_id, "answer": answer, "images": images}])
    except (PermissionError, FileNotFoundError, ValueError, sqlite3.IntegrityError) as exc:
        _raise_api_error(exc)
        raise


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
async def student_attempt_submit(
    request: Request,
    attempt_id: str,
    body: StudentSubmitBody,
    user: Annotated[dict[str, Any], Depends(current_platform_user)],
) -> dict[str, Any]:
    return {"attempt": await _write_exam(request, _seal_draft, attempt_id, body, user)}


def _seal_draft(attempt_id: str, body: StudentSubmitBody, user: dict[str, Any], *, commit=commit_exam):
    root = require_platform_root()
    project_root = _content_root()
    try:
        attempt = submit_student_attempt(
            root,
            project_root,
            commit=commit,
            attempt_id=attempt_id,
            user=user,
            time_spent_seconds=body.time_spent_seconds,
            expired_only=body.expired_only,
            answers=[item.model_dump(mode="json") for item in body.answers] if body.answers is not None else None,
            base_revision=body.base_revision,
        )
    except (PermissionError, FileNotFoundError, ValueError, sqlite3.IntegrityError) as e:
        _raise_api_error(e)
    return attempt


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
