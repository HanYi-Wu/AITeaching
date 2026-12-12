"""Server-authoritative publication windows and examination timers."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from math import ceil
from typing import Any


def _parse_datetime(value: object) -> datetime | None:
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)

def _publication_availability(row: dict[str, Any]) -> tuple[bool, str | None]:
    status = str(row.get("publication_status") or row.get("status") or "")
    if status != "published":
        return False, "Publication is not open"
    now = datetime.now(UTC)
    start_at = _publication_datetime(row.get("start_at"))
    if start_at is not None and now < start_at:
        return False, "Publication has not started"
    end_at = _publication_datetime(row.get("end_at"))
    if end_at is not None and now >= end_at:
        return False, "Publication has ended"
    return True, None

def _publication_datetime(value: object) -> datetime | None:
    """Legacy datetime-local values are Chinese wall time, not UTC."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        raise ValueError('考试时间格式无效') from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone(timedelta(hours=8)))
    return parsed.astimezone(UTC)

def attempt_deadline(row: dict[str, Any]) -> datetime | None:
    end = _publication_datetime(row.get("end_at"))
    started = _parse_datetime(row.get("started_at"))
    minutes = int(row.get("time_limit_minutes") or 0)
    if started and minutes > 0:
        personal = started + timedelta(minutes=minutes)
        return min(end, personal) if end else personal
    return end


def _time_limit_exceeded(row: dict[str, Any]) -> bool:
    deadline = attempt_deadline(row)
    return deadline is not None and datetime.now(UTC) >= deadline

def _remaining_seconds(row: dict[str, Any]) -> int | None:
    deadline = attempt_deadline(row)
    remaining = max(0, ceil((deadline - datetime.now(UTC)).total_seconds())) if deadline else None
    minutes = int(row.get("time_limit_minutes") or 0)
    if minutes > 0 and not row.get("started_at"):
        return min(minutes * 60, remaining) if remaining is not None else minutes * 60
    return remaining

def _ensure_attempt_can_collect(row: dict[str, Any]) -> None:
    can_answer, reason = _publication_availability(row)
    if not can_answer:
        raise ValueError(reason or "Publication is not open")
    if _time_limit_exceeded(row):
        raise ValueError("Time limit exceeded")

def _ensure_attempt_can_submit(row: dict[str, Any]) -> None:
    # A timed-out session may be sealed, but never accept new edits.
    if row.get("publication_status") == "published" and row.get("status") == "in_progress" and _time_limit_exceeded(row):
        return
    can_submit, reason = _publication_availability(row)
    if not can_submit:
        raise ValueError(reason or "Publication is not open")
