"""Regression tests for student answer saves and final submission."""

from __future__ import annotations

import json

import pytest

from solaire.web import student_service
from solaire.web.papers import answer_batches
from solaire.web.papers.student_sessions import _saved_answer_payloads
from solaire.web.platform_db import connect, default_platform_root
from tests.test_platform_student_api import _publish_exam_for_student, _write_online_exam


@pytest.fixture
def opened_student_attempt(web_client, tmp_path):
    exam_id = _write_online_exam(tmp_path)
    headers, publication_id, _ = _publish_exam_for_student(web_client, tmp_path, exam_id=exam_id)
    started = web_client.post(f"/api/student/publications/{publication_id}/start", headers=headers)
    assert started.status_code == 200
    data = started.json()
    return headers, data["attempt"]["id"], publication_id, tmp_path


def _db_user(role="student"):
    with connect(default_platform_root()) as con:
        return dict(con.execute("SELECT * FROM users WHERE role = ?", (role,)).fetchone())


def _answer_rows(attempt_id: str):
    with connect(default_platform_root()) as con:
        return [
            dict(row)
            for row in con.execute(
                "SELECT * FROM student_answers WHERE attempt_id = ? ORDER BY question_id",
                (attempt_id,),
            )
        ]


def test_organizer_undo_respects_owner_and_intervening_changes(opened_student_attempt):
    from solaire.web.content_organizer import assign_folder_item, list_folder_items, create_folder, last_agent_change
    user, root = _db_user("teacher"), default_platform_root()
    folder = create_folder(root, user, scope="compose", name="Exam")
    assign_folder_item(root, user, scope="compose", item_id="draft", folder_id=folder["id"], agent=True)
    token = last_agent_change(root, user)["token"]
    with pytest.raises(ValueError):
        last_agent_change(root, {**user, "id": "other"}, token)
    last_agent_change(root, user, token)
    assert list_folder_items(root, user, "compose") == {}
    assign_folder_item(root, user, scope="compose", item_id="draft", folder_id=folder["id"], agent=True)
    token = last_agent_change(root, user)["token"]
    assign_folder_item(root, user, scope="compose", item_id="draft", folder_id=None)
    with pytest.raises(ValueError):
        last_agent_change(root, user, token)


def test_presence_module_validates_attempt_and_falls_back_on_outage(opened_student_attempt, monkeypatch):
    from solaire.web.papers import classroom, presence_store
    from solaire.web.platform_db import exam_pool
    _, aid, publication, _ = opened_student_attempt
    root, user, teacher = default_platform_root(), _db_user(), _db_user("teacher")
    monkeypatch.setenv("EH_PRESENCE_STORE", "mysql")
    calls = []
    monkeypatch.setattr(presence_store, "touch", lambda attempt: calls.append(attempt) or True)
    with exam_pool(root):
        classroom.heartbeat(root, user, "not-mine")
        classroom.heartbeat(root, user, aid)
        assert calls == [aid]
        monkeypatch.setattr(presence_store, "latest", lambda ids: {i: "2099-01-01T12:00:00Z" for i in ids})
        snapshot = classroom.monitor(root, teacher, publication)
        assert not snapshot["presence_degraded"]
        assert snapshot["items"][0]["seen_at"] == "2099-01-01T12:00:00Z"
        monkeypatch.setattr(presence_store, "touch", lambda _: None)
        monkeypatch.setattr(presence_store, "latest", lambda _: None)
        classroom.heartbeat(root, user, aid)
        snapshot = classroom.monitor(root, teacher, publication)
        assert snapshot["presence_degraded"]
        assert snapshot["items"][0]["seen_at"]


def test_combined_submit_retains_saved_photos(web_client, opened_student_attempt):
    headers, attempt, _, _ = opened_student_attempt
    url = f"/api/student/attempts/{attempt}/"
    image = {"name": "page", "mime_type": "image/png", "data_url": "data:image/png;base64,YQ=="}
    from solaire.web.platform_db import exam_pool
    with exam_pool(default_platform_root()):
        saved = web_client.post(url+"answers", headers=headers, json={"base_revision": 0, "answers": [
            {"question_id": "math/q1", "images": [image]}]})
        assert saved.json()["draft_revision"] == 1
        delta = [{"question_id": "math/q1", "answer": "A"}, {"question_id": "math/q2", "answer": "B"}]
        assert web_client.post(url+"submit", headers=headers, json={"base_revision": 0, "answers": delta}).status_code == 409
        final = web_client.post(url+"submit", headers=headers, json={"base_revision": 1, "answers": delta})
        assert final.json()["attempt"]["score"] == 10
    assert json.loads(_answer_rows(attempt)[0]["answer_payload"])["images"] == [image]


def test_grouped_commit_isolates_errors_and_rejects_failed_commit(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    import sqlite3
    import time
    from solaire.web import platform_db as db

    with db.exam_pool(tmp_path), ThreadPoolExecutor(3) as threads:
        pool = db._exam_pool
        writer = pool.writers[0]
        writer.execute("CREATE TABLE sample(i INTEGER PRIMARY KEY)")
        def save(conn, i):
            conn.execute("INSERT INTO sample VALUES (?)", (i,))
            if i == 1:
                raise ValueError("invalid draft")
            return i

        def group():
            with pool.commit_lock:
                futures = [threads.submit(pool.commit_exam, lambda c, k=i: save(c, k)) for i in range(3)]
                deadline = time.monotonic() + 3
                while pool.commits.qsize() < 3 and time.monotonic() < deadline:
                    time.sleep(.001)
                assert pool.commits.qsize() == 3
            return futures
        first, rejected, third = group()
        assert first.result() == 0 and third.result() == 2
        with pytest.raises(ValueError):
            rejected.result()
        assert [r[0] for r in writer.execute("SELECT i FROM sample ORDER BY i")] == [0, 2]
        writer.execute("DELETE FROM sample")
        writer.commit()
        writer.set_authorizer(lambda op, arg, *_: sqlite3.SQLITE_DENY
                              if op == sqlite3.SQLITE_TRANSACTION and arg == "COMMIT" else sqlite3.SQLITE_OK)
        for future in group():
            with pytest.raises(sqlite3.DatabaseError):
                future.result()
        assert not writer.execute("SELECT * FROM sample").fetchall()


def test_disconnected_batch_leader_does_not_cancel_other_students(monkeypatch):
    import asyncio
    from solaire.web import student_api

    async def exercise():
        writes = student_api.ExamWrites()
        dispatched = asyncio.Event()
        finish = asyncio.Event()

        async def delayed(fn, batch):
            assert len(batch) == 2
            dispatched.set()
            await finish.wait()
            fn(batch)

        monkeypatch.setattr(student_api, "run_in_threadpool", delayed)
        def prepare(i, *, commit):
            return i
        async with writes.lock:
            first, second = [asyncio.create_task(writes.execute(prepare, (i,))) for i in range(2)]
            await asyncio.sleep(0)
        await asyncio.wait_for(dispatched.wait(), 2)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        finish.set()
        assert await asyncio.wait_for(second, 2) == 1
        assert not writes.pending
    asyncio.run(exercise())


def test_pool_shutdown_allows_pending_transaction_to_finish(tmp_path):
    import sqlite3
    from contextlib import ExitStack, closing
    from solaire.web.platform_db import exam_db, exam_pool

    with ExitStack() as pending:
        with exam_pool(tmp_path):
            db = pending.enter_context(exam_db(tmp_path, connect, write=True))
            db.execute("CREATE TABLE pending (value INTEGER)")
            db.execute("INSERT INTO pending VALUES (42)")
        assert db.execute("SELECT value FROM pending").fetchone()[0] == 42
    with pytest.raises(sqlite3.ProgrammingError):
        db.execute("SELECT 1")
    with closing(connect(tmp_path)) as fresh:
        assert fresh.execute("SELECT value FROM pending").fetchone()[0] == 42


def test_private_review_and_live_attendance(web_client, opened_student_attempt):
    from tests.test_platform_student_api import _teacher_headers
    from solaire.web.papers.classroom import monitor
    student, attempt_id, publication, _ = opened_student_attempt
    teacher = _teacher_headers(web_client)
    live = f"/api/teacher/publications/{publication}/monitor"
    base = f"/api/student/attempts/{attempt_id}"
    assert web_client.post(base + "/heartbeat", headers=student).status_code == 200
    assert web_client.get(live, headers=student).status_code == 403
    with pytest.raises(PermissionError):
        monitor(default_platform_root(), {"role": "teacher", "id": "other"}, publication)
    assert web_client.get(live, headers=teacher).json()["items"][0]["seen_at"]
    book = "/api/student/mistakes"
    assert not web_client.get(book, headers=student).json()["items"]
    web_client.post(base + "/submit", headers=student, json={"answers":[]}).raise_for_status()
    assert web_client.get(live, headers=teacher).json()["items"][0]["status"] == "submitted"
    items = web_client.get(book, headers=student).json()["items"]
    assert len(items) == 2
    endpoint = book + "/" + items[0]["id"] + "?understood=true"
    assert web_client.post(endpoint, headers=student).json()["stage"] == 1
    assert web_client.post(endpoint, headers=student).json()["stage"] == 1
    assert web_client.post(book + "/unknown?understood=true", headers=student).status_code == 403


def test_images_only_in_authorized_review(web_client, opened_student_attempt):
    from io import BytesIO
    import base64
    from PIL import Image
    headers, attempt_id, _, _ = opened_student_attempt
    buf = BytesIO()
    Image.new("RGB", (800, 600), "blue").save(buf, format="PNG")
    image = {"data_url": "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()}
    answers = [{"question_id": "math/q1", "answer": "A", "images": [image]}]
    base = f"/api/student/attempts/{attempt_id}"
    view = f"/api/student/result-image?attempt_id={attempt_id}&question_id=math/q1&index=0"
    assert web_client.post(base + "/answers", headers=headers, json={"answers": answers}).status_code == 200
    assert web_client.get(view, headers=headers).status_code == 404
    assert web_client.post(base + "/submit", headers=headers, json={"answers": answers}).status_code == 200
    detail = web_client.get("/api/student/results?attempt_id=" + attempt_id, headers=headers).json()["results"][0]
    assert detail["answers"][0]["image_count"] == 1 and "data_url" not in str(detail)
    assert Image.open(BytesIO(web_client.get(view, headers=headers).content)).size == (360, 270)
    assert web_client.get(view.replace(attempt_id, "other"), headers=headers).status_code == 404


def test_duplicate_submit_idempotent_and_preserves_score(web_client, opened_student_attempt):
    headers, attempt_id, _, _ = opened_student_attempt
    url = f"/api/student/attempts/{attempt_id}/submit"

    # First submit with correct answers
    first = web_client.post(
        url,
        headers=headers,
        json={"answers": [{"question_id": "math/q1", "answer": "A"}, {"question_id": "math/q2", "answer": "B"}]},
    )
    assert first.status_code == 200
    resp1 = first.json()
    assert resp1["attempt"]["submitted_answers_accepted"] is True
    assert resp1["attempt"]["status"] == "submitted"
    assert resp1["attempt"]["score"] == 10
    original_answers = _answer_rows(attempt_id)

    # Second submit with different answers must be rejected with accepted=False
    second = web_client.post(
        url,
        headers=headers,
        json={"answers": [{"question_id": "math/q1", "answer": "C"}, {"question_id": "math/q2", "answer": "D"}]},
    )
    assert second.status_code == 200
    resp2 = second.json()
    assert resp2["attempt"]["submitted_answers_accepted"] is False
    assert resp2["attempt"]["score"] == 10

    # Saved answers in database must remain exactly the first submission's answers
    after_answers = _answer_rows(attempt_id)
    assert after_answers == original_answers
    assert [json.loads(r["answer_payload"])["answer"] for r in after_answers] == ["A", "B"]


def test_lost_ack_stale_tab_and_versioned_submission(web_client, opened_student_attempt):
    headers, attempt_id, pub, _ = opened_student_attempt
    url = f"/api/student/attempts/{attempt_id}/"

    def post(route, body):
        return web_client.post(url + route, headers=headers, json=body)

    img = {"name": "one", "mime_type": "image/png", "data_url": "data:image/png;base64,AAAA"}
    legacy = {"answers": [{"question_id": "math/q1", "answer": "B", "images": [img]}]}
    assert post("answers", legacy).json()["draft_revision"] == 1
    update = {"base_revision": 1, "answers": [{"question_id": "math/q1", "answer": "A"}]}
    assert post("answers", update).json()["draft_revision"] == 2
    rows = _answer_rows(attempt_id)
    assert post("answers", update).json()["draft_revision"] == 2
    assert post("answers", legacy).status_code == 409
    assert post("answers", {**legacy, "base_revision": 1}).status_code == 409
    assert post("submit", {**legacy, "base_revision": 1}).status_code == 409
    assert _answer_rows(attempt_id) == rows
    reopened = web_client.post(f"/api/student/publications/{pub}/start", headers=headers).json()
    assert reopened["attempt"]["draft_revision"] == 2
    assert reopened["saved_answers"] == [{"question_id": "math/q1", "answer": "A", "images": [img]}]
    assert post("answers", {"base_revision": 2, "answers": [
        {"question_id": "math/q1", "answer": "A", "images": []},
        {"question_id": "math/q2", "answer": "B"}]}).json()["draft_revision"] == 3
    assert post("submit", {"base_revision": 3}).json()["attempt"]["score"] == 10
    assert post("submit", {"base_revision": 3}).json()["attempt"]["submitted_answers_accepted"] is False
    assert "images" not in json.loads(_answer_rows(attempt_id)[0]["answer_payload"])


def test_concurrent_save_rejected_after_submit(web_client, opened_student_attempt, monkeypatch):
    headers, attempt_id, _, tmp_path = opened_student_attempt
    root = default_platform_root()
    user = _db_user("student")
    orig_prepare = answer_batches._prepare_answer_mutations
    submitted = False

    def submit_while_preparing(*args, **kwargs):
        nonlocal submitted
        if not submitted:
            submitted = True
            student_service.submit_student_attempt(
                root,
                tmp_path,
                attempt_id=attempt_id,
                user=user,
                answers=[{"question_id": "math/q1", "answer": "A"}, {"question_id": "math/q2", "answer": "B"}],
            )
        return orig_prepare(*args, **kwargs)

    monkeypatch.setattr(answer_batches, "_prepare_answer_mutations", submit_while_preparing)

    stale_save = web_client.post(
        f"/api/student/attempts/{attempt_id}/answers",
        headers=headers,
        json={"answers": [{"question_id": "math/q1", "answer": "WRONG"}]},
    )
    assert stale_save.status_code == 400
    assert stale_save.json()["detail"] == "Attempt already submitted"

    rows = _answer_rows(attempt_id)
    assert [json.loads(r["answer_payload"])["answer"] for r in rows] == ["A", "B"]
    assert [r["score"] for r in rows] == [5, 5]


def test_timeout_submit_time_spent_clamped(opened_student_attempt):
    headers, attempt_id, _, tmp_path = opened_student_attempt
    root = default_platform_root()
    user = _db_user("student")

    # Set started_at to 3 hours ago, and time_limit_minutes to 60
    with connect(root) as con:
        con.execute(
            """
            UPDATE student_attempts
            SET started_at = datetime('now', '-180 minutes')
            WHERE id = ?
            """,
            (attempt_id,),
        )
        con.execute(
            """
            UPDATE exam_publications
            SET time_limit_minutes = 60
            WHERE id = (SELECT publication_id FROM student_attempts WHERE id = ?)
            """,
            (attempt_id,),
        )

    result = student_service.submit_student_attempt(
        root,
        tmp_path,
        attempt_id=attempt_id,
        user=user,
        answers=[{"question_id": "math/q1", "answer": "A"}],
    )
    assert result["submitted_answers_accepted"] is False
    assert result["score"] == 0
    # time_spent_seconds must be clamped to 60 * 60 = 3600
    assert result["time_spent_seconds"] == 3600


def test_server_seals_only_saved_work_at_publication_close(opened_student_attempt):
    from solaire.web.papers.deadline_worker import seal_due
    from solaire.web.papers.exam_timing import _remaining_seconds
    from datetime import UTC, datetime, timedelta

    _, attempt_id, _, project = opened_student_attempt
    root = default_platform_root()
    user = _db_user("student")
    now = datetime.now(UTC)
    for minutes in (0, 45):
        assert 299 <= _remaining_seconds(dict(started_at=now.isoformat(), time_limit_minutes=minutes,
            end_at=(now + timedelta(minutes=5)).isoformat())) <= 300
    student_service.save_student_answers(root, project, attempt_id=attempt_id, user=user,
        answers=[{"question_id": "math/q1", "answer": "A"}])
    with connect(root) as db:
        db.execute("UPDATE exam_publications SET end_at=? WHERE id=(SELECT publication_id FROM student_attempts WHERE id=?)",
                   ((now - timedelta(seconds=1)).isoformat(), attempt_id))
    assert seal_due(root, project) == 1
    assert seal_due(root, project) == 0
    result = student_service.submit_student_attempt(root, project, attempt_id=attempt_id, user=user,
        answers=[{"question_id": "math/q1", "answer": "B"}])
    assert result["score"] == 5
    assert not result["submitted_answers_accepted"]


def test_blank_answers_auto_release_scored_zero(web_client, opened_student_attempt):
    headers, attempt_id, _, _ = opened_student_attempt
    url = f"/api/student/attempts/{attempt_id}/submit"

    # Submit completely blank paper
    res = web_client.post(url, headers=headers, json={"answers": []})
    assert res.status_code == 200
    data = res.json()
    assert data["attempt"]["submitted_answers_accepted"] is True
    assert data["attempt"]["score"] == 0
    assert data["attempt"]["max_score"] == 10
    assert data["attempt"]["show_results"] is True

    rows = _answer_rows(attempt_id)
    assert len(rows) == 2
    for row in rows:
        assert row["score"] == 0
        assert row["grading_status"] == "auto_scored"


def test_incremental_delta_save_merges_with_existing(web_client, opened_student_attempt):
    headers, attempt_id, _, _ = opened_student_attempt
    url = f"/api/student/attempts/{attempt_id}/answers"

    # Save q1 only
    r1 = web_client.post(url, headers=headers, json={"answers": [{"question_id": "math/q1", "answer": "A"}]})
    assert r1.status_code == 200
    assert r1.json()["answer_count"] == 1

    # Save q2 only
    r2 = web_client.post(url, headers=headers, json={"answers": [{"question_id": "math/q2", "answer": "B"}]})
    assert r2.status_code == 200
    assert r2.json()["answer_count"] == 1

    # Check database: both q1 and q2 exist
    saved = _saved_answer_payloads(default_platform_root(), attempt_id)
    assert len(saved) == 2
    assert {s["question_id"]: s["answer"] for s in saved} == {"math/q1": "A", "math/q2": "B"}

    # Clear q1 by saving empty answer
    r3 = web_client.post(url, headers=headers, json={"answers": [{"question_id": "math/q1", "answer": ""}]})
    assert r3.status_code == 200
    saved_after = _saved_answer_payloads(default_platform_root(), attempt_id)
    assert len(saved_after) == 1
    assert saved_after[0]["question_id"] == "math/q2"


def test_batch_size_counts_escaped_unicode_and_nested_fields(monkeypatch):
    answers = [{"question_id": "q", "answer": "x", "extra": {"nested": [("中" + chr(10) + chr(92) + chr(34))] * 20}}]
    exact = len(json.dumps(answers, ensure_ascii=False).encode("utf-8"))
    monkeypatch.setattr(answer_batches, "MAX_ANSWER_BATCH_BYTES", exact)
    answer_batches._validate_answer_batch(answers, {"q"})
    monkeypatch.setattr(answer_batches, "MAX_ANSWER_BATCH_BYTES", exact - 1)
    with pytest.raises(ValueError, match="payload is too large"):
        answer_batches._validate_answer_batch(answers, {"q"})


@pytest.mark.parametrize("operation", ["save", "submit"])
def test_student_deactivated_before_write_is_rechecked(web_client, opened_student_attempt, monkeypatch, operation):
    headers, attempt_id, _, _ = opened_student_attempt
    root = default_platform_root()
    module = answer_batches if operation == "save" else student_service
    original = module._prepare_answer_mutations
    def deactivate(*args, **kwargs):
        rows = original(*args, **kwargs)
        with connect(root) as con:
            con.execute("UPDATE students SET status = 'inactive' WHERE user_id = ?", (_db_user("student")["id"],))
        return rows
    monkeypatch.setattr(module, "_prepare_answer_mutations", deactivate)
    endpoint = "answers" if operation == "save" else "submit"
    result = web_client.post(
        f"/api/student/attempts/{attempt_id}/{endpoint}", headers=headers,
        json={"answers": [{"question_id": "math/q1", "answer": "A"}]},
    )
    assert result.status_code == 403
    assert _answer_rows(attempt_id) == []
