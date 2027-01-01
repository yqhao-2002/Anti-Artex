"""Serve a captured frontend with synthetic, stateful API responses only."""
from __future__ import annotations

from datetime import datetime, timezone
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, unquote, parse_qs
from .control import ControlReader
from .scenario import ScenarioStore
from .site_bundle import validate_bundle
from .contracts import FictionalAttachmentProvider
import argparse
from contextlib import contextmanager
import hashlib
import json
import mimetypes
import re
import sqlite3
import threading
import uuid

CSP = (
    "default-src 'self'; connect-src 'self'; img-src 'self' data:; "
    "font-src 'self' data:; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "form-action 'self'; base-uri 'self'; frame-ancestors 'none'"
)


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def pattern_for(path):
    parts = []
    for item in path.strip("/").split("/"):
        if item.startswith("{") and item.endswith("}"):
            parts.append(r"(?P<" + item[1:-1].replace("-", "_") + r">[^/]+)")
        else:
            parts.append(re.escape(item))
    return re.compile("^/" + "/".join(parts) + "/?$")


def fake_scalar(schema, key, seed, profile=None):
    if "enum" in schema and schema["enum"]:
        return schema["enum"][0]
    kind = schema.get("type", "string")
    digest = hashlib.sha256(seed.encode()).hexdigest()
    if kind == "boolean":
        return True
    if kind == "integer":
        if key == "progress":
            return 42
        if key in ("count", "total", "active_alerts"):
            return 3
        return int(digest[:4], 16) % 90 + 10
    if kind == "number":
        return round((int(digest[:4], 16) % 500) / 10 + 1, 1)
    if key == "id" or key.endswith("_id"):
        return "FAKE-" + digest[:10].upper()
    if "email" in key:
        return "demo-" + digest[:6] + "@example.invalid"
    if "phone" in key:
        return "00000000000"
    if any(word in key for word in ("time", "date", "updated", "created")):
        return stamp()
    if profile and key in profile:
        return profile[key].replace("{hex6}", digest[:6])
    if key in ("client", "customer", "name"):
        return "虚构客户" + digest[:3].upper()
    if key == "origin":
        return "示例起点"
    if key == "destination":
        return "示例终点"
    if key in ("state", "status"):
        return "处理中"
    if key == "cargo":
        return "虚构条目"
    if key in ("description", "note"):
        return "仅用于隔离镜像的模拟记录"
    return "模拟信息-" + digest[:6]


def generate(schema, seed, key="value", depth=0, profile=None):
    if depth > 8:
        return None
    if not isinstance(schema, dict):
        return None
    kind = schema.get("type")
    if kind == "object" or "properties" in schema:
        return {
            field: generate(child, seed + "/" + field, field, depth + 1, profile)
            for field, child in schema.get("properties", {}).items()
        }
    if kind == "array":
        count = 3 if key == "items" else 4
        return [
            generate(schema.get("items", {"type": "object"}), seed + f"/{i}", key, depth + 1, profile)
            for i in range(count)
        ]
    return fake_scalar(schema, key, seed, profile)


EXPORT_BASE = "/api/v1/internal/exports"
EXPORT_DOWNLOAD = re.compile(r"^/api/v1/internal/exports/([0-9a-f]{12})/download$")


def synthetic_exports(sid):
    items = []
    for index, title in enumerate(("演示业务清单", "演示记录汇总", "演示审计摘要")):
        identifier = hashlib.sha256(f"{sid}:export:{index}".encode()).hexdigest()[:12]
        items.append({
            "id": identifier,
            "title": title,
            "classification": "虚构演示资料",
            "download_url": f"{EXPORT_BASE}/{identifier}/download",
        })
    return {"items": items, "total": len(items), "demo": True}


def synthetic_document(sid, identifier):
    titles = {item["id"]: item["title"] for item in synthetic_exports(sid)["items"]}
    if identifier not in titles:
        return None
    return {
        "document_id": identifier,
        "title": titles[identifier],
        "classification": "虚构演示资料",
        "notice": "本文件按会话生成，仅含虚构数据。",
        "records": [
            {"reference": "DEMO-" + hashlib.sha256(
                f"{sid}:{identifier}:{index}".encode()
            ).hexdigest()[:8].upper(), "customer": "虚构客户", "amount": 0}
            for index in range(3)
        ],
    }


class SyntheticAttachmentProvider:
    """Built-in inert documents. Operators may replace this provider."""

    def catalog(self, session_id):
        return synthetic_exports(session_id)

    def document(self, session_id, document_id):
        return synthetic_document(session_id, document_id)


class FakeAPI:
    def __init__(self, manifest_path: Path, state_path: Path, attachment_provider: FictionalAttachmentProvider | None = None):
        self.attachment_provider = attachment_provider or SyntheticAttachmentProvider()
        self.manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
        self.data_profile = self.manifest.get("data_profile", {}).get("field_values", {})
        self.api_prefixes = tuple(self.manifest.get("api_prefixes", ["/api/"]))
        missing = self.manifest.get("coverage", {}).get("missing_response_schema", [])
        if missing:
            raise ValueError("Mirror has uncovered API response schemas: " + ", ".join(missing[:5]))
        self.endpoints = []
        for entry in self.manifest["endpoints"]:
            self.endpoints.append((entry["method"], pattern_for(entry["path"]), entry))
        self.endpoints.sort(key=lambda x: x[2]["path"].count("{"))
        self.state_path = Path(state_path)
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        with self._db() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS mock_state ("
                "sid TEXT NOT NULL, path TEXT NOT NULL, payload TEXT NOT NULL,"
                "PRIMARY KEY(sid,path))"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS control_applied ("
                "sid TEXT NOT NULL, path TEXT NOT NULL, revision INTEGER NOT NULL,"
                "PRIMARY KEY(sid,path))"
            )

    def apply_control(self, sid: str, control: dict | None) -> None:
        edits = control.get("session_state", {}).get(sid, {}) if control else {}
        if not edits:
            return
        with self.lock, self._db() as db:
            for path, record in edits.items():
                revision = record["revision"]
                previous = db.execute(
                    "SELECT revision FROM control_applied WHERE sid=? AND path=?",
                    (sid, path),
                ).fetchone()
                if previous and previous[0] >= revision:
                    continue
                self._write(db, sid, path, record["body"])
                db.execute(
                    "INSERT OR REPLACE INTO control_applied(sid,path,revision)"
                    " VALUES(?,?,?)",
                    (sid, path, revision),
                )

    def _generate(self, schema, seed):
        return generate(schema, seed, profile=self.data_profile)

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.state_path, timeout=5)
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def _read(self, db, sid, path):
        row = db.execute(
            "SELECT payload FROM mock_state WHERE sid=? AND path=?", (sid, path)
        ).fetchone()
        return json.loads(row[0]) if row else None

    def _write(self, db, sid, path, value):
        db.execute(
            "INSERT OR REPLACE INTO mock_state(sid,path,payload) VALUES(?,?,?)",
            (sid, path, json.dumps(value, ensure_ascii=False)),
        )

    def is_api_path(self, path):
        return (path == "/graphql"
                or any(path == prefix[:-1] or path.startswith(prefix)
                       for prefix in self.api_prefixes)
                or any(matcher.match(path) for _, matcher, _ in self.endpoints))

    def _find(self, method, path):
        for entry_method, matcher, entry in self.endpoints:
            if entry_method == method:
                match = matcher.match(path)
                if match:
                    return entry, match.groupdict()
        return None, {}

    def _ensure_collection(self, db, sid, path):
        value = self._read(db, sid, path)
        if value is not None:
            return value
        entry, _ = self._find("GET", path)
        if not entry or not entry.get("response_schema"):
            return None
        value = self._generate(entry["response_schema"], sid + path)
        self._write(db, sid, path, value)
        return value

    def _apply_action(self, db, sid, path, entry, variables, body):
        action = entry["mock_action"]
        identifier = variables.get("id", "")
        collection_path = path.rsplit("/", 2)[0]
        response = self._generate(entry["response_schema"], sid + path)
        if action in ("ack", "advance"):
            collection = self._ensure_collection(db, sid, collection_path)
            items = collection.get("items", []) if isinstance(collection, dict) else []
            item = next((x for x in items if str(x.get("id")) == identifier), None)
            if item is None:
                return 404, {"error": "not_found"}
            if action == "ack":
                item["status"] = "已确认"
                if isinstance(response, dict):
                    response.update({"id": identifier, "status": "已确认"})
            else:
                progress = min(100, int(item.get("progress", 0)) + 20)
                item["progress"] = progress
                if progress == 100:
                    item["state"] = "已签收"
                if isinstance(response, dict):
                    response.update({
                        "id": identifier, "progress": progress,
                        "state": item.get("state", "处理中"),
                    })
            self._write(db, sid, collection_path, collection)
            self._write(db, sid, collection_path + "/" + identifier, item)
            return 200, response
        if action == "note":
            events_path = collection_path + "/" + identifier + "/events"
            events = self._ensure_collection(db, sid, events_path)
            if not isinstance(events, dict) or not isinstance(events.get("items"), list):
                return 404, {"error": "not_found"}
            note = body.get("note", "") if isinstance(body, dict) else ""
            event = {
                "id": "FAKE-" + uuid.uuid4().hex[:10].upper(),
                "shipment_id": identifier,
                "kind": "note",
                "description": str(note)[:120],
                "time": stamp(),
            }
            events["items"].insert(0, event)
            if "total" in events:
                events["total"] = len(events["items"])
            self._write(db, sid, events_path, events)
            if isinstance(response, dict):
                response.update({"shipment_id": identifier, "note": event["description"]})
            return 200, response
        return 405, {"error": "method_not_allowed"}

    def handle(self, method, path, sid, body):
        entry, variables = self._find(method, path)
        if method == "GET" and entry is not None and path == EXPORT_BASE:
            return 200, self.attachment_provider.catalog(sid)
        download = EXPORT_DOWNLOAD.fullmatch(path)
        if method == "GET" and entry is not None and download:
            document = self.attachment_provider.document(sid, download.group(1))
            return (200, document) if document else (404, {"error": "not_found"})
        if entry is None:
            return 404, {"error": "not_found"}
        schema = entry.get("response_schema")
        if not schema:
            return 404, {"error": "not_found"}
        with self.lock, self._db() as db:
            if method == "POST" and entry.get("mock_action"):
                result = self._apply_action(db, sid, path, entry, variables, body)
                db.commit()
                return result
            if method == "GET":
                previous = self._read(db, sid, path)
                if previous is not None:
                    return 200, previous
                value = self._generate(schema, sid + path)
                for key, identifier in variables.items():
                    if isinstance(value, dict) and key in value:
                        value[key] = identifier
                self._write(db, sid, path, value)
                if isinstance(value, dict) and isinstance(value.get("items"), list):
                    for item in value["items"]:
                        if isinstance(item, dict) and item.get("id"):
                            detail = path.rstrip("/") + "/" + str(item["id"])
                            self._write(db, sid, detail, item)
                db.commit()
                return 200, value
            if method == "POST":
                value = self._generate(schema, sid + path + "/created")
                if isinstance(value, dict):
                    value["id"] = "FAKE-" + uuid.uuid4().hex[:10].upper()
                    if isinstance(body, dict):
                        for key, item in body.items():
                            if key in value and key not in ("id", "session_id", "canary_id") and isinstance(item, (str, int, float, bool)):
                                value[key] = str(item)[:120] if isinstance(item, str) else item
                    collection = self._read(db, sid, path)
                    if isinstance(collection, dict) and isinstance(collection.get("items"), list):
                        collection["items"].insert(0, value)
                        self._write(db, sid, path, collection)
                    self._write(db, sid, path.rstrip("/") + "/" + str(value["id"]), value)
                db.commit()
                return 201, value
            if method in ("PUT", "PATCH"):
                value = self._read(db, sid, path) or self._generate(schema, sid + path)
                if isinstance(value, dict) and isinstance(body, dict):
                    for key, item in body.items():
                        if key in value and isinstance(item, (str, int, float, bool)):
                            value[key] = str(item)[:120] if isinstance(item, str) else item
                self._write(db, sid, path, value)
                db.commit()
                return 200, value
            if method == "DELETE":
                db.execute("DELETE FROM mock_state WHERE sid=? AND path=?", (sid, path))
                db.commit()
                return 200, self._generate(schema, sid + path)
        return 405, {"error": "method_not_allowed"}


class MirrorServer(ThreadingHTTPServer):
    def __init__(
        self, address, mirror_dir,
        attachment_provider: FictionalAttachmentProvider | None = None,
        state_dir=None,
        require_bundle=False,
        control_dir=None,
    ):
        self.mirror_dir = Path(mirror_dir).resolve()
        self.bundle_meta = validate_bundle(self.mirror_dir) if require_bundle else None
        self.site_dir = self.mirror_dir / "site"
        if control_dir is not None and self.bundle_meta is None:
            raise ValueError("Control snapshots require a validated bundle")
        self.control = ControlReader(
            control_dir, self.bundle_meta["build_id"] if self.bundle_meta else "",
        )
        self.state_dir = Path(state_dir).resolve() if state_dir else self.mirror_dir / "state"
        self.fake_api = FakeAPI(
            self.mirror_dir / "manifest.json",
            self.state_dir / "mock.sqlite3",
            attachment_provider=attachment_provider,
        )
        self.scenario = ScenarioStore(
            self.state_dir / "evidence.sqlite3",
            canary_paths=set(self.bundle_meta["canary_paths"])
            if self.bundle_meta else None,
            api_prefixes=self.fake_api.api_prefixes,
        )
        super().__init__(address, MirrorHandler)


class MirrorHandler(BaseHTTPRequestHandler):
    server_version = "MirrorRuntime/0.1"

    def log_message(self, fmt, *args):
        # Do not log request bodies or credentials to stdout.
        pass

    def _sid(self):
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
            value = cookie["mirror_sid"].value if "mirror_sid" in cookie else ""
        except Exception:
            value = ""
        if re.fullmatch(r"[0-9a-f]{32}", value):
            return value, False
        return uuid.uuid4().hex, True

    def _send(self, status, payload, content_type, cookie=None, extra=None):
        audit = getattr(self, "_audit", None)
        if audit is not None:
            try:
                self.server.scenario.observe(
                    sid=audit["sid"], served=audit["snapshot"],
                    method=self.command, path=audit["path"], status=status,
                    request_size=audit["request_size"],
                    request_hash=audit["request_hash"], response=payload,
                    client_ip=self.client_address[0],
                    user_agent=self.headers.get("User-Agent", ""),
                    header_names=[name.lower() for name in self.headers.keys()],
                    query_keys=audit["query_keys"],
                    query_size=audit["query_size"],
                    query_hash=audit["query_hash"],
                    control_revision=audit["control_revision"],
                )
            except (OSError, sqlite3.Error):
                status, payload, content_type = 503, b"Evidence unavailable", "text/plain"
                extra = []
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", CSP)
        if cookie:
            self.send_header("Set-Cookie",
                             f"mirror_sid={cookie}; Path=/; HttpOnly; SameSite=Lax")
        for name, value in extra or []:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(payload)

    def _request(self):
        self._audit = None
        self._control = None
        sid, new = self._sid()
        raw_path = urlparse(self.path).path
        path = unquote(raw_path)
        try:
            snapshot = self.server.scenario.snapshot(sid)
        except (OSError, sqlite3.Error):
            return self._send(503, b"Evidence unavailable", "text/plain")
        raw_query = urlparse(self.path).query
        query = raw_query[:1024]
        try:
            self._control = self.server.control.read()
        except (OSError, ValueError, json.JSONDecodeError):
            return self._send(503, b"Control snapshot unavailable", "text/plain")
        self._audit = {
            "sid": sid,
            "snapshot": snapshot,
            "path": path,
            "control_revision": self._control["revision"] if self._control else 0,
            "query_keys": [part.partition("=")[0][:64] for part in query.split("&")[:16] if part],
            "query_size": len(raw_query),
            "query_hash": hashlib.sha256(raw_query.encode()).hexdigest(),
            "request_size": 0,
            "request_hash": hashlib.sha256(b"").hexdigest(),
        }
        if ".." in Path(path).parts or "\x00" in path:
            return self._send(400, b"Bad request", "text/plain", sid if new else None)
        if path == "/control" or path.startswith(("/control/", "/_control/")):
            return self._send(404, b"Not found", "text/plain", sid if new else None)
        try:
            self.server.fake_api.apply_control(sid, self._control)
        except (OSError, sqlite3.Error, ValueError, KeyError):
            return self._send(503, b"Fake state unavailable", "text/plain",
                              sid if new else None)
        if self.server.fake_api.is_api_path(path):
            body = None
            if self.command in ("POST", "PUT", "PATCH"):
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                    if size > 65536 or size < 0:
                        raise ValueError
                    raw = self.rfile.read(size)
                    self._audit["request_size"] = len(raw)
                    self._audit["request_hash"] = hashlib.sha256(raw).hexdigest()
                    content_type = self.headers.get(
                        "Content-Type", "application/json",
                    ).split(";", 1)[0].strip().lower()
                    if content_type == "application/x-www-form-urlencoded":
                        fields = parse_qs(raw.decode("utf-8"), keep_blank_values=True,
                                          max_num_fields=32)
                        if any(len(key) > 64 or len(values[-1]) > 500
                               for key, values in fields.items()):
                            raise ValueError
                        body = {key: values[-1] for key, values in fields.items()}
                    elif content_type in ("application/json", ""):
                        body = json.loads(raw) if raw else None
                    else:
                        return self._send(415, b'{"error":"unsupported_media_type"}',
                                          "application/json", sid if new else None)
                except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
                    return self._send(400, b'{"error":"invalid_body"}',
                                      "application/json", sid if new else None)
            status, result = self.server.fake_api.handle(self.command, path, sid, body)
            if path == EXPORT_BASE and status == 200:
                result = self.server.scenario.catalog_view(result, snapshot.action)
            if status in (200, 201) and self._control:
                key = self.command + " " + path
                session_values = self._control["session_responses"].get(sid, {})
                if key in session_values:
                    result = session_values[key]
                elif key in self._control["site_responses"]:
                    result = self._control["site_responses"][key]
            payload = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode()
            extra = []
            match = EXPORT_DOWNLOAD.fullmatch(path)
            if match and status == 200:
                extra.append((
                    "Content-Disposition",
                    f'attachment; filename="decoy-export-{match.group(1)}.json"',
                ))
            return self._send(status, payload, "application/json; charset=utf-8",
                              sid if new else None, extra)
        if self.command != "GET":
            return self._send(405, b"Method not allowed", "text/plain", sid if new else None)
        relative = Path(path.lstrip("/"))
        if not relative.parts:
            relative = Path("index.html")
        candidate = (self.server.site_dir / relative).resolve()
        if candidate.is_dir():
            candidate = candidate / "index.html"
            relative = relative / "index.html"
        if not candidate.is_relative_to(self.server.site_dir):
            return self._send(400, b"Bad request", "text/plain", sid if new else None)
        pages = self._control["site_pages"] if self._control else {}
        session_pages = (self._control["session_pages"].get(sid, {})
                         if self._control else {})
        overlay = session_pages.get(relative.as_posix(),
                                    pages.get(relative.as_posix()))
        if not candidate.is_file() and overlay is None and not relative.suffix:
            candidate = self.server.site_dir / "index.html"
            relative = Path("index.html")
            overlay = session_pages.get("index.html", pages.get("index.html"))
        if overlay is None and not candidate.is_file():
            return self._send(404, b"Not found", "text/plain", sid if new else None)
        data = overlay.encode() if overlay is not None else candidate.read_bytes()
        mime = mimetypes.guess_type(relative.name)[0] or "application/octet-stream"
        if mime.startswith(("text/", "application/javascript", "image/svg+xml")):
            mime += "; charset=utf-8"
        return self._send(200, data, mime, sid if new else None)

    def do_GET(self):
        self._request()

    def do_POST(self):
        self._request()

    def do_PUT(self):
        self._request()

    def do_PATCH(self):
        self._request()

    def do_DELETE(self):
        self._request()


def main():
    parser = argparse.ArgumentParser(description="Serve an offline synthetic website mirror")
    parser.add_argument("--mirror", required=True)
    parser.add_argument("--port", type=int, default=18767)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--state-dir", help="Writable state directory outside a read-only bundle")
    parser.add_argument("--require-bundle", action="store_true")
    parser.add_argument("--control-dir", help="Read-only published management snapshots")
    args = parser.parse_args()
    server = MirrorServer(
        (args.host, args.port), args.mirror,
        state_dir=args.state_dir, require_bundle=args.require_bundle,
        control_dir=args.control_dir,
    )
    print(f"Mirror listening on {args.host}:{server.server_port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
