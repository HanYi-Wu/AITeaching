"""Temporary local classroom. No live database, production configuration or remote host."""
import argparse
from contextlib import closing
import os
from pathlib import Path
import secrets
import sys
from tempfile import TemporaryDirectory


def preview(directory: Path, password: str):
    repo = Path(__file__).resolve().parents[1]
    dist = repo / "web" / "dist"
    if not (dist / "index.html").is_file():
        raise SystemExit("先执行 npm --prefix web run build")
    for key in tuple(os.environ):
        if key.startswith(("EH_", "SOLAIRE_", "OPENAI_", "ANTHROPIC_", "DEEPSEEK_")) or key.endswith("_API_KEY"):
            os.environ.pop(key)
    workspace = directory / "workspace"
    workspace.mkdir()
    os.environ.update(EH_DATA_ROOT=str(directory), SOLAIRE_USER_CONFIG_DIR=str(directory / "config"),
                      SOLAIRE_PROJECT_ROOT=str(workspace), SOLAIRE_BIND_PROJECT_FROM_ENV="1", SOLAIRE_PUBLIC_MODE="1",
                      EH_DAILY_BACKUP="0", EH_EXAM_POOL="1", EH_UPDATE_CHECK_ENABLED="0",
                      EH_OCR_LOW_MEMORY="1", EH_PRESENCE_STORE="sqlite")
    sys.path.insert(0, str(repo / "src"))
    from benchmark_classroom import seed
    from fastapi.staticfiles import StaticFiles
    from solaire.web.application import create_app
    from solaire.web.auth_service import hash_password, utc_now
    from solaire.web.platform_db import connect, default_platform_root, ensure_teacher_default_folder
    from solaire.web.project_layout import ensure_project_layout
    ensure_project_layout(workspace)
    root = default_platform_root()
    seed(root, 200, sessions=False)
    with closing(connect(root)) as db, db:
        stamp = utc_now()
        for role in ("admin", "school"):
            db.execute("""INSERT INTO users(id,school_id,role,username,password_hash,display_name,created_at,updated_at)
                          VALUES(?,?,?,?,'disabled',?,?,?)""",
                       (role, None if role == "admin" else "sch", role, role, role, stamp, stamp))
        db.execute("UPDATE users SET password_hash=?,teacher_guide_step=8", (hash_password(password),))
        for i in range(5):
            ensure_teacher_default_folder(db, f"t{i}")
            db.execute("INSERT INTO teacher_subjects(id,teacher_id,subject) VALUES(?,?,'math')", (f"sub{i}", f"t{i}"))
        db.execute("""UPDATE paper_records SET exam_id='adaptive/' || id, status='published',
                      folder_id='paper-default-' || owner_teacher_id, title='课堂练习 · ' || id""")
        db.execute("UPDATE exam_publications SET folder_id='paper-default-' || teacher_id, title='课堂练习 · ' || id")
        # Mixed questions exercise image uploads and teacher grading in the preview.
        db.execute("""UPDATE student_attempts SET question_payload_json =
            json_set(question_payload_json, '$[19].type', 'short_answer', '$[19].content', '请上传解题步骤或输入文字。',
                     '$[19].options', json('{}')) WHERE publication_id='g0'""")
    app = create_app()
    app.mount("/", StaticFiles(directory=dist, html=True), name="preview")
    return app


def main():
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--check", action="store_true", help="run four-role smoke checks and exit")
    check = args.parse_args().check
    password = secrets.token_hex(6)
    with TemporaryDirectory(prefix="or20-preview-") as folder:
        app = preview(Path(folder), password)
        if check:
            from fastapi.testclient import TestClient
            with TestClient(app) as client:
                assert client.get("/").status_code == 200
                for name, role in [("admin", "admin"), ("school", "school"), ("t0", "teacher"), ("s0", "student")]:
                    data = client.post("/api/auth/login", json={"username": name, "password": password}).json()
                    headers = {"Authorization": "Bearer " + data["token"]}
                    assert client.get("/api/auth/me", headers=headers).json()["user"]["role"] == role
                    if name == "t0":
                        teacher = headers
                        papers = client.get("/api/papers", headers=headers).json()["papers"]
                        assert [p["paper_id"] for p in papers] == ["g0"]
                start = client.post("/api/student/publications/g0/start", headers=headers).json()
                assert start["attempt"]["draft_revision"] == 0 and start["questions"][-1]["type"] == "short_answer"
                from benchmark_classroom import sample_photo
                import base64
                photo = sample_photo()
                content = base64.b64decode(photo["data_url"].split(",")[1])
                url = "/api/student/attempts/s0/"
                answers = [{"question_id": f"q{i}", "answer": "A"} for i in range(19)]
                written = client.post(url + "answers", headers=headers, json={"base_revision": 0, "answers": answers})
                assert written.json()["draft_revision"] == 1
                upload = client.post(url + "answer-images", headers=headers,
                                     data={"question_id": "q19", "base_revision": 1},
                                     files={"files": ("paper.png", content, "image/png")})
                assert upload.json()["draft_revision"] == 2
                result = client.post(url + "submit", headers=headers, json={"base_revision": 2}).json()
                assert result["attempt"]["submitted_answers_accepted"] and not result["attempt"]["results_released"]
                submissions = client.get("/api/papers/g0/submissions", headers=teacher).json()["submissions"]
                row = next(s for s in submissions if s["attempt_id"] == "s0")
                assert any(a["question_id"] == "q19" and a["images"][0]["data_url"] == photo["data_url"]
                           for a in row["answers"])
                # No model or OCR on this path. Manual review must work independently.
                grading = "/api/papers/g0/attempts/s0/"
                saved = client.patch(grading + "answers/q19/grade", headers=teacher,
                                     json={"score": 4, "feedback": "步骤清楚"})
                assert saved.status_code == 200, saved.status_code
                released = client.post(grading + "complete-grading", headers=teacher)
                assert released.status_code == 200, released.status_code
                results = client.get("/api/student/results?attempt_id=s0", headers=headers).json()["results"]
                assert results[0]["score"] == 99 and results[0]["max_score"] == 100
                print("Local preview: four roles, photo, submission, manual grading and student result OK")
            return
        import uvicorn
        print("http://127.0.0.1:5192/  临时模拟数据，退出后不保留。")
        print("admin / school / t0–t4 / s0–s199；本次统一密码：", password, flush=True)
        uvicorn.run(app, host="127.0.0.1", port=5192, access_log=False, timeout_keep_alive=30)


if __name__ == "__main__":
    main()
