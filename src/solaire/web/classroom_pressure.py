"""Single-process admission control for low-priority work in the classroom profile."""
from collections import deque
import os
from threading import Lock
import time

_recent = deque(maxlen=60)
_lock = Lock()
BUSY = "正在集中保存或收卷，请稍后重试。已完成的批改建议会保留。"


def observe(route):
    if (os.getenv("EH_EXAM_POOL") == "1" and "/student/attempts/" in route
            and route.endswith(("/answers", "/answer-images", "/submit"))):
        with _lock:
            _recent.append(time.monotonic())


def busy():
    with _lock:
        return len(_recent) == _recent.maxlen and _recent[0] >= time.monotonic() - 2


def yield_to_students():
    """Only from dedicated workers, never an HTTP thread or within a transaction."""
    for _ in range(15):
        if not busy():
            return True
        time.sleep(1)
    return not busy()
