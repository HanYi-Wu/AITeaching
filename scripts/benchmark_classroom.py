"""Isolated classroom load trial. No option for targeting a live server or real data."""
import argparse
import asyncio
import json
import math
import os
import socket
import ssl
import tempfile
import threading
import time
from collections import Counter, defaultdict
from contextlib import AsyncExitStack, closing
from pathlib import Path

import httpx
import uvicorn


def shared_link(app, mbps):
    """Pace ASGI payloads in BOTH directions against one budget (not a TCP emulator)."""
    available = 0.0

    async def throttle(message):
        nonlocal available
        size = len(message.get("body", b""))
        if size:
            now = time.monotonic()
            available = max(now, available) + 8*size/(1_000_000*mbps)
            await asyncio.sleep(available-now)

    async def proxy(scope, receive, send):
        if scope["type"] != "http":
            return await app(scope, receive, send)

        async def incoming():
            message = await receive()
            await throttle(message)
            return message

        async def outgoing(message):
            await throttle(message)
            await send(message)

        await app(scope, incoming, outgoing)

    return proxy


def seed(root, size):
    from solaire.web.auth_service import create_session, utc_now
    from solaire.web.platform_db import connect, init_platform_db

    init_platform_db(root)
    stamp = utc_now()
    questions = [{"question_id": f"q{i}", "type": "single_choice", "section_id": "选择题",
                  "content": f"计算 {i} + 1 的值。", "score_per_item": 5,
                  "options": {"A": str(i+1), "B": str(i), "C": "0", "D": "-1"}} for i in range(20)]
    keys = {q["question_id"]: "A" for q in questions}
    people = [f"t{i}" for i in range(5)] + [f"s{i}" for i in range(size)]
    with closing(connect(root)) as db, db:
        db.execute("INSERT INTO schools(id,name,created_at,updated_at) VALUES ('sch','test',?,?)", (stamp, stamp))
        db.executemany("""INSERT INTO users(id,school_id,role,username,password_hash,display_name,created_at,updated_at)
                          VALUES (?,'sch',?,?,'disabled',?,?,?)""",
                       [(u, "teacher" if u.startswith("t") else "student", u, u, stamp, stamp) for u in people])
        for i in range(5):
            group = f"g{i}"
            db.execute("INSERT INTO classes(id,school_id,name,created_at,updated_at) VALUES (?,'sch',?,?,?)",
                       (group, group, stamp, stamp))
            db.execute("INSERT INTO teacher_class_assignments(teacher_id,class_id,subject) VALUES (?,?,'math')",
                       (f"t{i}", group))
            db.execute("""INSERT INTO paper_records(id,exam_id,title,subject,delivery_mode,owner_teacher_id,
                       school_id,created_at,updated_at) VALUES (?,?,?,'math','online',?,'sch',?,?)""",
                       (group, group, group, f"t{i}", stamp, stamp))
            db.execute("""INSERT INTO exam_publications(id,paper_id,teacher_id,title,status,created_at,updated_at)
                       VALUES (?,?,?,?,'published',?,?)""", (group, group, f"t{i}", group, stamp, stamp))
            db.execute("INSERT INTO publication_classes VALUES (?,?)", (group, group))
        for i in range(size):
            u, group = f"s{i}", f"g{i%5}"
            db.execute("""INSERT INTO students(id,school_id,user_id,student_no,display_name,created_at,updated_at)
                          VALUES (?,'sch',?,?,?,?,?)""", (u, u, u, u, stamp, stamp))
            db.execute("INSERT INTO class_students VALUES (?,?)", (group, u))
            db.execute("""INSERT INTO student_attempts(id,publication_id,student_id,question_payload_json,
                          answer_key_json,question_payload_version) VALUES (?,?,?,?,?,3)""",
                       (u, group, u, json.dumps(questions), json.dumps(keys)))
    return {u: {"Authorization": "Bearer " + create_session(root, u)} for u in people}


async def exercise(address, users, opts):
    durations, errors, traffic = defaultdict(list), Counter(), Counter()
    async with AsyncExitStack() as stack:
        # Each user has their own persistent connection. Sharing a 205-socket pool
        # benchmarks the client's idle socket search rather than classroom traffic.
        context = ssl.create_default_context()
        clients = {u: await stack.enter_async_context(httpx.AsyncClient(
            base_url=address, trust_env=False, verify=context, timeout=45, headers=headers,
            limits=httpx.Limits(max_connections=3, keepalive_expiry=max(1, opts.keep_alive-1))
        )) for u, headers in users.items()}
        started = time.perf_counter()
        async def request(name, user, path, body=None, delay=0):
            await asyncio.sleep(delay)
            before = time.perf_counter()
            try:
                response = await clients[user].request("GET" if body is None else "POST", path, json=body)
                traffic["down"] += response.num_bytes_downloaded
                traffic["up"] += len(response.request.content)
                if response.status_code != 200:
                    errors[f"{name}:{response.status_code}"] += 1
            except httpx.HTTPError as exc:
                errors[f"{name}:{type(exc).__name__}"] += 1
            durations[name].append((time.perf_counter() - before) * 1000)

        def teachers():
            return [request("monitor", f"t{i}", f"/api/teacher/publications/g{i}/monitor") for i in range(5)]

        students = range(opts.students)
        await asyncio.gather(*teachers(), *(request("start", f"s{i}", f"/api/student/publications/g{i%5}/start", {})
                                             for i in students))
        base = time.perf_counter()
        for n in range(opts.rounds):
            batch = teachers()
            for i in students:
                offset = opts.interval*i/opts.students
                path = f"/api/student/attempts/s{i}/"
                batch.append(request("save", f"s{i}", path+"answers",
                                     {"answers": [{"question_id": f"q{n%20}", "answer": "A"}]}, offset))
                if (i+n) % 5 == 0:
                    batch.append(request("heartbeat", f"s{i}", path+"heartbeat", {}, offset))
            await asyncio.gather(*batch)
            await asyncio.sleep(max(0, base + (n+1)*opts.interval - time.perf_counter()))
        saving = time.perf_counter() - base
        await asyncio.gather(*teachers(), *(request("submit", f"s{i}", f"/api/student/attempts/s{i}/submit", {})
                                             for i in students))
    stats = {}
    for name, samples in durations.items():
        ordered = sorted(samples)
        stats[name] = {"requests": len(samples), **{f"p{p}_ms": round(ordered[math.ceil(len(samples)*p/100)-1])
                                                  for p in (50, 95, 99)}}
    return dict(duration_s=round(time.perf_counter()-started, 2), save_stage_s=round(saving, 2),
                body_bytes=traffic, errors=errors, endpoints=stats)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--students", type=int, default=200)
    parser.add_argument("--rounds", type=int, default=4)
    parser.add_argument("--interval", type=float, default=5)
    parser.add_argument("--keep-alive", type=int, default=5)
    parser.add_argument("--mbps", type=int, default=50, help="aggregate HTTP body rate; 0 disables pacing")
    opts = parser.parse_args()
    if not (5 <= opts.students <= 200 and 1 <= opts.rounds <= 720 and 0 <= opts.interval <= 30
            and 1 <= opts.keep_alive <= 120 and 0 <= opts.mbps <= 1000):
        parser.error("Use 5–200 students, 1–720 rounds, 0–30 seconds interval")
    with tempfile.TemporaryDirectory(prefix="or-load-") as tmp, socket.socket() as sock:
        root = Path(tmp) / "platform"
        os.environ.update(EH_DATA_ROOT=tmp, SOLAIRE_PUBLIC_MODE="1", SOLAIRE_PROJECT_ROOT=tmp+"/workspace",
                          EH_PRESENCE_STORE="sqlite", EH_OCR_WORKER="0",
                          SOLAIRE_USER_CONFIG_DIR=tmp+"/config", EH_DAILY_BACKUP="0", EH_UPDATE_CHECK_ENABLED="0")
        from solaire.web.application import create_app
        from solaire.web.platform_db import connect
        users = seed(root, opts.students)
        sock.bind(("127.0.0.1", 0))
        addr = f"http://127.0.0.1:{sock.getsockname()[1]}"
        app = create_app()
        server = uvicorn.Server(uvicorn.Config(shared_link(app, opts.mbps) if opts.mbps else app,
                                              access_log=False, log_level="error",
                                              timeout_keep_alive=opts.keep_alive))
        worker = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        worker.start()
        try:
            while not server.started:
                if not worker.is_alive():
                    raise RuntimeError("Local test server unavailable")
                time.sleep(.01)
            report = asyncio.run(exercise(addr, users, opts))
        finally:
            server.should_exit = True
            worker.join(timeout=30)
        with closing(connect(root)) as db:
            correct = db.execute("""SELECT COUNT(*) FROM student_attempts WHERE status='submitted'
                                    AND grading_completed_at IS NOT NULL AND max_score=100 AND score=?""",
                                 (min(opts.rounds, 20)*5,)).fetchone()[0]
        print(json.dumps(dict(**vars(opts), **report, pool=os.getenv("EH_EXAM_POOL") == "1",
                              correct_submissions=correct), indent=2))
        if correct != opts.students or report["errors"]:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
