"""Sliding-window rate limiting kept in SQLite, so limits survive restarts and
cannot be reset by hammering the process. Single event-loop thread, so the
count-then-insert in `hit` is atomic."""
from __future__ import annotations

import time
from collections.abc import Callable


class RateLimiter:
    def __init__(self, db, clock: Callable[[], float] = time.time) -> None:
        self.db, self.clock = db, clock

    def count(self, bucket: str, window: float) -> int:
        row = self.db.one("SELECT COUNT(*) c FROM rate_hits WHERE bucket=? AND ts>?", (bucket, self.clock() - window))
        return int(row["c"])

    def retry_after(self, bucket: str, limit: int, window: float) -> float:
        """Seconds until one more hit would be allowed (0 = allowed now)."""
        now = self.clock()
        rows = self.db.q("SELECT ts FROM rate_hits WHERE bucket=? AND ts>? ORDER BY ts DESC LIMIT ?",
                         (bucket, now - window, limit))
        if len(rows) < limit:
            return 0.0
        return max(0.0, rows[-1]["ts"] + window - now)

    def hit(self, bucket: str, limit: int, window: float) -> float:
        """Record an attempt unless the bucket is full. Returns 0 when accepted,
        otherwise the seconds to wait (the attempt is not recorded)."""
        wait = self.retry_after(bucket, limit, window)
        if wait > 0:
            return wait
        self.db.x("INSERT INTO rate_hits(bucket, ts) VALUES(?, ?)", (bucket, self.clock()))
        return 0.0

    def peek(self, bucket: str, limit: int, window: float) -> float:
        """Like `hit` but records nothing (used to test before doing costly work)."""
        return self.retry_after(bucket, limit, window)

    def record(self, bucket: str) -> None:
        self.db.x("INSERT INTO rate_hits(bucket, ts) VALUES(?, ?)", (bucket, self.clock()))

    def clear(self, bucket: str) -> None:
        self.db.x("DELETE FROM rate_hits WHERE bucket=?", (bucket,))

    def prune(self, older_than: float = 86400.0) -> int:
        return self.db.x("DELETE FROM rate_hits WHERE ts<?", (self.clock() - older_than,)).rowcount
