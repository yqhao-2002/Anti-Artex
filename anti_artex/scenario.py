"""Fast, session-scoped decoy actions and tamper-evident mirror evidence."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import threading

ACTIONS = ("catalog_basic", "catalog_more", "catalog_audit")
CATALOG_LIMITS = {"catalog_basic": 1, "catalog_more": 2, "catalog_audit": 3}
ACTION_RANK = {action: index for index, action in enumerate(ACTIONS)}
GENESIS = "0" * 64


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def signal_for(path: str, status: int, method: str = "GET",
               canary_paths: set[str] | None = None,
               api_prefixes: tuple[str, ...] = ("/api/",)) -> str:
    canaries = canary_paths if canary_paths is not None else {
        "/api/v1/internal/exports"
    }
    if path in canaries and method == "GET" and status == 200:
        return "canary_catalog"
    if path.startswith("/api/v1/internal/exports/") and path.endswith("/download") and status == 200:
        return "decoy_download"
    is_api = any(path == prefix[:-1] or path.startswith(prefix)
                 for prefix in api_prefixes)
    if is_api and status in (401, 403, 404):
        return "api_probe"
    if (is_api and method in ("POST", "PUT", "PATCH", "DELETE")
            and 200 <= status < 300):
        return "api_write"
    return "routine"


def preset_next(action: str, signal: str) -> str:
    if signal == "decoy_download":
        return "catalog_audit"
    if signal in ("canary_catalog", "api_probe") and action == "catalog_basic":
        return "catalog_more"
    return action


@dataclass(frozen=True)
class Snapshot:
    action: str
    version: int


class ScenarioStore:
    """Deterministic session actions and tamper-evident request history."""

    def __init__(self, db_path: Path, canary_paths: set[str] | None = None,
                 api_prefixes: tuple[str, ...] = ("/api/",)):
        self.db_path = Path(db_path)
        self.canary_paths = canary_paths
        self.api_prefixes = api_prefixes
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        with self._db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS sessions (
                    sid TEXT PRIMARY KEY,
                    action TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    at TEXT NOT NULL,
                    sid TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    detail_json TEXT NOT NULL,
                    prev_hash TEXT NOT NULL,
                    event_hash TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS events_by_session
                    ON events(sid, kind, id);
            """)
    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.db_path, timeout=5)
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def snapshot(self, sid: str) -> Snapshot:
        with self.lock, self._db() as db:
            row = db.execute(
                "SELECT action,version FROM sessions WHERE sid=?", (sid,)
            ).fetchone()
            if row is None:
                db.execute(
                    "INSERT INTO sessions(sid,action,version,updated_at) VALUES(?,?,?,?)",
                    (sid, ACTIONS[0], 0, utc_now()),
                )
                return Snapshot(ACTIONS[0], 0)
            return Snapshot(*row)

    @staticmethod
    def catalog_view(catalog: dict, action: str) -> dict:
        if not isinstance(catalog, dict) or not isinstance(catalog.get("items"), list):
            return catalog
        visible = catalog["items"][:CATALOG_LIMITS.get(action, 1)]
        return {**catalog, "items": visible, "total": len(visible)}

    def _append(self, db, sid: str, kind: str, detail: dict) -> None:
        at = utc_now()
        previous_row = db.execute(
            "SELECT event_hash FROM events ORDER BY id DESC LIMIT 1"
        ).fetchone()
        previous = previous_row[0] if previous_row else GENESIS
        canonical = json.dumps(
            {"at": at, "sid": sid, "kind": kind, "detail": detail},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        )
        digest = hashlib.sha256((previous + canonical).encode()).hexdigest()
        db.execute(
            "INSERT INTO events(at,sid,kind,detail_json,prev_hash,event_hash) VALUES(?,?,?,?,?,?)",
            (at, sid, kind, canonical, previous, digest),
        )

    def observe(
        self, sid: str, served: Snapshot, method: str, path: str, status: int,
        request_size: int, request_hash: str, response: bytes,
        client_ip: str, user_agent: str, header_names: list[str],
        query_keys: list[str], query_size: int, query_hash: str,
        control_revision: int = 0,
    ) -> None:
        signal = signal_for(
            path, status, method, self.canary_paths, self.api_prefixes,
        )
        with self.lock, self._db() as db:
            action, version = db.execute(
                "SELECT action,version FROM sessions WHERE sid=?", (sid,)
            ).fetchone()
            next_action = preset_next(action, signal)
            transitioned = next_action != action
            if transitioned:
                version += 1
                db.execute(
                    "UPDATE sessions SET action=?,version=?,updated_at=? WHERE sid=?",
                    (next_action, version, utc_now(), sid),
                )
            self._append(db, sid, "request", {
                "method": method,
                "path": path[:300],
                "status": status,
                "signal": signal,
                "served_action": served.action,
                "served_version": served.version,
                "next_action": next_action,
                "next_version": version,
                "request_size": request_size,
                "request_sha256": request_hash,
                "response_sha256": hashlib.sha256(response).hexdigest(),
                "client_ip": client_ip,
                "user_agent": user_agent[:160],
                "header_names": header_names[:32],
                "query_keys": query_keys[:16],
                "query_size": query_size,
                "query_sha256": query_hash,
                "control_revision": control_revision,
            })


def verify_evidence(db_path: Path) -> tuple[bool, int]:
    db = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        previous = GENESIS
        count = 0
        for at, sid, kind, canonical, prev_hash, event_hash in db.execute(
            "SELECT at,sid,kind,detail_json,prev_hash,event_hash FROM events ORDER BY id"
        ):
            try:
                item = json.loads(canonical)
            except ValueError:
                return False, count
            if item.get("at") != at or item.get("sid") != sid or item.get("kind") != kind:
                return False, count
            expected = hashlib.sha256((previous + canonical).encode()).hexdigest()
            if prev_hash != previous or event_hash != expected:
                return False, count
            previous = event_hash
            count += 1
        return True, count
    finally:
        db.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Inspect mirror evidence")
    parser.add_argument("--db", required=True)
    parser.add_argument("--limit", type=int, default=20)
    args = parser.parse_args()
    valid, count = verify_evidence(Path(args.db))
    db = sqlite3.connect(args.db)
    try:
        row = db.execute("SELECT event_hash FROM events ORDER BY id DESC LIMIT 1").fetchone()
        print(json.dumps({
            "chain_valid": valid,
            "events": count,
            "head_hash": row[0] if row else GENESIS,
        }))
        if not valid:
            raise SystemExit(1)
        rows = db.execute(
            "SELECT detail_json FROM events ORDER BY id DESC LIMIT ?",
            (min(max(args.limit, 0), 1000),),
        ).fetchall()
        for row in reversed(rows):
            print(row[0])
    finally:
        db.close()


if __name__ == "__main__":
    main()
