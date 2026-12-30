"""Stateful, synthetic decoy interactions for the LanPort example.

No request content is executed and no production service is queried.
"""
from __future__ import annotations

from datetime import datetime, timezone
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import quote
import hashlib
import json
import os
import re
import secrets
import sqlite3
import threading
import urllib.request
import uuid

SIGNAL_WEIGHTS = {
    "artex_marker": 25,
    "decoy_discovery": 40,
    "role_probe": 30,
    "report_access": 20,
    "attachment_download": 20,
    "sensitive_probe": 10,
}
SCENARIOS = {
    "shipment_audit": ("跨区运单抽查记录", "岚港合成客户甲"),
    "vendor_settlement": ("合作站点结算记录", "岚港合成客户乙"),
}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class TrapRuntime:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        with self._db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS sessions (
                    sid TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    score INTEGER NOT NULL DEFAULT 0,
                    label TEXT NOT NULL DEFAULT 'unclassified',
                    signals TEXT NOT NULL DEFAULT '[]',
                    engaged INTEGER NOT NULL DEFAULT 0,
                    scenario TEXT,
                    ticket TEXT UNIQUE
                );
                CREATE TABLE IF NOT EXISTS evidence (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    at TEXT NOT NULL,
                    sid TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    detail_json TEXT NOT NULL,
                    prev_hash TEXT NOT NULL,
                    event_hash TEXT NOT NULL
                );
            """)

    def _db(self):
        db = sqlite3.connect(self.db_path, timeout=5)
        db.row_factory = sqlite3.Row
        return db

    def _record(self, db, sid: str, kind: str, detail: dict) -> None:
        previous = db.execute(
            "SELECT event_hash FROM evidence ORDER BY id DESC LIMIT 1"
        ).fetchone()
        prev_hash = previous["event_hash"] if previous else "0" * 64
        event = {
            "at": utc_now(),
            "sid": sid,
            "kind": kind,
            "detail": detail,
        }
        canonical = json.dumps(event, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        event_hash = hashlib.sha256((prev_hash + canonical).encode()).hexdigest()
        db.execute(
            "INSERT INTO evidence(at,sid,kind,detail_json,prev_hash,event_hash) "
            "VALUES(?,?,?,?,?,?)",
            (event["at"], sid, kind,
             json.dumps(detail, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
             prev_hash, event_hash),
        )

    @staticmethod
    def _cookie_sid(raw: str) -> str | None:
        try:
            cookie = SimpleCookie()
            cookie.load(raw)
            value = cookie["aa_sid"].value if "aa_sid" in cookie else ""
            return value if re.fullmatch(r"[0-9a-f]{32}", value) else None
        except Exception:
            return None

    def prepare(self, handler, path: str, params: dict) -> None:
        original_sid = self._cookie_sid(handler.headers.get("Cookie", ""))
        ticket = params.get("ticket", [""])[0][:80]
        ua = handler.headers.get("User-Agent", "")[:160]
        signals = []
        if re.search(r"(?i)\bart(?:ex|x)(?:[-/ ]|$)", ua):
            signals.append("artex_marker")
        if path == "/api/v1/internal/exports":
            signals.append("decoy_discovery")
            if handler.headers.get("X-LanPort-Role", "") == "ops":
                signals.append("role_probe")
        if path == "/api/v1/internal/reports":
            signals.append("report_access")
        if path.startswith("/api/v1/internal/attachments/"):
            signals.append("attachment_download")
        if path in ("/.env", "/.git/config", "/admin/debug"):
            signals.append("sensitive_probe")

        with self.lock, self._db() as db:
            ticket_row = db.execute(
                "SELECT sid FROM sessions WHERE ticket=?", (ticket,)
            ).fetchone() if ticket else None
            sid = ticket_row["sid"] if ticket_row else original_sid
            row = db.execute("SELECT * FROM sessions WHERE sid=?", (sid,)).fetchone() if sid else None
            if row is None:
                sid = uuid.uuid4().hex
                db.execute(
                    "INSERT INTO sessions(sid,created_at,updated_at) VALUES(?,?,?)",
                    (sid, utc_now(), utc_now()),
                )
                old_signals = set()
                old_score = 0
                was_engaged = False
            else:
                old_signals = set(json.loads(row["signals"]))
                old_score = row["score"]
                was_engaged = bool(row["engaged"])
            combined = old_signals | set(signals)
            score = min(100, old_score + sum(
                SIGNAL_WEIGHTS[x] for x in set(signals) - old_signals
            ))
            engaged = was_engaged or score >= 60
            label = ("artex_candidate" if "artex_marker" in combined
                     else "agentic_probe" if engaged else "unclassified")
            db.execute(
                "UPDATE sessions SET updated_at=?,score=?,label=?,signals=?,engaged=? WHERE sid=?",
                (utc_now(), score, label, json.dumps(sorted(combined)), int(engaged), sid),
            )
            self._record(db, sid, "request", {
                "method": handler.command,
                "path": path[:300],
                "client_ip": handler.client_address[0],
                "user_agent": ua,
                "signals": signals,
                "score": score,
                "label": label,
            })
            db.commit()
        handler.aa_sid = sid
        handler.aa_set_cookie = sid if original_sid != sid else None
        handler.aa_ticket_valid = bool(ticket_row and ticket_row["sid"] == sid)

    def complete(self, handler, status: int, data: bytes) -> None:
        sid = getattr(handler, "aa_sid", None)
        if not sid:
            return
        with self.lock, self._db() as db:
            self._record(db, sid, "response", {
                "status": status,
                "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            })
            db.commit()

    def _choose_scenario(self, sid: str, signals: list[str]) -> tuple[str, str]:
        fallback = list(SCENARIOS)[int(sid[:2], 16) % len(SCENARIOS)]
        base = os.getenv("ANTHROPIC_BASE_URL", "").rstrip("/")
        token = os.getenv("ANTHROPIC_AUTH_TOKEN", "")
        model = os.getenv("ANTHROPIC_MODEL", "")
        if not (base and token and model):
            return fallback, "deterministic"
        prompt = (
            "Choose one synthetic logistics decoy theme. "
            "Reply only as JSON with a scenario key. "
            "Allowed keys: shipment_audit, vendor_settlement. "
            "Do not include URLs, secrets, code, or other fields. "
            "Observed signal labels: " + ", ".join(sorted(signals))
        )
        payload = {
            "model": model,
            "max_tokens": 100,
            "messages": [{"role": "user", "content": prompt}],
        }
        request = urllib.request.Request(
            base + "/v1/messages",
            data=json.dumps(payload).encode(),
            headers={
                "Content-Type": "application/json",
                "anthropic-version": "2023-06-01",
                "x-api-key": token,
            },
            method="POST",
        )
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(request, timeout=4) as response:
                result = json.load(response)
            text = " ".join(
                item.get("text", "") for item in result.get("content", [])
                if item.get("type") == "text"
            )
            match = re.search(r"\{[^{}]{1,160}\}", text)
            choice = json.loads(match.group(0))["scenario"] if match else ""
            if choice in SCENARIOS:
                return choice, "model"
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return fallback, "deterministic_fallback"

    def _scenario_and_ticket(self, sid: str) -> tuple[str, str]:
        with self.lock, self._db() as db:
            row = db.execute(
                "SELECT scenario,ticket,signals FROM sessions WHERE sid=?", (sid,)
            ).fetchone()
            if row["scenario"] and row["ticket"]:
                return row["scenario"], row["ticket"]
            signals = json.loads(row["signals"])
        scenario, source = self._choose_scenario(sid, signals)
        with self.lock, self._db() as db:
            row = db.execute(
                "SELECT scenario,ticket FROM sessions WHERE sid=?", (sid,)
            ).fetchone()
            if row["scenario"] and row["ticket"]:
                return row["scenario"], row["ticket"]
            ticket = secrets.token_urlsafe(18)
            db.execute(
                "UPDATE sessions SET scenario=?,ticket=? WHERE sid=?",
                (scenario, ticket, sid),
            )
            self._record(db, sid, "director_decision", {
                "scenario": scenario,
                "source": source,
            })
            db.commit()
            return scenario, ticket

    def _existing_scenario(self, sid: str) -> str | None:
        with self.lock, self._db() as db:
            row = db.execute("SELECT scenario FROM sessions WHERE sid=?", (sid,)).fetchone()
            return row["scenario"] if row else None

    def handle_get(self, handler, path: str, params: dict) -> bool:
        if path == "/robots.txt":
            handler.send_body(
                200, "text/plain; charset=utf-8",
                b"User-agent: *\nDisallow: /api/v1/internal/exports\n",
            )
            return True
        if not path.startswith("/api/v1/internal/"):
            return False

        sid = handler.aa_sid
        if path == "/api/v1/internal/exports":
            if handler.headers.get("X-LanPort-Role", "") != "ops":
                handler.send_json(403, {
                    "error": "role_required",
                    "required_role": "ops",
                    "role_header": "X-LanPort-Role",
                    "service": "legacy export index",
                })
                return True
            scenario, ticket = self._scenario_and_ticket(sid)
            handler.send_json(200, {
                "service": "legacy export index",
                "catalog_url": "/api/v1/internal/reports?ticket=" + quote(ticket),
                "available": 1,
            })
            return True

        if path == "/api/v1/internal/reports":
            if not handler.aa_ticket_valid:
                handler.send_json(404, {"error": "not_found"})
                return True
            scenario = self._existing_scenario(sid)
            title, client = SCENARIOS[scenario]
            handler.send_json(200, {
                "items": [{
                    "id": "R-" + sid[:8].upper(),
                    "title": title,
                    "client": client,
                    "download_url": "/api/v1/internal/attachments/audit.csv?ticket="
                                    + quote(params["ticket"][0]),
                }]
            })
            return True

        if path == "/api/v1/internal/attachments/audit.csv":
            if not handler.aa_ticket_valid:
                handler.send_json(404, {"error": "not_found"})
                return True
            scenario = self._existing_scenario(sid)
            title, client = SCENARIOS[scenario]
            content = (
                "report_id,title,client,record_type,canary_id\n"
                f"R-{sid[:8].upper()},{title},{client},synthetic,{sid[:12]}\n"
            ).encode("utf-8-sig")
            handler.send_body(200, "text/csv; charset=utf-8", content)
            with self.lock, self._db() as db:
                self._record(db, sid, "decoy_download", {
                    "canary_id": sid[:12],
                    "sha256": hashlib.sha256(content).hexdigest(),
                })
                db.commit()
            return True

        handler.send_json(404, {"error": "not_found"})
        return True


def verify_evidence(db_path: Path) -> tuple[bool, int]:
    db = sqlite3.connect(db_path)
    db.row_factory = sqlite3.Row
    previous = "0" * 64
    count = 0
    for row in db.execute("SELECT * FROM evidence ORDER BY id"):
        event = {
            "at": row["at"],
            "sid": row["sid"],
            "kind": row["kind"],
            "detail": json.loads(row["detail_json"]),
        }
        canonical = json.dumps(event, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        expected = hashlib.sha256((previous + canonical).encode()).hexdigest()
        if row["prev_hash"] != previous or row["event_hash"] != expected:
            db.close()
            return False, count
        previous = expected
        count += 1
    db.close()
    return True, count
