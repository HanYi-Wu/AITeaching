"""学生端 AI 学习辅助接口（仅交卷且成绩公布后可用）。"""

from __future__ import annotations

import sqlite3
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from solaire.web import state
from solaire.web import student_ai
from solaire.web.auth_api import current_platform_user, require_platform_root
from solaire.web.project_layout import ensure_project_layout

router = APIRouter()


class MistakeRef(BaseModel):
    attempt_id: str = Field(..., min_length=1, max_length=128)
    question_id: str = Field(..., min_length=1, max_length=512)


class FollowupBody(MistakeRef):
    message: str = Field(..., min_length=1, max_length=400)


class VariantBody(MistakeRef):
    fresh: bool = False


class VariantCheckBody(BaseModel):
    variant_id: str = Field(..., min_length=16, max_length=128)
    answer: str = Field(..., max_length=400)


class SummaryBody(BaseModel):
    attempt_id: str = Field(..., min_length=1, max_length=128)


def _content_root():
    root = state.get_content_root()
    ensure_project_layout(root)
    return root


def _raise(exc: Exception) -> None:
    if isinstance(exc, student_ai.StudentAiError):
        raise HTTPException(status_code=exc.status_code, detail=str(exc), headers={"X-Student-AI-Code": exc.code}) from exc
    if isinstance(exc, PermissionError):
        raise HTTPException(status_code=403, detail="无权使用该功能") from exc
    if isinstance(exc, FileNotFoundError):
        raise HTTPException(status_code=404, detail="答卷不存在") from exc
    if isinstance(exc, (ValueError, sqlite3.IntegrityError)):
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    raise exc


_HANDLED = (student_ai.StudentAiError, PermissionError, FileNotFoundError, ValueError, sqlite3.IntegrityError)


async def _mistake(user: dict[str, Any], body: MistakeRef) -> dict[str, Any]:
    return await run_in_threadpool(
        student_ai.load_mistake_context, require_platform_root(), _content_root(), user, body.attempt_id, body.question_id,
    )


@router.get("/student/ai/status")
def ai_status(user: Annotated[dict[str, Any], Depends(current_platform_user)]) -> dict[str, Any]:
    try:
        return student_ai.student_ai_status(require_platform_root(), user)
    except _HANDLED as exc:
        _raise(exc)
        raise


@router.post("/student/ai/explain")
async def ai_explain(body: MistakeRef, user: Annotated[dict[str, Any], Depends(current_platform_user)]) -> dict[str, Any]:
    try:
        ctx = await _mistake(user, body)
        return await student_ai.explain(require_platform_root(), ctx)
    except _HANDLED as exc:
        _raise(exc)
        raise


@router.post("/student/ai/followup")
async def ai_followup(body: FollowupBody, user: Annotated[dict[str, Any], Depends(current_platform_user)]) -> dict[str, Any]:
    try:
        ctx = await _mistake(user, body)
        return await student_ai.followup(require_platform_root(), ctx, body.message)
    except _HANDLED as exc:
        _raise(exc)
        raise


@router.post("/student/ai/hint")
async def ai_hint(body: MistakeRef, user: Annotated[dict[str, Any], Depends(current_platform_user)]) -> dict[str, Any]:
    try:
        ctx = await _mistake(user, body)
        return await student_ai.hint(require_platform_root(), ctx)
    except _HANDLED as exc:
        _raise(exc)
        raise


@router.post("/student/ai/variant")
async def ai_variant(body: VariantBody, user: Annotated[dict[str, Any], Depends(current_platform_user)]) -> dict[str, Any]:
    try:
        ctx = await _mistake(user, body)
        return await student_ai.variant(require_platform_root(), ctx, fresh=body.fresh)
    except _HANDLED as exc:
        _raise(exc)
        raise


@router.post("/student/ai/variant/check")
async def ai_variant_check(body: VariantCheckBody, user: Annotated[dict[str, Any], Depends(current_platform_user)]) -> dict[str, Any]:
    try:
        return await run_in_threadpool(student_ai.check_variant, require_platform_root(), user, body.variant_id, body.answer)
    except _HANDLED as exc:
        _raise(exc)
        raise


@router.post("/student/ai/summary")
async def ai_summary(body: SummaryBody, user: Annotated[dict[str, Any], Depends(current_platform_user)]) -> dict[str, Any]:
    try:
        ctx = await run_in_threadpool(
            student_ai.load_summary_context, require_platform_root(), _content_root(), user, body.attempt_id,
        )
        return await student_ai.weak_summary(require_platform_root(), ctx)
    except _HANDLED as exc:
        _raise(exc)
        raise
