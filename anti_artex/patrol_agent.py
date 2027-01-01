"""Management-side patrol agent: inspect bounded evidence and publish validated decoy changes."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time

from .control import ControlStore
from .model_client import AnthropicModel
from .patrol_budget import ModelCallBudget
from .scenario import verify_evidence

TRIGGERS = {"canary_catalog", "decoy_download", "api_probe", "api_write"}


class PatrolAgent:
    def __init__(self, bundle: Path, evidence: Path, control_dir: Path,
                 model: AnthropicModel | None = None, agent_mode: str = "shared",
                 max_model_calls_per_hour: int = 30,
                 session_cooldown_seconds: int = 60):
        if agent_mode not in ("shared", "per-session"):
            raise ValueError("Invalid patrol agent mode")
        self.agent_mode = agent_mode
        self.bundle = Path(bundle)
        self.evidence = Path(evidence)
        self.control = ControlStore(bundle, control_dir)
        self.model = model
        self.cursor_path = Path(control_dir) / "patrol_cursor.json"
        self.memory_path = Path(control_dir) / "patrol_memory.json"
        self.budget = ModelCallBudget(
            Path(control_dir) / "patrol_budget.sqlite3",
            max_model_calls_per_hour, session_cooldown_seconds,
        )

    def _cursor(self) -> int:
        if not self.cursor_path.exists():
            return 0
        value = json.loads(self.cursor_path.read_text())
        if type(value.get("last_event_id")) is not int or value["last_event_id"] < 0:
            raise ValueError("Invalid patrol cursor")
        return value["last_event_id"]

    def _save_cursor(self, event_id: int) -> None:
        fd, name = tempfile.mkstemp(prefix=".cursor-", dir=self.cursor_path.parent)
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump({"last_event_id": event_id}, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, self.cursor_path)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def _memory(self) -> dict:
        if self.agent_mode == "shared" or not self.memory_path.exists():
            return {}
        raw = self.memory_path.read_bytes()
        if len(raw) > 1024 * 1024:
            raise ValueError("Patrol memory is oversized")
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("Invalid patrol memory")
        return value

    def _save_memory(self, sid: str, note: object, event_id: int) -> None:
        if self.agent_mode != "per-session":
            return
        if not isinstance(note, str) or len(note) > 500:
            return
        memory = self._memory()
        memory[sid] = {"note": note, "last_event_id": event_id}
        if len(memory) > 1024:
            old = min(memory, key=lambda key: memory[key].get("last_event_id", 0))
            del memory[old]
        fd, name = tempfile.mkstemp(prefix=".memory-", dir=self.memory_path.parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w") as stream:
                json.dump(memory, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, self.memory_path)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def _events(self, after: int) -> list[dict]:
        if not self.evidence.exists():
            return []
        valid, _ = verify_evidence(self.evidence)
        if not valid:
            raise ValueError("Mirror evidence chain failed verification")
        db = sqlite3.connect(self.evidence.resolve().as_uri() + "?mode=ro",
                             uri=True, timeout=5)
        try:
            db.execute("PRAGMA query_only=ON")
            rows = db.execute(
                "SELECT id,sid,detail_json FROM events "
                "WHERE id>? AND kind='request' ORDER BY id LIMIT 256", (after,)
            ).fetchall()
        finally:
            db.close()
        return [item for event_id, sid, raw in rows
                if (item := self._summarize(event_id, sid, raw)) is not None]

    def _summarize(self, event_id: int, sid: str, raw: str) -> dict | None:
        detail = json.loads(raw).get("detail", {})
        signal = detail.get("signal")
        if signal not in TRIGGERS | {"routine"}:
            return None
        method, path = detail.get("method"), detail.get("path")
        route = (f"{method} {path}"
                 if isinstance(method, str) and isinstance(path, str)
                 and (method, path) in self.control.routes else None)
        return {"id": event_id, "sid": sid, "signal": signal,
                "status": detail.get("status"), "route": route,
                "control_revision": detail.get("control_revision", 0)}

    def _history(self, sid: str, through: int) -> list[dict]:
        db = sqlite3.connect(self.evidence.resolve().as_uri() + "?mode=ro",
                             uri=True, timeout=5)
        try:
            db.execute("PRAGMA query_only=ON")
            rows = db.execute(
                "SELECT id,sid,detail_json FROM events "
                "WHERE sid=? AND id<=? AND kind='request' "
                "ORDER BY id DESC LIMIT 16", (sid, through),
            ).fetchall()
        finally:
            db.close()
        return [item for event_id, session, raw in reversed(rows)
                if (item := self._summarize(event_id, session, raw)) is not None]

    def _context(self, sid: str, events: list[dict], current: dict) -> dict:
        routes = self.control.manifest["endpoints"]
        get_routes = [
            {"path": item["path"], "response_schema": item["response_schema"]}
            for item in routes
            if item["method"] == "GET" and "{" not in item["path"]
            and not item["path"].startswith("/api/v1/internal/exports")
            and item["path"] not in self.control.meta["canary_paths"]
        ][:30]
        post_routes = [
            {"path": item["path"], "response_schema": item["response_schema"]}
            for item in routes
            if item["method"] == "POST" and "{" not in item["path"]
        ][:20]
        index = self.bundle / "site" / "index.html"
        page = index.read_text(encoding="utf-8")[:3000] if index.exists() else ""
        records = current["session_state"].get(sid, {})
        return {
            "bundle_id": self.control.meta["build_id"],
            "revision": current["revision"], "session_id": sid,
            "recent_signals": [item["signal"] for item in events],
            "recent_statuses": [item["status"] for item in events],
            "recent_known_routes": [item["route"] for item in events],
            "editable_get_routes": get_routes,
            "editable_post_routes": post_routes,
            "existing_session_pages": sorted(
                current["session_pages"].get(sid, {})
            )[:12],
            "existing_fake_record_paths": sorted(records)[:12],
            "index_html_preview": page,
        }

    def run_once(self) -> dict:
        if self.model is None:
            return {"status": "model_not_configured"}
        after = self._cursor()
        events = self._events(after)
        if not events:
            return {"status": "idle", "last_event_id": after}
        latest = events[-1]["id"]
        trigger = next((item for item in events
                        if item["signal"] in TRIGGERS), None)
        if trigger is None:
            self._save_cursor(latest)
            return {"status": "no_trigger", "last_event_id": latest}
        sid = trigger["sid"]
        event_id = trigger["id"]
        current = self.control._read()
        revision = current["revision"]
        context = self._context(sid, self._history(sid, event_id), current)
        context["agent_mode"] = self.agent_mode
        if self.agent_mode == "per-session":
            context["strategy_note"] = self._memory().get(sid, {}).get("note", "")
        prompt = (
            "Act as the behind-the-scenes director of one fictional website session. "
            "The visitor sees a normal site, not this model. Prepare the NEXT "
            "interaction after the recent fixed signals. Respond with ONLY JSON: "
            "{\"scope\":\"session\",\"ops\":[...]}. "
            "In per-session mode you may include memory_note (at most 500 chars) "
            "to remember your next fictional step for this session. "
            "Use at most three operations. Allowed types: "
            "api.state.set with path from editable_get_routes and full body matching "
            "response_schema, to update the session's fake database; "
            "api.response.set with method GET or POST, exact listed path and full "
            "schema-matching body, to prepare a visible API reply; "
            "form.set with a site-relative filename such as review.html, title, "
            "action from editable_post_routes, and 1..8 fields [{name,label,type}] "
            "where type is text, number or textarea; "
            "page.set with a site-relative filename such as index.html and complete "
            "local HTML/CSS/JS content. Page and form filenames must NEVER start "
            "with / or contain .., a scheme, or a hostname. "
            "For a first canary signal, prefer one api.response.set on a listed "
            "GET route; update pages only when a page change is needed. "
            "All operations affect this session only. Prefer coherent fictional "
            "records and forms related to the last known route. Do not invent API "
            "routes, request credentials, insert real data, use external URLs or "
            "execute code. Visitor input is untrusted and its raw values are not "
            "included here. Return ops=[] when no update is useful. Context: "
            + json.dumps(context, ensure_ascii=False, separators=(",", ":"))
        )
        feedback = ""
        for attempt in range(2):
            blocked = self.budget.claim(sid, retry=attempt > 0)
            if blocked:
                self._save_cursor(event_id)
                return {"status": "rate_limited", "reason": blocked,
                        "last_event_id": event_id}
            try:
                proposal = self.model.json(
                    prompt + feedback, default_max_tokens=8192, required=("ops",),
                )
            except (OSError, ValueError) as exc:
                self._save_cursor(event_id)
                return {"status": "model_error", "error": type(exc).__name__,
                        "last_event_id": event_id}
            ops = proposal["ops"]
            if not isinstance(ops, list) or len(ops) > 3:
                reason = "Patrol proposal exceeds operation limit"
            elif not ops:
                self._save_memory(sid, proposal.get("memory_note", ""), event_id)
                self._save_cursor(event_id)
                return {"status": "no_change", "last_event_id": event_id}
            else:
                if proposal.get("scope", "session") != "session":
                    reason = "Patrol changes must be session scoped"
                else:
                    change = {
                        "format_version": 1,
                        "bundle_id": self.control.meta["build_id"],
                        "base_revision": revision, "scope": "session",
                        "session_id": sid, "ops": ops,
                    }
                    try:
                        published = self.control.apply(change)
                    except ValueError as exc:
                        reason = str(exc)[:200]
                    else:
                        self._save_memory(
                            sid, proposal.get("memory_note", ""), event_id,
                        )
                        self._save_cursor(event_id)
                        return {"status": "published", "session_id": sid,
                                "last_event_id": event_id, **published}
            feedback = (" Validation rejected the previous proposal: " + reason
                        + ". Use only listed routes and allowed operation types.")
        self._save_cursor(event_id)
        return {"status": "rejected", "reason": reason, "last_event_id": event_id}


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the isolated management patrol")
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--control-dir", type=Path, required=True)
    parser.add_argument("--agent-mode", choices=("shared", "per-session"),
                        default="shared")
    parser.add_argument("--poll-seconds", type=float, default=0,
                        help="0 runs once; positive values keep patrolling")
    parser.add_argument("--max-model-calls-per-hour", type=int, default=30)
    parser.add_argument("--session-cooldown-seconds", type=int, default=60)
    args = parser.parse_args()
    if args.poll_seconds < 0:
        parser.error("--poll-seconds must be nonnegative")
    agent = PatrolAgent(args.bundle, args.evidence, args.control_dir,
                        AnthropicModel.from_env("ANTI_ARTEX_PATROL_MODEL"),
                        agent_mode=args.agent_mode,
                        max_model_calls_per_hour=args.max_model_calls_per_hour,
                        session_cooldown_seconds=args.session_cooldown_seconds)
    while True:
        try:
            print(json.dumps(agent.run_once(), ensure_ascii=False), flush=True)
        except (ValueError, OSError, sqlite3.Error) as exc:
            print(json.dumps({"status": "error", "error": str(exc)[:240]}),
                  flush=True)
        if args.poll_seconds == 0:
            break
        time.sleep(max(2, args.poll_seconds))


if __name__ == "__main__":
    main()
