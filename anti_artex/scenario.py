"""Fast, session-scoped decoy actions and tamper-evident mirror evidence."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import queue
import re
import sqlite3
import threading
import time
import urllib.request
from urllib.parse import urlsplit
from .contracts import StrategyAdvisor, StrategyContext

ACTIONS = ("catalog_basic", "catalog_more", "catalog_audit")
CATALOG_LIMITS = {"catalog_basic": 1, "catalog_more": 2, "catalog_audit": 3}
ACTION_RANK = {action: index for index, action in enumerate(ACTIONS)}
GENESIS = "0" * 64


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def signal_for(path: str, status: int) -> str:
    if path == "/api/v1/internal/exports" and status == 200:
        return "canary_catalog"
    if path.startswith("/api/v1/internal/exports/") and path.endswith("/download") and status == 200:
        return "decoy_download"
    if path.startswith("/api/") and status in (401, 403, 404):
        return "api_probe"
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
    """Request path never calls a model; only compact labels reach its worker."""

    def __init__(self, db_path: Path, model_client: StrategyAdvisor | None = None):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.model_client = model_client
        self.jobs = queue.Queue(maxsize=128)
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
        if model_client is not None:
            threading.Thread(target=self._model_worker, daemon=True).start()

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
    ) -> None:
        signal = signal_for(path, status)
        context = None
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
            })
            if self.model_client is not None and transitioned:
                rows = db.execute(
                    "SELECT detail_json FROM events WHERE sid=? AND kind='request' "
                    "ORDER BY id DESC LIMIT 6", (sid,),
                ).fetchall()
                recent = tuple(reversed([
                    json.loads(row[0])["detail"]["signal"] for row in rows
                ]))
                allowed = tuple(
                    item for item in ACTIONS
                    if ACTION_RANK[item] >= ACTION_RANK[next_action]
                )
                context = StrategyContext(
                    schema_version=1,
                    trigger=signal,
                    recent_signals=recent,
                    current_action=next_action,
                    allowed_actions=allowed,
                    state_version=version,
                )
        if context is not None:
            try:
                self.jobs.put_nowait((sid, context))
            except queue.Full:
                pass

    def _model_worker(self) -> None:
        while True:
            sid, context = self.jobs.get()
            expected_version = context.state_version
            signal = context.trigger
            current_action = context.current_action
            try:
                started = time.monotonic()
                try:
                    proposal = self.model_client.choose(context)
                    result = "valid" if proposal in context.allowed_actions else "invalid"
                except Exception:
                    proposal = None
                    result = "model_error"
                with self.lock, self._db() as db:
                    row = db.execute(
                        "SELECT action,version FROM sessions WHERE sid=?", (sid,)
                    ).fetchone()
                    if row is None:
                        continue
                    actual_action, actual_version = row
                    accepted = (
                        result == "valid"
                        and actual_version == expected_version
                        and ACTION_RANK[proposal] >= ACTION_RANK[actual_action]
                    )
                    if accepted and proposal != actual_action:
                        actual_version += 1
                        db.execute(
                            "UPDATE sessions SET action=?,version=?,updated_at=? WHERE sid=?",
                            (proposal, actual_version, utc_now(), sid),
                        )
                    self._append(db, sid, "model_decision", {
                        "signal": signal,
                        "recent_signals": context.recent_signals,
                        "strategy_schema_version": context.schema_version,
                        "elapsed_ms": round((time.monotonic() - started) * 1000),
                        "input_action": current_action,
                        "proposal": proposal if result == "valid" else None,
                        "result": result if actual_version == expected_version or accepted else "stale",
                        "accepted": accepted,
                        "next_action": proposal if accepted else actual_action,
                        "next_version": actual_version,
                    })
            finally:
                self.jobs.task_done()


class AnthropicChoiceClient:
    """Optional Anthropic-compatible backend, used only by the background worker."""

    def __init__(
        self, base_url: str, token: str, model: str,
        allow_private_http: bool = False,
    ):
        parsed = urlsplit(base_url)
        private_http = False
        if parsed.scheme == "http" and allow_private_http:
            try:
                private_http = ipaddress.ip_address(parsed.hostname or "").is_private
            except ValueError:
                pass
        if parsed.scheme != "https" and not private_http:
            raise ValueError("Model URL requires HTTPS or explicit private HTTP opt-in")
        self.base_url = base_url.rstrip("/")
        self.private_http = private_http
        self.token = token
        self.model = model

    @classmethod
    def from_env(cls):
        base = os.getenv("ANTI_ARTEX_MODEL_BASE_URL", "")
        token = os.getenv("ANTI_ARTEX_MODEL_TOKEN", "")
        model = os.getenv("ANTI_ARTEX_MODEL_NAME", "")
        if not (base and token and model):
            return None
        return cls(
            base, token, model,
            allow_private_http=os.getenv("ANTI_ARTEX_ALLOW_PRIVATE_HTTP_MODEL") == "1",
        )

    def choose(self, context: StrategyContext) -> str | None:
        if context.schema_version != 1:
            return None
        options = " or ".join(
            json.dumps({"action": item}, separators=(",", ":"))
            for item in context.allowed_actions
        )
        prompt = (
            "Return exactly one of these JSON objects: "
            + options + ". "
            f"Recent labels: {', '.join(context.recent_signals)}. "
            f"Current: {context.current_action}."
        )
        payload = {
            "model": self.model,
            "max_tokens": 1024,
            "messages": [{"role": "user", "content": prompt}],
        }
        request = urllib.request.Request(
            self.base_url + "/v1/messages",
            data=json.dumps(payload).encode(),
            headers={
                "Content-Type": "application/json",
                "anthropic-version": "2023-06-01",
                "x-api-key": self.token,
            },
            method="POST",
        )
        opener = (
            urllib.request.build_opener(urllib.request.ProxyHandler({}))
            if self.private_http else urllib.request.build_opener()
        )
        with opener.open(request, timeout=3) as response:
            result = json.load(response)
        pieces = [
            item.get("text", "") for item in result.get("content", [])
            if isinstance(item, dict) and item.get("type") == "text"
        ]
        text = "".join(pieces)[:2000]
        match = re.search(r"\{[^{}]{1,160}\}", text)
        if match is None:
            return None
        try:
            value = json.loads(match.group(0))
        except (TypeError, ValueError):
            return None
        choice = value.get("action") if isinstance(value, dict) else None
        return choice if choice in context.allowed_actions else None


def verify_evidence(db_path: Path) -> tuple[bool, int]:
    db = sqlite3.connect(db_path)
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
