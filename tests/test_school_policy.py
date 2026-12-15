"""Tests for school AI policy and authoritative management queries (C05)."""

from __future__ import annotations

import asyncio
from io import BytesIO
from pathlib import Path

import pytest
from fastapi import HTTPException, UploadFile

from solaire.web import school_api
from solaire.web.platform_db import connect, init_platform_db
from solaire.web.school.importer import import_classes, import_students, import_teachers
from solaire.web.school.organization import create_school, get_school
from solaire.web.school_routes import policy as policy_routes
from solaire.web.school.policy import (
    check_school_ai_allowed,
    get_school_ai_status,
    get_school_management_context,
    get_school_management_stats,
    update_school_ai_enabled,
)
from solaire.web.school.roster import assign_teacher_class


def test_school_ai_toggle_and_authoritative_status(tmp_path: Path) -> None:
    init_platform_db(tmp_path)
    school = create_school(tmp_path, name="Policy School")
    school_id = school["id"]

    # Initial state in DB is disabled (ai_enabled = 0)
    assert school["ai_enabled"] == 0

    # Toggle to enabled
    updated = update_school_ai_enabled(tmp_path, school_id=school_id, ai_enabled=True)
    assert updated["ai_enabled"] == 1
    assert get_school(tmp_path, school_id=school_id)["ai_enabled"] == 1

    # Toggle to disabled
    updated_off = update_school_ai_enabled(tmp_path, school_id=school_id, ai_enabled=False)
    assert updated_off["ai_enabled"] == 0
    assert get_school(tmp_path, school_id=school_id)["ai_enabled"] == 0

    # Missing school raises error
    with pytest.raises(ValueError, match="school not found"):
        update_school_ai_enabled(tmp_path, school_id="missing-id", ai_enabled=True)


def test_check_school_ai_allowed_policy_rules(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    init_platform_db(tmp_path)
    school = create_school(tmp_path, name="Policy Check School")
    school_id = school["id"]

    # 1. Missing admin LLM API key
    for key in ("SOLAIRE_LLM_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("SOLAIRE_USER_CONFIG_DIR", str(tmp_path / "user-ai"))

    with pytest.raises(ValueError, match="AI API is not configured by admin"):
        check_school_ai_allowed(tmp_path, school_id=school_id)

    # 2. Configure admin API key, but school AI is disabled
    monkeypatch.setenv("SOLAIRE_LLM_API_KEY", "sk-test-admin-key-12345")
    with pytest.raises(ValueError, match="School AI is disabled"):
        check_school_ai_allowed(tmp_path, school_id=school_id)

    # 3. Enable school AI -> now allowed
    update_school_ai_enabled(tmp_path, school_id=school_id, ai_enabled=True)
    allowed = check_school_ai_allowed(tmp_path, school_id=school_id)
    assert allowed["ai_available"] is True
    assert allowed["ai_enabled"] is True
    assert allowed["school"]["id"] == school_id

    # 4. Authoritative check: if school status is disabled directly in DB, runtime check immediately blocks
    with connect(tmp_path) as con:
        con.execute("UPDATE schools SET status = 'disabled' WHERE id = ?", (school_id,))

    with pytest.raises(ValueError, match="school is not active"):
        check_school_ai_allowed(tmp_path, school_id=school_id)


def test_school_management_stats_and_context(tmp_path: Path) -> None:
    init_platform_db(tmp_path)
    school = create_school(tmp_path, name="Management School")
    school_id = school["id"]

    # Seed data
    import_classes(tmp_path, school_id=school_id, classes=[{"name": "Class M1", "grade": "G10"}])
    import_teachers(
        tmp_path,
        school_id=school_id,
        teachers=[{"username": "teacher_m1", "display_name": "Teacher M1", "subjects": "Math"}],
    )
    import_students(
        tmp_path,
        school_id=school_id,
        students=[{"student_no": "SM001", "display_name": "Student M1", "class_name": "Class M1"}],
    )
    with connect(tmp_path) as con:
        t_id = con.execute("SELECT id FROM users WHERE username = 'teacher_m1'").fetchone()["id"]
        c_id = con.execute("SELECT id FROM classes WHERE name = 'Class M1'").fetchone()["id"]
    assign_teacher_class(tmp_path, school_id=school_id, teacher_id=str(t_id), class_id=str(c_id), subject="Math")

    # Query stats
    stats = get_school_management_stats(tmp_path, school_id=school_id)
    assert stats == {
        "teachers": 1,
        "classes": 1,
        "students": 1,
        "assignments": 1,
    }

    # Query context
    context = get_school_management_context(tmp_path, school_id=school_id)
    assert context["stats"] == stats
    assert len(context["teachers"]) == 1
    assert context["teachers"][0]["username"] == "teacher_m1"
    assert len(context["classes"]) == 1
    assert context["classes"][0]["name"] == "Class M1"
    assert len(context["students"]) == 1
    assert context["students"][0]["student_no"] == "SM001"
    assert len(context["assignments"]) == 1
    assert context["assignments"][0]["teacher_username"] == "teacher_m1"
    assert context["assignments"][0]["class_name"] == "Class M1"


def test_school_ai_import_rechecks_policy_after_review(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    init_platform_db(tmp_path)
    school = create_school(tmp_path, name="AI Import Guard School")
    school_id = school["id"]
    update_school_ai_enabled(tmp_path, school_id=school_id, ai_enabled=True)
    monkeypatch.setattr(policy_routes, "require_platform_root", lambda: tmp_path)
    monkeypatch.setattr(school_api, "_admin_ai_available", lambda: True)

    with connect(tmp_path) as con:
        con.execute("UPDATE schools SET status = 'disabled' WHERE id = ?", (school_id,))
    with pytest.raises(HTTPException) as inactive:
        policy_routes._require_school_ai_enabled(tmp_path, school_id)
    assert inactive.value.status_code == 400
    assert inactive.value.detail == "school is not active"

    with connect(tmp_path) as con:
        con.execute("UPDATE schools SET status = 'active' WHERE id = ?", (school_id,))

    async def disable_ai_during_review(kind: str, rows: list[dict[str, object]]) -> str:
        update_school_ai_enabled(tmp_path, school_id=school_id, ai_enabled=False)
        return f"reviewed {kind}: {len(rows)} rows"

    # Keep support for callers patching the legacy school_api export.
    monkeypatch.setattr(school_api, "_review_school_import_with_ai", disable_ai_during_review)
    upload = UploadFile(
        BytesIO(b'[{"student_no":"AI001","display_name":"AI Student"}]'),
        filename="students.json",
    )

    with pytest.raises(HTTPException) as disabled:
        asyncio.run(
            policy_routes.school_ai_import_file(
                user={"role": "school", "school_id": school_id},
                kind="students",
                class_id=None,
                file=upload,
            )
        )
    assert disabled.value.status_code == 400
    assert disabled.value.detail == "School AI is disabled"
    with connect(tmp_path) as con:
        imported = con.execute("SELECT COUNT(*) FROM students WHERE school_id = ?", (school_id,)).fetchone()[0]
    assert imported == 0


def test_policy_and_agent_verify_with_separate_platform_and_project_roots(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Admin LLM overrides saved under project_root must be seen when platform_root is separate."""
    from solaire.agent_layer.llm.llm_overrides import save_overrides_raw
    from solaire.agent_layer.orchestrator import run_agent_turn
    from solaire.agent_layer.session import create_session
    from solaire.agent_layer.task_tracker import verify_authoritative_actor_and_policy
    from solaire.web import state
    from solaire.web.ai_pregrade_tasks import verify_security_context
    from solaire.web.auth_service import bootstrap_admin

    for key in ("SOLAIRE_LLM_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("SOLAIRE_USER_CONFIG_DIR", str(tmp_path / "user-ai"))

    platform_root = tmp_path / "platform"
    project_root = tmp_path / "workspace"
    platform_root.mkdir()
    project_root.mkdir()
    monkeypatch.setattr(state, "get_root", lambda: project_root)

    init_platform_db(platform_root)
    admin = bootstrap_admin(platform_root, username="root_admin", password="Password123!", display_name="Admin")
    school = create_school(platform_root, name="Split Root School")
    school_id = school["id"]
    update_school_ai_enabled(platform_root, school_id=school_id, ai_enabled=True)
    import_teachers(
        platform_root,
        school_id=school_id,
        teachers=[{"username": "teacher_split", "display_name": "Teacher Split", "subjects": "Math"}],
    )
    with connect(platform_root) as con, con:
        teacher_row = con.execute("SELECT * FROM users WHERE username = 'teacher_split'").fetchone()
        teacher = dict(teacher_row)
        con.execute(
            """
            INSERT INTO paper_records (id, exam_id, title, subject, delivery_mode, owner_teacher_id, school_id, status, created_at, updated_at)
            VALUES ('paper-split', 'exam-split', 'Split Paper', 'math', 'online', ?, ?, 'published', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')
            """,
            (teacher["id"], school_id),
        )
        con.execute(
            """
            INSERT INTO paper_records (id, exam_id, title, subject, delivery_mode, owner_teacher_id, school_id, status, created_at, updated_at)
            VALUES ('paper-admin', 'exam-admin', 'Admin Paper', 'math', 'online', ?, NULL, 'published', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')
            """,
            (admin["id"],),
        )

    # Save API key ONLY in project_root (same scope as PUT /api/agent/llm-settings)
    save_overrides_raw(project_root, {"api_key": "sk-workspace-configured"})

    # 1. Explicit llm_root works even if platform_root has no llm_overrides.json
    allowed = check_school_ai_allowed(platform_root, school_id=school_id, llm_root=project_root)
    assert allowed["ai_available"] is True

    # 2. Legacy call without llm_root falls back to active state.get_root()
    allowed_legacy = check_school_ai_allowed(platform_root, school_id=school_id)
    assert allowed_legacy["ai_available"] is True

    # 3. Authoritative agent verification with platform_root + llm_root=project_root
    verify_authoritative_actor_and_policy(
        platform_root,
        dict(teacher),
        is_ai_call=True,
        llm_root=project_root,
    )

    # 4. Pregrade security verification passes for both school teacher and global admin
    with connect(platform_root) as con:
        verify_security_context(
            con,
            platform_root,
            paper_id="paper-split",
            user_id=str(teacher["id"]),
            project_root=project_root,
        )
        verify_security_context(
            con,
            platform_root,
            paper_id="paper-admin",
            user_id=str(admin["id"]),
            project_root=project_root,
        )

    # 5. Orchestrator turn passes policy re-check when platform_root != project_root
    from unittest.mock import MagicMock
    from solaire.agent_layer import orchestrator as orch_mod

    llm_called = False

    async def _fake_llm(*_args: object, **_kwargs: object):
        nonlocal llm_called
        llm_called = True
        return ("ok", [], {}, "", "stop")

    monkeypatch.setattr(orch_mod, "_llm_round_call", _fake_llm)
    events: list[tuple[str, dict[str, object]]] = []

    async def _emit(event: str, data: dict[str, object]) -> None:
        events.append((event, data))

    session = create_session(project_root, owner_user_id=str(teacher["id"]))
    asyncio.run(
        run_agent_turn(
            project_root,
            session,
            user_message="你好",
            project_ctx={"_platform_user": dict(teacher), "_platform_root": platform_root},
            router=MagicMock(),
            emit=_emit,
        )
    )
    assert llm_called is True
    assert not [data for name, data in events if name == "error"]

    # 6. Clearing the workspace API key immediately blocks all paths again
    save_overrides_raw(project_root, {})
    with pytest.raises(ValueError, match="AI API is not configured by admin"):
        check_school_ai_allowed(platform_root, school_id=school_id, llm_root=project_root)
    with pytest.raises(ValueError, match="AI API is not configured by admin"):
        verify_authoritative_actor_and_policy(
            platform_root,
            dict(teacher),
            is_ai_call=True,
            llm_root=project_root,
        )
    with connect(platform_root) as con:
        with pytest.raises(ValueError, match="AI API is not configured by admin"):
            verify_security_context(
                con,
                platform_root,
                paper_id="paper-admin",
                user_id=str(admin["id"]),
                project_root=project_root,
            )
