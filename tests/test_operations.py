import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

from solaire.web.management import operations
from solaire.web.management.rehearsal import verify_roundtrip
from solaire.web.platform_db import default_platform_root, init_platform_db, platform_db_path, SCHEMA_VERSION
from tests.test_platform_student_api import (
    _bootstrap_admin, _headers, _school_headers, _create_teacher_class_student, _write_online_exam, _teacher_headers,
)
from tools.release_verify.update_worker import _hold_reason


def test_receipt_estimate_only_uses_recent_successful_submissions(monkeypatch):
    measurement = operations.Measurements()
    route = "/api/student/attempts/{attempt_id}/submit"
    monkeypatch.setattr(operations.time, "monotonic", lambda: 10_000)
    monkeypatch.setattr(operations.classroom_pressure, "observe", lambda _: None)
    measurement.observe(None, route, 409, 9990)
    measurement.observe(None, route.replace("submit", "answers"), 200, 9990)
    for i in range(1, 5):
        measurement.observe(None, route, 200, 10000 - i / 10)
    assert measurement.submit_estimate() is None
    for i in range(5, 11):
        measurement.observe(None, route, 200, 10000 - i / 10)
    assert measurement.submit_estimate() == 900
    monkeypatch.setattr(operations.time, "monotonic", lambda: 11_801)
    assert measurement.submit_estimate() is None


def test_admin_backup_rehearsal_never_replaces_live_data(web_client):
    admin = _bootstrap_admin(web_client)
    headers = _headers(admin)
    url = "/api/admin/system/"
    root = default_platform_root()
    assert web_client.post(url+"backup?rehearse=true", headers=headers).status_code == 409
    assert web_client.post(url+"backup", headers=headers).json()["users"] == 1
    assert operations.snapshot(root, daily=True) is None
    school, _ = _school_headers(web_client, admin)
    assert web_client.get(url+"operations", headers=school).status_code == 403
    assert web_client.post(url+"backup", headers=school).status_code == 403
    rehearsal = web_client.post(url+"backup?rehearse=true", headers=headers).json()
    assert rehearsal["users"] == 1
    assert rehearsal["checked_tables"] >= 20 and rehearsal["rollback_schema"] == 21
    assert web_client.post(url+"backup", headers=headers).json()["users"] == 2
    status = web_client.get(url+"operations", headers=headers).json()
    assert status["copies"] == 1 and status["last"] and status["requests"] > 0
    assert status["active"] >= 1 and status["db_bytes"] > 0


def test_v21_upgrade_and_reversible_copy_with_new_answer(tmp_path):
    from scripts.benchmark_classroom import seed
    from solaire.web.platform_db import connect
    from solaire.web.papers.answer_batches import save_student_answers

    root = tmp_path / "synthetic"
    seed(root, 5)
    path = platform_db_path(root)
    blob = b"simulated paper scan" * 4096
    with closing(connect(root)) as db, db:
        db.execute("INSERT INTO attempt_scan_images VALUES('x','s0',1,'scan.png','image/png',?,?,?)",
                   (len(blob), blob, "2026-12-01T12:00:00Z"))
        db.execute("DROP TABLE attempt_draft_heads")
        db.execute("PRAGMA user_version=21")
        db.execute("UPDATE student_attempts SET status='in_progress',started_at='2026-12-01T12:00:00Z'")
        user = dict(db.execute("SELECT * FROM users WHERE id='s0'").fetchone())
    assert verify_roundtrip(path, tmp_path / "first")["source_schema"] == 21
    with closing(connect(root)) as original:
        assert original.execute("PRAGMA user_version").fetchone()[0] == 21
    init_platform_db(root)
    save_student_answers(root, tmp_path, attempt_id="s0", user=user, base_revision=0,
                         answers=[{"question_id": "q0", "answer": "A"}])
    assert verify_roundtrip(path, tmp_path / "second")["source_schema"] == 22
    with closing(connect(tmp_path / "second" / "rollback")) as back:
        assert back.execute("PRAGMA user_version").fetchone()[0] == 21
        assert back.execute("SELECT content FROM attempt_scan_images").fetchone()[0] == blob
        assert back.execute("SELECT count(*) FROM student_answers WHERE attempt_id='s0'").fetchone()[0] == 1
        assert back.execute("SELECT owner_teacher_id FROM paper_records WHERE id='g0'").fetchone()[0] == "t0"
    with closing(connect(root)) as db:
        assert db.execute("SELECT revision FROM attempt_draft_heads WHERE attempt_id='s0'").fetchone()[0] == 1


def test_exam_pressure_defers_work_but_does_not_wait_forever(monkeypatch):
    from collections import deque
    from types import SimpleNamespace
    from solaire.web import classroom_pressure as pressure

    now = [0]
    monkeypatch.setenv("EH_EXAM_POOL", "1")
    monkeypatch.setattr(pressure, "_recent", deque(maxlen=60))
    monkeypatch.setattr(pressure, "time", SimpleNamespace(monotonic=lambda: now[0],
                        sleep=lambda delay: now.__setitem__(0, now[0] + delay)))
    for _ in range(60):
        pressure.observe("/api/student/attempts/{attempt_id}/heartbeat")
    assert not pressure.busy()
    for _ in range(60):
        pressure.observe("/api/student/attempts/{attempt_id}/answers")
    assert pressure.busy()
    assert pressure.yield_to_students() and now[0] == 3
    monkeypatch.setattr(pressure, "busy", lambda: True)
    assert not pressure.yield_to_students() and now[0] == 18


def test_optional_modules_offline_do_not_block_student_save(web_client, tmp_path, monkeypatch):
    import httpx
    from solaire.web.papers import presence_store

    admin = _bootstrap_admin(web_client)
    school, _ = _school_headers(web_client, admin)
    class_id, account = _create_teacher_class_student(web_client, school)
    _write_online_exam(tmp_path)
    teacher = _teacher_headers(web_client)
    paper = web_client.get("/api/papers", headers=teacher).json()["papers"][0]
    pub = web_client.post(f"/api/papers/{paper['paper_id']}/publish", json={"class_ids": [class_id]},
                          headers=teacher).json()["publication"]
    student = _headers(web_client.post("/api/auth/login", json=account).json()["token"])
    attempt = web_client.post(f"/api/student/publications/{pub['id']}/start", headers=student).json()["attempt"]

    def unavailable(*args, **kwargs):
        raise httpx.ConnectError("simulated offline")

    monkeypatch.setenv("EH_OCR_WORKER", "1")
    monkeypatch.setenv("EH_PRESENCE_STORE", "mysql")
    monkeypatch.setattr(httpx, "get", unavailable)
    monkeypatch.setattr(presence_store, "_retry_at", 0)
    monkeypatch.setattr(presence_store, "_connect", unavailable)
    status = web_client.get("/api/admin/system/operations", headers=_headers(admin)).json()
    assert status["ocr"]["mode"] == "unavailable" and status["presence"] == "fallback"
    url = f"/api/student/attempts/{attempt['id']}/"
    assert "submit_estimate_ms" in web_client.post(url+"heartbeat", headers=student).json()
    assert web_client.post(url+"answers", headers=student, json={"base_revision": 0,
        "answers": [{"question_id": "math/q1", "answer": "A"}]}).json()["draft_revision"] == 1
    assert web_client.post(url+"submit", headers=student, json={"base_revision": 1}).status_code == 200


def test_db_upgrade_preserves_accounts_and_snapshots_before_upgrade(web_client):
    admin = _bootstrap_admin(web_client)
    root = default_platform_root()
    path = platform_db_path(root)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DROP TABLE agent_organizer_undo")
        db.execute("DROP TABLE student_review_signals")
        db.execute("PRAGMA user_version=19")
    init_platform_db(root)
    init_platform_db(root)
    backups = list((path.parent / "backups").glob(f"platform-before-v{SCHEMA_VERSION}-*.db"))
    assert len(backups) == 1
    with closing(sqlite3.connect(backups[0])) as before, closing(sqlite3.connect(path)) as upgraded:
        assert before.execute("PRAGMA user_version").fetchone()[0] == 19
        assert upgraded.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        for table in ("agent_organizer_undo", "student_review_signals"):
            assert upgraded.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    assert web_client.get("/api/admin/system/operations", headers=_headers(admin)).status_code == 200


def test_exam_guard_open_attempt_and_timed_window(web_client, tmp_path):
    school, _ = _school_headers(web_client, _bootstrap_admin(web_client))
    class_id, account = _create_teacher_class_student(web_client, school)
    _write_online_exam(tmp_path)
    teacher = _teacher_headers(web_client)
    paper = web_client.get("/api/papers", headers=teacher).json()["papers"][0]
    pub = web_client.post(f"/api/papers/{paper['paper_id']}/publish", json={"class_ids": [class_id]}, headers=teacher).json()["publication"]
    path = platform_db_path(default_platform_root())
    now = datetime.now(UTC)
    assert _hold_reason(path, now) is None
    student = _headers(web_client.post("/api/auth/login", json=account).json()["token"])
    assert web_client.post(f"/api/student/publications/{pub['id']}/start", headers=student).status_code == 200
    assert _hold_reason(path, now) == "waiting_for_exam"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE student_attempts SET status='submitted'")
        db.execute("UPDATE exam_publications SET start_at=?, end_at=?",
                   (now.isoformat(), (now+timedelta(minutes=1)).isoformat()))
    assert _hold_reason(path, now) == "waiting_for_exam"
    assert _hold_reason(path, now+timedelta(minutes=1)) is None
