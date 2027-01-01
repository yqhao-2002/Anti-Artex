"""Read-only, authenticated dashboard for verified trial evidence."""
from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
from urllib.parse import parse_qs, urlsplit

from .trace_report import build_report

STATIC = Path(__file__).parent / "dashboard_static"
SESSION_ID = re.compile(r"/api/sessions/([0-9a-f]{32})\Z")
DIGEST = re.compile(r"[0-9a-f]{64}\Z")


def create_secret(directory: Path) -> dict:
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    password = secrets.token_urlsafe(32)
    raw_path = directory / "dashboard-password"
    digest_path = directory / "dashboard-token.sha256"
    if raw_path.exists() or digest_path.exists():
        raise ValueError("Dashboard secret already exists")
    fd = os.open(raw_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as stream:
            stream.write(password)
        digest = hashlib.sha256(password.encode()).hexdigest()
        fd = os.open(digest_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        with os.fdopen(fd, "w", encoding="ascii") as stream:
            stream.write(digest + "\n")
        digest_path.chmod(0o644)
    except Exception:
        raw_path.unlink(missing_ok=True)
        digest_path.unlink(missing_ok=True)
        raise
    return {"password_file": str(raw_path), "digest_file": str(digest_path)}


def summarize(report: dict) -> dict:
    sessions = []
    for entry in report["sessions"]:
        gateway = entry["gateway_events"]
        mirror = entry["mirror_events"]
        destinations = {event["destination"] for event in gateway}
        state = ("captured" if "mirror" in destinations else
                 "blocked" if "blocked" in destinations else "observed")
        candidates = sorted({
            name for event in gateway
            for name in event.get("framework_candidates", [])
            if isinstance(name, str)
        })
        last = max((event["at"] for event in gateway), default="")
        revisions = [event["control_revision"] for event in mirror
                     if type(event.get("control_revision")) is int]
        sessions.append({
            "id": entry["gateway_session_id"],
            "state": state,
            "first_seen": gateway[0]["at"] if gateway else "",
            "last_seen": last,
            "observed_source_ips": entry["source_ips_observed"],
            "gateway_requests": len(gateway),
            "mirror_requests": len(mirror),
            "last_path": gateway[-1]["path"] if gateway else "",
            "last_status": gateway[-1]["status"] if gateway else None,
            "framework_candidates": candidates,
            "max_control_revision": max(revisions, default=0),
        })
    sessions.sort(key=lambda item: item["last_seen"], reverse=True)
    states = {name: sum(item["state"] == name for item in sessions)
              for name in ("captured", "blocked", "observed")}
    return {
        "evidence_valid": True,
        "gateway_events": report["gateway_chain"]["count"],
        "mirror_events": report["mirror_chain"]["count"],
        "visible_sessions": len(sessions),
        "states": states,
        "event_window_per_chain": report["export_limit_per_chain"],
        "report_sha256": report["sha256"],
        "sessions": sessions,
    }


class DashboardServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, gateway_db: Path, mirror_db: Path,
                 password_digest_file: Path):
        self.gateway_db = Path(gateway_db)
        self.mirror_db = Path(mirror_db)
        digest = Path(password_digest_file).read_text(encoding="ascii").strip()
        if not DIGEST.fullmatch(digest):
            raise ValueError("Invalid dashboard password digest")
        self.password_digest = digest
        if not self.gateway_db.is_file() or not self.mirror_db.is_file():
            raise ValueError("Evidence databases are unavailable")
        super().__init__(address, DashboardHandler)

    def report(self) -> dict:
        return build_report(self.gateway_db, self.mirror_db, limit=5000)


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = "AntiArtexDashboard/0.1"

    def log_message(self, fmt, *args):
        pass

    def _send(self, status: int, body: bytes, content_type: str,
              extra: tuple[tuple[str, str], ...] = ()) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; connect-src 'self'; script-src 'self'; "
            "style-src 'self'; object-src 'none'; frame-ancestors 'none'",
        )
        for name, value in extra:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        raw = self.headers.get("Authorization", "")
        if len(raw) > 256 or not raw.startswith("Basic "):
            return False
        try:
            decoded = base64.b64decode(raw[6:], validate=True).decode("utf-8")
            username, password = decoded.split(":", 1)
        except (ValueError, UnicodeDecodeError, binascii.Error):
            return False
        return (hmac.compare_digest(username, "admin")
                and hmac.compare_digest(
                    hashlib.sha256(password.encode()).hexdigest(),
                    self.server.password_digest,
                ))

    def _serve(self) -> None:
        if not self._authorized():
            return self._send(
                401, b"Authentication required", "text/plain; charset=utf-8",
                (("WWW-Authenticate", 'Basic realm="Anti-Artex dashboard"'),),
            )
        parsed = urlsplit(self.path)
        if (not self.path.startswith("/") or self.path.startswith("//")
                or parsed.scheme or parsed.netloc):
            return self._send(404, b"Not found", "text/plain")
        path = parsed.path
        files = {
            "/": ("index.html", "text/html; charset=utf-8"),
            "/static/app.js": ("app.js", "application/javascript; charset=utf-8"),
            "/static/style.css": ("style.css", "text/css; charset=utf-8"),
        }
        if path in files:
            name, mime = files[path]
            return self._send(200, (STATIC / name).read_bytes(), mime)
        if path not in ("/api/overview",) and not SESSION_ID.fullmatch(path):
            return self._send(404, b"Not found", "text/plain")
        try:
            report = self.server.report()
            if path == "/api/overview":
                query = parse_qs(parsed.query, max_num_fields=2)
                limit = int(query.get("limit", ["100"])[0])
                if not 1 <= limit <= 200:
                    raise ValueError("Invalid limit")
                result = summarize(report)
                result["sessions"] = result["sessions"][:limit]
            else:
                sid = SESSION_ID.fullmatch(path).group(1)
                result = next((item for item in report["sessions"]
                               if item["gateway_session_id"] == sid), None)
                if result is None:
                    return self._send(404, b"Session not in evidence window", "text/plain")
                result = {
                    "id": sid,
                    "observed_source_ips": result["source_ips_observed"],
                    "gateway_events": result["gateway_events"][-100:],
                    "mirror_events": result["mirror_events"][-100:],
                }
            return self._send(
                200, json.dumps(result, ensure_ascii=False,
                                separators=(",", ":")).encode(),
                "application/json; charset=utf-8",
            )
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
            status = 400 if str(exc) == "Invalid limit" else 503
            return self._send(
                status, b'{"error":"evidence_unavailable"}',
                "application/json; charset=utf-8",
            )

    def do_GET(self):
        self._serve()

    def do_POST(self):
        if not self._authorized():
            return self._send(
                401, b"Authentication required", "text/plain; charset=utf-8",
                (("WWW-Authenticate", 'Basic realm="Anti-Artex dashboard"'),),
            )
        self._send(405, b"Read only", "text/plain; charset=utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only verified evidence dashboard")
    sub = parser.add_subparsers(dest="command", required=True)
    creator = sub.add_parser("init-secret")
    creator.add_argument("--directory", type=Path, required=True)
    server = sub.add_parser("serve")
    server.add_argument("--gateway-db", type=Path, required=True)
    server.add_argument("--mirror-db", type=Path, required=True)
    server.add_argument("--password-sha256-file", type=Path, required=True)
    server.add_argument("--host", default="127.0.0.1")
    server.add_argument("--port", type=int, default=18770)
    args = parser.parse_args()
    if args.command == "init-secret":
        print(json.dumps(create_secret(args.directory)))
        return
    dashboard = DashboardServer(
        (args.host, args.port), args.gateway_db, args.mirror_db,
        args.password_sha256_file,
    )
    print(f"Dashboard listening on {args.host}:{dashboard.server_port}", flush=True)
    dashboard.serve_forever()


if __name__ == "__main__":
    main()
