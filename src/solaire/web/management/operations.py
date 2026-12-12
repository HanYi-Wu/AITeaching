"""Bounded, process-local measurements and rotating, private SQLite backups."""
import asyncio
import logging
import os
import shutil
import sqlite3
import tempfile
import threading
import time
from collections import deque
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request

from solaire.web.auth_api import current_platform_user, require_platform_root
from solaire.web.platform_db import default_platform_root, platform_db_path
from solaire.web.school_routes.common import _require_admin

router = APIRouter()
_lock = threading.Lock()


class Measurements:
    def __init__(self):
        self.guard = threading.Lock()
        self.samples = deque(maxlen=2000)
        self.users = {}
        self.prune_at = 0

    def observe(self, user, route, status, started):
        now = time.monotonic()
        with self.guard:
            if now >= self.prune_at:
                self.users = {u: t for u, t in self.users.items() if t >= now - 300}
                self.prune_at = now + 60
            if user and user.get("id"):
                self.users[user["id"]] = now
            self.samples.append((now, route, status, round((now-started)*1000)))

    def snapshot(self):
        cutoff = time.monotonic() - 300
        with self.guard:
            self.users = {u: t for u, t in self.users.items() if t >= cutoff}
            recent = [r for r in self.samples if r[0] >= cutoff]
            durations = sorted(r[3] for r in recent)
            failures = [{"route": route, "status": status} for _, route, status, _ in recent if status >= 500]
            return {"active": len(self.users), "requests": len(recent),
                    "p95_ms": durations[(len(durations)*95-1)//100] if durations else None,
                    "server_errors": len(failures), "errors": failures[-5:][::-1]}


def _directory(root):
    return platform_db_path(root).parent / "backups" / "originreach-daily"


def _backups(root):
    return sorted((p for p in _directory(root).glob("day-[0-6].db") if not p.is_symlink() and p.is_file()),
                  key=lambda p: p.stat().st_mtime, reverse=True)


def _check(path: Path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise ValueError("数据库完整性检查失败")
        return {t: db.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                for t in ("users", "student_attempts", "student_answers")}


def snapshot(root, *, daily=False, rehearse=False):
    if not _lock.acquire(blocking=False):
        raise ValueError("正在备份或演练，请稍后重试。")
    try:
        directory = _directory(root)
        if directory.is_symlink() or directory.parent.is_symlink():
            raise ValueError("备份目录不可用")
        directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        now = datetime.now()
        target = directory / f"day-{now.weekday()}.db"
        if target.is_symlink():
            raise ValueError("备份文件不可用")
        if daily and target.is_file() and datetime.fromtimestamp(target.stat().st_mtime).date() == now.date():
            return
        with tempfile.TemporaryDirectory(dir=directory) as folder:
            copy = Path(folder) / "platform.db"
            if rehearse:
                existing = _backups(root)
                if not existing:
                    raise ValueError("尚无数据库备份")
                shutil.copyfile(existing[0], copy)
                return _check(copy)
            source = platform_db_path(root).resolve()
            if shutil.disk_usage(directory).free < source.stat().st_size + 50 * 1024**2:
                raise ValueError("剩余磁盘空间不足")
            with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as db, closing(sqlite3.connect(copy)) as out:
                db.backup(out, pages=256, sleep=0.05)
            copy.chmod(0o600)
            counts = _check(copy)
            copy.replace(target)
            return counts
    finally:
        _lock.release()


async def periodic_backup():
    while os.getenv("EH_DAILY_BACKUP", "1") == "1":
        await asyncio.sleep(60)
        root = default_platform_root()
        try:
            if platform_db_path(root).is_file():
                await asyncio.to_thread(snapshot, root, daily=True)
        except Exception:
            logging.getLogger(__name__).exception("Daily backup unavailable")
        await asyncio.sleep(3540)


@router.get("/admin/system/operations")
def operations(request: Request, user: Annotated[dict, Depends(current_platform_user)]):
    _require_admin(user)
    root = require_platform_root()
    backups = _backups(root)
    path = platform_db_path(root)
    return {**request.app.state.measurements.snapshot(), "free": shutil.disk_usage(path.parent).free,
            "db_bytes": path.stat().st_size, "copies": len(backups), "automatic": os.getenv("EH_DAILY_BACKUP", "1") == "1",
            "last": datetime.fromtimestamp(backups[0].stat().st_mtime, timezone.utc).isoformat() if backups else None}


@router.post("/admin/system/backup")
def backup(user: Annotated[dict, Depends(current_platform_user)], rehearse: bool = False):
    _require_admin(user)
    try:
        return snapshot(require_platform_root(), rehearse=rehearse)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    except (OSError, sqlite3.Error) as exc:
        raise HTTPException(503, "无法读取或校验备份，请检查服务日志") from exc
