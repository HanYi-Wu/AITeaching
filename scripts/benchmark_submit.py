"""Repeat the 50+3 submission workload on loopback only. No HA, SSH or live data."""
import json
import math
import os
import socket
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path

import uvicorn
from benchmark_classroom import seed, shared_link


def answer(n, i, j):
    return "ABCD"[(i // (4 ** (j % 3)) + j + n) % 4]


def copies(db):
    """Use distinct publications so neither retries nor old receipts count as successes."""
    for n in range(8):
        key = f"r{n}"
        db.execute("""INSERT INTO paper_records(id,exam_id,title,subject,delivery_mode,owner_teacher_id,
                      school_id,created_at,updated_at)
                      SELECT ?||id,?||id,?||id,subject,delivery_mode,owner_teacher_id,school_id,created_at,updated_at
                      FROM paper_records WHERE id LIKE 'g%'""", (key, key, key))
        db.execute("""INSERT INTO exam_publications(id,paper_id,teacher_id,title,status,created_at,updated_at)
                      SELECT ?||id,?||paper_id,teacher_id,?||id,status,created_at,updated_at
                      FROM exam_publications WHERE id LIKE 'g%'""", (key, key, key))
        db.execute("""INSERT INTO publication_classes SELECT ?||id,id FROM classes""", (key,))
        db.execute("""INSERT INTO student_attempts(id,publication_id,student_id,question_payload_json,
                      answer_key_json,question_payload_version)
                      SELECT ?||id,?||publication_id,student_id,question_payload_json,answer_key_json,
                      question_payload_version FROM student_attempts WHERE id LIKE 's%'""", (key, key))


def verify(db):
    for n in range(8):
        for i in range(50):
            attempt = f"r{n}s{i}"
            rows = db.execute("SELECT question_id,answer_payload FROM student_answers WHERE attempt_id=?", (attempt,))
            answers = {key: json.loads(value)["answer"] for key, value in rows}
            assert answers == {f"q{j}": answer(n, i, j) for j in range(20)}, attempt
            assert db.execute("""SELECT 1 FROM student_attempts WHERE id=? AND student_id=? AND publication_id=?
                              AND status='submitted' AND grading_completed_at IS NOT NULL AND max_score=100
                              AND score=?""", (attempt, f"s{i}", f"r{n}g{i%3}", 5 * list(answers.values()).count("A"))).fetchone()
    assert db.execute("PRAGMA quick_check").fetchone()[0] == "ok"


def metrics(values):
    ordered = sorted(values)
    return [round(ordered[k] * 1000) for k in (len(ordered) // 2, math.ceil(len(ordered) * .95) - 1, -1)]


def exercise(users, port):
    clients = [HTTPConnection("127.0.0.1", port, timeout=30) for _ in range(53)]
    headers = [users[f"s{i}" if i < 50 else f"t{i-50}"] | {"Content-Type": "application/json"} for i in range(53)]

    def call(i, path, data=None):
        body = None if data is None else json.dumps(data, separators=(",", ":")).encode()
        clients[i].request("GET" if body is None else "POST", path, body=body, headers=headers[i])
        reply = clients[i].getresponse()
        assert reply.status == 200, (path, reply.status)
        return json.loads(reply.read())

    def monitor(n, i):
        call(i, f"/api/teacher/publications/r{n}g{i-50}/monitor")

    def warm(n, i):
        if i >= 50:
            return monitor(n, i)
        paper = call(i, f"/api/student/publications/r{n}g{i%3}/start", {})
        assert len(paper["questions"]) == 20 and paper["attempt"]["id"] == f"r{n}s{i}"
        assert paper["attempt"]["draft_revision"] == 0 and paper["attempt"]["atomic_text_submit"]

    def trial(n, i):
        items = [{"question_id": f"q{j}", "answer": answer(n, i, j)} for j in range(20)]
        url = f"/api/student/attempts/r{n}s{i}/"
        gate.wait()
        if i >= 50:
            monitor(n, i)
            return time.perf_counter() - stamp[0]
        data = {"base_revision": 0, "answers": items}
        if n >= 4:
            draft = call(i, url + "answers", data)
            assert draft["draft_revision"] == 1 and draft["answer_count"] == 20
            data = {"base_revision": 1}
        receipt = call(i, url + "submit", data)["attempt"]
        elapsed = time.perf_counter() - stamp[0]
        assert receipt["status"] == "submitted" and receipt["submitted_answers_accepted"]
        assert receipt["score"] == 5 * sum(x["answer"] == "A" for x in items)
        return elapsed

    late = 0
    try:
        with ThreadPoolExecutor(53) as pool:
            for n in range(8):
                list(pool.map(warm, [n] * 53, range(53)))
            for n in range(8):
                stamp = []
                gate = threading.Barrier(53, action=lambda: stamp.append(time.perf_counter()), timeout=15)
                times = list(pool.map(trial, [n] * 53, range(53)))
                missed = sum(t > 3 for t in times[:50])
                late += missed
                print(n % 4 + 1, "combined" if n < 4 else "two", "ms p50/p95/max", metrics(times[:50]),
                      "teachers", metrics(times[50:]), "late", missed, flush=True)
    finally:
        for client in clients:
            client.close()
    return late


def main():
    if not __debug__:
        raise SystemExit("Run without -O: verification requires assertions")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    with tempfile.TemporaryDirectory(prefix="or53-") as tmp, socket.socket() as sock:
        for key in tuple(os.environ):
            if key.startswith(("EH_", "SOLAIRE_")) or key.endswith("_API_KEY"):
                os.environ.pop(key)
        os.environ.update(EH_DATA_ROOT=tmp, SOLAIRE_USER_CONFIG_DIR=tmp + "/config", SOLAIRE_PUBLIC_MODE="1",
                          SOLAIRE_PROJECT_ROOT=tmp + "/workspace", SOLAIRE_BIND_PROJECT_FROM_ENV="1",
                          EH_DAILY_BACKUP="0", EH_UPDATE_CHECK_ENABLED="0", EH_EXAM_POOL="1",
                          EH_OCR_WORKER="0", EH_PRESENCE_STORE="sqlite")
        from solaire.web.application import create_app
        from solaire.web.platform_db import connect, default_platform_root

        root = Path(tmp) / "platform"
        assert default_platform_root().resolve() == root.resolve()
        users = seed(root, 50, teachers=3)
        with closing(connect(root)) as db, db:
            copies(db)
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(shared_link(create_app(), 50), access_log=False,
                                               log_level="error", timeout_keep_alive=30))
        worker = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        worker.start()
        try:
            deadline = time.monotonic() + 60
            while not server.started:
                if not worker.is_alive() or time.monotonic() > deadline:
                    raise RuntimeError("Local test server unavailable")
                time.sleep(.01)
            late = exercise(users, sock.getsockname()[1])
        finally:
            server.should_exit = True
            worker.join(timeout=30)
        with closing(connect(root)) as db:
            verify(db)
        print("Loopback only: 400 submissions checked, over 3 seconds:", late)
        if late:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
