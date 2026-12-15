"""Compare and advance inside the existing answer/submit write transaction."""
import hashlib
import json


class DraftConflict(ValueError):
    def __init__(self):
        super().__init__("其他页面已更新答卷。请先保留本页未同步的作答，再重新打开试卷核对。")


def head(db, attempt_id):
    return db.execute("SELECT revision,digest FROM attempt_draft_heads WHERE attempt_id=?",
                      (attempt_id,)).fetchone() or (0, None)


def fingerprint(batch):
    return hashlib.sha256(json.dumps(batch, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode()).hexdigest()


def check(db, attempt_id, expected, digest=None):
    current, last = head(db, attempt_id)
    # A legacy tab may continue on an unguarded attempt, but cannot undo
    # versioned edits. An exact retry of the latest save needs no second write.
    if expected is None:
        if last is None:
            return current, False
    elif expected == current:
        return current, False
    elif digest and expected + 1 == current and digest == last:
        return current, True
    raise DraftConflict()


def advance(db, attempt_id, revision, digest):
    db.execute("""INSERT INTO attempt_draft_heads(attempt_id, revision, digest) VALUES (?, ?, ?)
        ON CONFLICT(attempt_id) DO UPDATE SET revision=excluded.revision,digest=excluded.digest""",
               (attempt_id, revision + 1, digest))
