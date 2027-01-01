"""Persistent, bounded budget for management-side model calls."""

from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import time


class ModelCallBudget:
    def __init__(self, path: Path, max_calls_per_hour: int = 30,
                 session_cooldown_seconds: int = 60, clock=None):
        if type(max_calls_per_hour) is not int or not 1 <= max_calls_per_hour <= 1000:
            raise ValueError("max_calls_per_hour must be 1..1000")
        if (type(session_cooldown_seconds) is not int
                or not 0 <= session_cooldown_seconds <= 3600):
            raise ValueError("session_cooldown_seconds must be 0..3600")
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.max_calls_per_hour = max_calls_per_hour
        self.session_cooldown_seconds = session_cooldown_seconds
        self.clock = clock or time.time
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        with sqlite3.connect(self.path, timeout=5) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS model_calls "
                "(id INTEGER PRIMARY KEY, at REAL NOT NULL, sid TEXT NOT NULL)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS model_calls_at ON model_calls(at)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS model_calls_sid_at "
                "ON model_calls(sid, at)"
            )

    def claim(self, sid: str, retry: bool = False) -> str | None:
        """Charge before calling the model; return a reason if blocked."""
        now = self.clock()
        with sqlite3.connect(self.path, timeout=5) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM model_calls WHERE at <= ?", (now - 3600,))
            count = db.execute("SELECT COUNT(*) FROM model_calls").fetchone()[0]
            if count >= self.max_calls_per_hour:
                return "hourly_budget"
            if not retry and self.session_cooldown_seconds:
                row = db.execute(
                    "SELECT MAX(at) FROM model_calls WHERE sid=?", (sid,)
                ).fetchone()
                if row[0] is not None and now - row[0] < self.session_cooldown_seconds:
                    return "session_cooldown"
            db.execute(
                "INSERT INTO model_calls(at,sid) VALUES(?,?)", (now, sid)
            )
        return None
