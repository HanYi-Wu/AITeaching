import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

from solaire.web.management import operations
from solaire.web.platform_db import default_platform_root, init_platform_db, platform_db_path, SCHEMA_VERSION
from tests.test_platform_student_api import (
    _bootstrap_admin, _headers, _school_headers, _create_teacher_class_student, _write_online_exam, _teacher_headers,
)
from tools.release_verify.update_worker import _hold_reason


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
    assert web_client.post(url+"backup?rehearse=true", headers=headers).json()["users"] == 1
    assert web_client.post(url+"backup", headers=headers).json()["users"] == 2
    status = web_client.get(url+"operations", headers=headers).json()
    assert status["copies"] == 1 and status["last"] and status["requests"] > 0
    assert status["active"] >= 1 and status["db_bytes"] > 0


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
