"""Local-only, session-sticky gateway for an origin and a synthetic mirror.

The mirror upstream remains local; the origin may use explicit HTTPS.
This is a testable boundary, not a production reverse proxy.
"""
from __future__ import annotations

from datetime import datetime, timezone
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit, unquote
import argparse
from contextlib import contextmanager
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import uuid

from .site_bundle import validate_bundle
from .contracts import DetectionDecision, RequestObservation, RouteDecision

MAX_BODY = 1024 * 1024
MAX_RESPONSE = 8 * 1024 * 1024
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class RuleDetector:
    """Only an explicit decoy hit can route a new session into the mirror."""

    def __init__(self, canary_paths: set[str] | None = None):
        self.canary_paths = canary_paths or {"/api/v1/internal/exports"}

    def assess(self, current: RequestObservation) -> DetectionDecision:
        ua = current.attributes.get("user_agent", "")
        marker = bool(re.search(r"(?i)\bart(?:ex|x)(?:[-/ ]|$)", ua))
        candidates = ("ARTEX-like",) if marker else ()
        if current.path in self.canary_paths:
            return DetectionDecision(
                risk_score=100,
                category="automated_probe",
                reasons=("explicit_decoy_path",),
                framework_candidates=candidates,
            )
        if marker:
            return DetectionDecision(
                risk_score=25,
                category="suspicious",
                reasons=("self_reported_framework_marker",),
                framework_candidates=candidates,
            )
        return DetectionDecision(risk_score=0, category="normal")


class StickyRouter:
    def choose(
        self, decision: DetectionDecision, previous: RouteDecision | None,
        routing_mode: str = "active",
    ) -> RouteDecision:
        if previous and previous.destination == "mirror":
            return RouteDecision("mirror", "session_already_pinned", True)
        if decision.risk_score >= 80:
            if routing_mode == "active":
                return RouteDecision("mirror", "explicit_decoy_hit", True)
            return RouteDecision("blocked", "diversion_draining", False)
        return RouteDecision("origin", "no_decoy_hit", False)


class GatewayState:
    def __init__(self, directory: Path):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.db_path = self.directory / "gateway.sqlite3"
        self.lock = threading.RLock()
        key_path = self.directory / "cookie.key"
        try:
            fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(secrets.token_bytes(32))
        except FileExistsError:
            pass
        self.key = key_path.read_bytes()
        with self._db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS sessions (
                    sid TEXT PRIMARY KEY,
                    destination TEXT NOT NULL DEFAULT 'origin',
                    mirror_cookie TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS evidence (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    at TEXT NOT NULL,
                    sid TEXT NOT NULL,
                    event_json TEXT NOT NULL,
                    prev_hash TEXT NOT NULL,
                    event_hash TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS mirror_rate (
                    sid TEXT PRIMARY KEY,
                    window_start REAL NOT NULL,
                    request_count INTEGER NOT NULL
                );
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

    def _signed(self, sid: str) -> str:
        signature = hmac.new(self.key, sid.encode(), hashlib.sha256).hexdigest()[:32]
        return sid + "." + signature

    def _read_sid(self, cookie_header: str) -> str | None:
        try:
            cookies = SimpleCookie()
            cookies.load(cookie_header)
            token = cookies["aa_sid"].value if "aa_sid" in cookies else ""
        except Exception:
            return None
        parts = token.split(".")
        if len(parts) != 2 or not re.fullmatch(r"[0-9a-f]{32}", parts[0]):
            return None
        expected = self._signed(parts[0])
        return parts[0] if hmac.compare_digest(token, expected) else None

    def session(self, cookie_header: str) -> tuple[str, str | None]:
        sid = self._read_sid(cookie_header)
        with self.lock, self._db() as db:
            if sid and db.execute("SELECT 1 FROM sessions WHERE sid=?", (sid,)).fetchone():
                return sid, None
            sid = uuid.uuid4().hex
            db.execute(
                "INSERT INTO sessions(sid,created_at) VALUES(?,?)", (sid, now())
            )
            db.commit()
            return sid, self._signed(sid)

    def decide(self, sid: str, detection: DetectionDecision,
               router: StickyRouter, routing_mode: str) -> RouteDecision:
        # The read and pin share a lock so concurrent requests cannot send
        # an already-diverted session back to the origin.
        with self.lock, self._db() as db:
            row = db.execute(
                "SELECT destination FROM sessions WHERE sid=?", (sid,)
            ).fetchone()
            if row is None:
                raise ValueError("Unknown gateway session")
            previous = (RouteDecision("mirror", "session_already_pinned", True)
                        if row[0] == "mirror" else None)
            decision = router.choose(detection, previous, routing_mode)
            if decision.destination == "mirror":
                db.execute(
                    "UPDATE sessions SET destination='mirror' WHERE sid=?", (sid,)
                )
            return decision

    def allow_mirror_request(self, sid: str, per_minute: int) -> bool:
        current = time.time()
        with self.lock, self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT window_start,request_count FROM mirror_rate WHERE sid=?",
                (sid,),
            ).fetchone()
            if row is None or current - row[0] >= 60:
                db.execute(
                    "INSERT OR REPLACE INTO mirror_rate"
                    "(sid,window_start,request_count) VALUES(?,?,1)",
                    (sid, current),
                )
                return True
            if row[1] >= per_minute:
                return False
            db.execute(
                "UPDATE mirror_rate SET request_count=request_count+1 WHERE sid=?",
                (sid,),
            )
            return True

    def mirror_cookie(self, sid: str) -> str | None:
        with self.lock, self._db() as db:
            row = db.execute(
                "SELECT mirror_cookie FROM sessions WHERE sid=?", (sid,)
            ).fetchone()
        return row[0] if row else None

    def save_mirror_cookie(self, sid: str, cookie: str) -> None:
        if not re.fullmatch(r"[0-9a-f]{32}", cookie):
            return
        with self.lock, self._db() as db:
            db.execute(
                "UPDATE sessions SET mirror_cookie=? WHERE sid=?", (cookie, sid)
            )
            db.commit()

    def record(self, sid: str, event: dict) -> None:
        at = now()
        canonical = json.dumps(
            {"at": at, "sid": sid, "event": event},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        )
        with self.lock, self._db() as db:
            row = db.execute(
                "SELECT event_hash FROM evidence ORDER BY id DESC LIMIT 1"
            ).fetchone()
            previous = row[0] if row else "0" * 64
            digest = hashlib.sha256((previous + canonical).encode()).hexdigest()
            db.execute(
                "INSERT INTO evidence(at,sid,event_json,prev_hash,event_hash) "
                "VALUES(?,?,?,?,?)",
                (
                    at, sid,
                    json.dumps(event, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                    previous, digest,
                ),
            )
            db.commit()


def verify_evidence(path: Path) -> tuple[bool, int]:
    db = sqlite3.connect(path)
    previous = "0" * 64
    count = 0
    for at, sid, event_json, prev_hash, event_hash in db.execute(
        "SELECT at,sid,event_json,prev_hash,event_hash FROM evidence ORDER BY id"
    ):
        canonical = json.dumps(
            {"at": at, "sid": sid, "event": json.loads(event_json)},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        )
        expected = hashlib.sha256((previous + canonical).encode()).hexdigest()
        if previous != prev_hash or expected != event_hash:
            db.close()
            return False, count
        previous = event_hash
        count += 1
    db.close()
    return True, count


def upstream_url(value: str) -> str:
    parsed = urlsplit(value)
    if (parsed.scheme != "http" or parsed.hostname not in LOCAL_HOSTS
            or parsed.username is not None or parsed.password is not None):
        raise ValueError("Mirror upstream must be local HTTP without credentials")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError("Upstream must be an origin URL without path or query")
    _ = parsed.port
    return value.rstrip("/")


def origin_url(value: str) -> str:
    parsed = urlsplit(value)
    if parsed.scheme == "http":
        return upstream_url(value)
    if (parsed.scheme != "https" or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise ValueError("Origin upstream must be HTTPS or local HTTP")
    _ = parsed.port
    return value.rstrip("/")


def normalized_path(raw: str) -> str:
    parsed = urlsplit(raw)
    if not raw.startswith("/") or raw.startswith("//") or parsed.scheme or parsed.netloc:
        raise ValueError("Invalid request target")
    path = unquote(parsed.path, errors="strict")
    if (not path.startswith("/") or "//" in path or "\\" in path
            or "%" in path or any(part in (".", "..") for part in path.split("/"))
            or any(ord(char) < 32 or ord(char) == 127 for char in path)):
        raise ValueError("Ambiguous request path")
    return path


def origin_cookies(raw: str) -> str:
    try:
        parsed = SimpleCookie()
        parsed.load(raw)
    except Exception:
        return ""
    return "; ".join(
        f"{key}={morsel.value}" for key, morsel in parsed.items()
        if key not in ("aa_sid", "mirror_sid")
    )


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return None


class GatewayServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self, address, origin: str, mirror: str, state_dir: Path,
        canary_paths: set[str] | None = None,
        routing_mode_path: Path | None = None,
        max_mirror_requests_per_minute: int = 120,
    ):
        if (type(max_mirror_requests_per_minute) is not int
                or not 1 <= max_mirror_requests_per_minute <= 10000):
            raise ValueError("max_mirror_requests_per_minute must be 1..10000")
        self.max_mirror_requests_per_minute = max_mirror_requests_per_minute
        self.routing_mode_path = Path(routing_mode_path) if routing_mode_path else None
        self.origin = origin_url(origin)
        self.mirror = upstream_url(mirror)
        if self.origin == self.mirror:
            raise ValueError("Origin and mirror must be different services")
        self.state = GatewayState(state_dir)
        self.detector = RuleDetector(canary_paths)
        self.router = StickyRouter()
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), NoRedirect()
        )
        super().__init__(address, GatewayHandler)

    def routing_mode(self) -> str:
        if self.routing_mode_path is None:
            return "active"
        try:
            mode = self.routing_mode_path.read_text(encoding="ascii").strip()
        except (OSError, UnicodeError):
            return "drain"
        return mode if mode in ("active", "drain") else "drain"


class GatewayHandler(BaseHTTPRequestHandler):
    server_version = "AntiArtexGateway/0.1"

    def log_message(self, fmt, *args):
        pass

    def _send(self, status, body, content_type, new_cookie=None, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if new_cookie:
            self.send_header(
                "Set-Cookie",
                f"aa_sid={new_cookie}; Path=/; HttpOnly; SameSite=Lax",
            )
        for key, value in extra or []:
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _handle(self):
        try:
            path = normalized_path(self.path)
        except (ValueError, UnicodeError):
            return self._send(400, b"Bad request", "text/plain")
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length < 0 or length > MAX_BODY:
                raise ValueError
        except ValueError:
            return self._send(413, b"Request too large", "text/plain")
        body = self.rfile.read(length) if length else None
        sid, new_cookie = self.server.state.session(self.headers.get("Cookie", ""))
        observation = RequestObservation(
            session_id=sid,
            method=self.command,
            path=path,
            timestamp=now(),
            attributes={"user_agent": self.headers.get("User-Agent", "")[:160]},
        )
        detection = self.server.detector.assess(observation)
        routing_mode = self.server.routing_mode()
        decision = self.server.state.decide(
            sid, detection, self.server.router, routing_mode,
        )
        rejection = None
        if decision.destination == "blocked":
            rejection = (404, b"Not found", decision.reason)
        elif (decision.destination == "mirror"
              and not self.server.state.allow_mirror_request(
                  sid, self.server.max_mirror_requests_per_minute,
              )):
            rejection = (429, b"Too many requests", "mirror_rate_limited")
        if rejection:
            status, data, reason = rejection
            self.server.state.record(sid, {
                "method": self.command, "path": path[:300],
                "client_ip": self.client_address[0],
                "risk_score": detection.risk_score,
                "signals": detection.reasons,
                "framework_candidates": detection.framework_candidates,
                "destination": decision.destination, "route_reason": reason,
                "routing_mode": routing_mode, "status": status,
                "request_sha256": hashlib.sha256(body or b"").hexdigest(),
                "response_sha256": hashlib.sha256(data).hexdigest(),
            })
            extra = [("Retry-After", "60")] if status == 429 else None
            return self._send(status, data, "text/plain", new_cookie, extra)
        upstream = self.server.mirror if decision.destination == "mirror" else self.server.origin
        headers = {}
        for name in ("Accept", "Accept-Language", "User-Agent", "Content-Type"):
            value = self.headers.get(name)
            if value:
                headers[name] = value
        if decision.destination == "origin":
            cookies = origin_cookies(self.headers.get("Cookie", ""))
            if cookies:
                headers["Cookie"] = cookies
            if self.headers.get("Authorization"):
                headers["Authorization"] = self.headers["Authorization"]
        else:
            mirror_sid = self.server.state.mirror_cookie(sid)
            if mirror_sid:
                headers["Cookie"] = "mirror_sid=" + mirror_sid
        target = upstream + self.path
        request = urllib.request.Request(
            target, data=body, headers=headers, method=self.command
        )
        response_headers = []
        try:
            try:
                response = self.server.opener.open(request, timeout=5)
            except urllib.error.HTTPError as error:
                response = error
            with response:
                status = response.status
                data = response.read(MAX_RESPONSE + 1)
                if len(data) > MAX_RESPONSE:
                    raise ValueError("Upstream response exceeded limit")
                content_type = response.headers.get("Content-Type", "application/octet-stream")
                for value in response.headers.get_all("Set-Cookie", []):
                    if decision.destination == "mirror":
                        cookies = SimpleCookie()
                        cookies.load(value)
                        if "mirror_sid" in cookies:
                            self.server.state.save_mirror_cookie(
                                sid, cookies["mirror_sid"].value
                            )
                    elif not value.lower().startswith(("aa_sid=", "mirror_sid=")):
                        response_headers.append(("Set-Cookie", value))
                location = response.headers.get("Location")
                if location:
                    destination = urlsplit(location)
                    upstream_parts = urlsplit(upstream)
                    if destination.scheme and destination.netloc != upstream_parts.netloc:
                        if decision.destination == "mirror":
                            raise ValueError("Mirror attempted external redirect")
                    elif destination.scheme:
                        location = urlunsplit(("", "", destination.path, destination.query, destination.fragment))
                    response_headers.append(("Location", location))
                policy = response.headers.get("Content-Security-Policy")
                if policy:
                    response_headers.append(("Content-Security-Policy", policy))
                disposition = response.headers.get("Content-Disposition")
                if disposition and decision.destination == "mirror":
                    response_headers.append(("Content-Disposition", disposition))
        except (OSError, ValueError) as error:
            status = 502
            data = b"Upstream unavailable"
            content_type = "text/plain; charset=utf-8"
            response_headers = []
        self.server.state.record(sid, {
            "method": self.command,
            "path": path[:300],
            "client_ip": self.client_address[0],
            "risk_score": detection.risk_score,
            "signals": detection.reasons,
            "framework_candidates": detection.framework_candidates,
            "destination": decision.destination,
            "route_reason": decision.reason,
            "routing_mode": routing_mode,
            "mirror_sid_sha256": (
                hashlib.sha256(mirror_cookie.encode()).hexdigest()
                if decision.destination == "mirror"
                and (mirror_cookie := self.server.state.mirror_cookie(sid))
                else None
            ),
            "status": status,
            "request_sha256": hashlib.sha256(body or b"").hexdigest(),
            "response_sha256": hashlib.sha256(data).hexdigest(),
        })
        return self._send(status, data, content_type, new_cookie, response_headers)

    def do_GET(self):
        self._handle()

    def do_POST(self):
        self._handle()

    def do_PUT(self):
        self._handle()

    def do_PATCH(self):
        self._handle()

    def do_DELETE(self):
        self._handle()


def main():
    parser = argparse.ArgumentParser(description="Run the local Anti-Artex routing prototype")
    parser.add_argument("--origin", required=True, help="Local HTTP origin URL")
    parser.add_argument("--mirror", required=True, help="Local HTTP mirror URL")
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--port", type=int, default=18768)
    parser.add_argument("--canary", action="append", default=[])
    parser.add_argument("--bundle", help="Validated mirror bundle containing canary paths")
    parser.add_argument("--routing-mode-file", type=Path,
                        help="Management-owned file containing active or drain")
    parser.add_argument("--max-mirror-requests-per-minute", type=int, default=120)
    args = parser.parse_args()
    if args.bundle and args.canary:
        parser.error("Use either --bundle or --canary")
    canaries = (
        set(validate_bundle(Path(args.bundle))["canary_paths"]) if args.bundle
        else set(args.canary) if args.canary else None
    )
    server = GatewayServer(
        ("127.0.0.1", args.port),
        args.origin,
        args.mirror,
        Path(args.state_dir),
        canaries,
        args.routing_mode_file,
        args.max_mirror_requests_per_minute,
    )
    print(f"Gateway listening on 127.0.0.1:{server.server_port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
