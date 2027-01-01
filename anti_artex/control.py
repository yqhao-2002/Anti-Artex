"""Offline control snapshots; only management processes can publish changes."""
from __future__ import annotations

import copy
import fcntl
import hashlib
from html import escape
import json
import os
from pathlib import Path
import re
import tempfile
import threading

from .mirror_builder import Inventory
from .site_agent import _path, _validate_text
from .site_bundle import validate_bundle

MAX_SNAPSHOT = 2 * 1024 * 1024
MAX_CHANGE = 128 * 1024
SESSION_ID = re.compile(r"[0-9a-f]{32}\Z")
FORBIDDEN_PAGE = ("control/", "_control/")
FORM_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,31}\Z")
CREDENTIAL_FIELD = re.compile(r"password|passwd|secret|token|api.?key|otp|密码|验证码", re.I)


def _canonical(value: dict) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode()


def _seal(value: dict) -> dict:
    result = dict(value)
    result["sha256"] = hashlib.sha256(_canonical(value)).hexdigest()
    return result


def _check_snapshot(value: dict, bundle_id: str) -> dict:
    if not isinstance(value, dict) or value.get("format_version") != 1:
        raise ValueError("Invalid control snapshot")
    if value.get("bundle_id") != bundle_id or type(value.get("revision")) is not int:
        raise ValueError("Control snapshot belongs to another bundle")
    digest = value.get("sha256")
    body = {key: item for key, item in value.items() if key != "sha256"}
    if digest != hashlib.sha256(_canonical(body)).hexdigest():
        raise ValueError("Control snapshot digest mismatch")
    for key in ("site_pages", "session_pages", "site_responses",
                "session_responses", "session_state"):
        if key not in value:
            value[key] = {}
        if not isinstance(value[key], dict):
            raise ValueError("Invalid control snapshot section")
    return value


def _shape(value, schema: dict, depth: int = 0) -> bool:
    if depth > 8 or not isinstance(schema, dict):
        return False
    kind = schema.get("type")
    if kind == "object":
        if not isinstance(value, dict):
            return False
        props = schema.get("properties") or {}
        if not isinstance(props, dict) or any(key not in props for key in value):
            return False
        required = schema.get("required") or []
        return (all(key in value for key in required)
                and all(_shape(item, props[key], depth + 1) for key, item in value.items()))
    if kind == "array":
        return (isinstance(value, list) and len(value) <= 50
                and all(_shape(item, schema.get("items", {}), depth + 1) for item in value))
    if kind == "string":
        return isinstance(value, str) and len(value) <= 500 and not re.search(
            r"https?://|-----BEGIN [A-Z ]+PRIVATE KEY-----", value, re.I)
    if kind == "integer":
        return type(value) is int
    if kind == "number":
        return type(value) in (int, float)
    if kind == "boolean":
        return type(value) is bool
    if kind == "null":
        return value is None
    return False


class ControlReader:
    """Mirror-side read-only view. The decoy never gets a publishing method."""

    def __init__(self, directory: Path | None, bundle_id: str):
        self.path = Path(directory) / "current.json" if directory else None
        self.bundle_id = bundle_id
        self.lock = threading.Lock()
        self.mtime = None
        self.current = None

    def read(self) -> dict | None:
        if self.path is None or not self.path.exists():
            return None
        with self.lock:
            mtime = self.path.stat().st_mtime_ns
            if mtime != self.mtime:
                raw = self.path.read_bytes()
                if len(raw) > MAX_SNAPSHOT:
                    raise ValueError("Control snapshot is oversized")
                self.current = _check_snapshot(json.loads(raw), self.bundle_id)
                self.mtime = mtime
            return self.current



class ControlStore:
    """Management-side unified change interface; no public HTTP listener."""

    def __init__(self, bundle: Path, directory: Path):
        self.bundle = Path(bundle).resolve()
        self.meta = validate_bundle(self.bundle)
        self.manifest = json.loads((self.bundle / "manifest.json").read_text())
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.current_path = self.directory / "current.json"
        self.lock_path = self.directory / ".lock"
        self.routes = {(item["method"], item["path"]): item
                       for item in self.manifest["endpoints"]}

    def _read(self) -> dict:
        if not self.current_path.exists():
            return _seal({
                "format_version": 1, "bundle_id": self.meta["build_id"],
                "revision": 0, "site_pages": {}, "session_pages": {},
                "site_responses": {}, "session_responses": {},
                "session_state": {},
            })
        raw = self.current_path.read_bytes()
        if len(raw) > MAX_SNAPSHOT:
            raise ValueError("Control snapshot is oversized")
        return _check_snapshot(json.loads(raw), self.meta["build_id"])

    def _write(self, value: dict) -> None:
        sealed = _seal(value)
        data = _canonical(sealed)
        if len(data) > MAX_SNAPSHOT:
            raise ValueError("Control snapshot is oversized")
        versions = self.directory / "versions"
        versions.mkdir(exist_ok=True)
        for destination in (versions / f'{value["revision"]:08d}.json',
                            self.current_path):
            fd, name = tempfile.mkstemp(prefix=".snapshot-", dir=self.directory)
            try:
                os.fchmod(fd, 0o644)
                with os.fdopen(fd, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(name, destination)
            finally:
                if os.path.exists(name):
                    os.unlink(name)

    def _validate_page(self, path: str, content: str, pages: dict) -> None:
        if not isinstance(content, str) or len(content.encode()) > MAX_CHANGE:
            raise ValueError("Invalid page content")
        target = _path(self.bundle / "site", path)
        if path.startswith(FORBIDDEN_PAGE):
            raise ValueError("Management paths cannot be published")
        _validate_text(target, content, self.bundle / "site")
        with tempfile.TemporaryDirectory(prefix="anti-artex-page-") as directory:
            root = Path(directory)
            for name, value in pages.items():
                item = _path(root, name)
                item.parent.mkdir(parents=True, exist_ok=True)
                item.write_text(value, encoding="utf-8")
            inventory = Inventory()
            inventory.from_frontend(root)
        unknown = sorted(set(inventory.endpoints) - set(self.routes))
        if unknown:
            raise ValueError("Page introduces unknown API routes: " + str(unknown[:5]))

    def _form_html(self, op: dict) -> str:
        path, action = op.get("path"), op.get("action")
        if (not isinstance(path, str) or Path(path).suffix.lower() not in (".html", ".htm")
                or not isinstance(action, str)
                or ("POST", action) not in self.routes or "{" in action):
            raise ValueError("Form requires an HTML page and declared exact POST route")
        title = op.get("title")
        fields = op.get("fields")
        if (not isinstance(title, str) or not 1 <= len(title) <= 80
                or not isinstance(fields, list) or not 1 <= len(fields) <= 8):
            raise ValueError("Invalid form title or fields")
        rendered = []
        seen = set()
        for field in fields:
            if not isinstance(field, dict):
                raise ValueError("Invalid form field")
            name, label, kind = (field.get("name"), field.get("label"),
                                 field.get("type", "text"))
            if (not isinstance(name, str) or not FORM_NAME.fullmatch(name)
                    or not isinstance(label, str) or not 1 <= len(label) <= 60
                    or CREDENTIAL_FIELD.search(name + " " + label)
                    or name in seen or kind not in ("text", "number", "textarea")):
                raise ValueError("Invalid or credential-seeking form field")
            seen.add(name)
            control = (f'<textarea name="{escape(name)}" maxlength="120"></textarea>'
                       if kind == "textarea" else
                       f'<input name="{escape(name)}" type="{kind}" maxlength="120">')
            rendered.append(f"<label>{escape(label)} {control}</label>")
        return (
            '<!doctype html><html lang="zh"><meta charset="utf-8">'
            f"<title>{escape(title)}</title><main><h1>{escape(title)}</h1>"
            f'<form method="post" action="{escape(action)}">'
            + "".join(rendered)
            + '<button type="submit">提交</button></form></main></html>'
        )

    def apply(self, change: dict) -> dict:
        if not isinstance(change, dict) or change.get("format_version") != 1:
            raise ValueError("Invalid change set")
        if change.get("bundle_id") != self.meta["build_id"]:
            raise ValueError("Change set targets another bundle")
        ops = change.get("ops")
        if not isinstance(ops, list) or not 1 <= len(ops) <= 8:
            raise ValueError("Change set needs 1..8 operations")
        scope = change.get("scope")
        sid = change.get("session_id")
        if scope not in ("site", "session"):
            raise ValueError("Invalid change scope")
        if scope == "session" and (not isinstance(sid, str) or not SESSION_ID.fullmatch(sid)):
            raise ValueError("Invalid session ID")
        with self.lock_path.open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            current = self._read()
            if change.get("base_revision") != current["revision"]:
                raise ValueError("Stale change revision")
            result = copy.deepcopy({key: item for key, item in current.items()
                                    if key != "sha256"})
            for op in ops:
                if not isinstance(op, dict):
                    raise ValueError("Invalid change operation")
                kind = op.get("type")
                if kind in ("api.response.set", "api.response.reset",
                            "api.state.set"):
                    path = op.get("path")
                    method = "GET" if kind == "api.state.set" else op.get("method", "GET")
                    if not isinstance(path, str) or not isinstance(method, str):
                        raise ValueError("Response route is not editable")
                    route = (method, path)
                    if (method not in ("GET", "POST", "PUT", "PATCH")
                            or route not in self.routes or "{" in path
                            or path.startswith("/api/v1/internal/exports")
                            or path in self.meta["canary_paths"]):
                        raise ValueError("Response route is not editable")
                    if kind == "api.state.set" and scope != "session":
                        raise ValueError("Fake state requires session scope")
                    if kind.endswith(".set"):
                        body = op.get("body")
                        if (len(_canonical(body)) > MAX_CHANGE
                                or not _shape(body, self.routes[route]["response_schema"])):
                            raise ValueError("Response does not match declared schema")
                    if kind == "api.state.set":
                        result["session_state"].setdefault(sid, {})[path] = {
                            "revision": current["revision"] + 1, "body": body,
                        }
                    else:
                        target = (result["site_responses"] if scope == "site"
                                  else result["session_responses"].setdefault(sid, {}))
                        key = method + " " + path
                        if kind.endswith(".reset"):
                            target.pop(key, None)
                        else:
                            target[key] = body
                elif kind in ("page.set", "page.reset", "form.set"):
                    path = op.get("path")
                    if not isinstance(path, str):
                        raise ValueError("Invalid page path")
                    _path(self.bundle / "site", path)
                    pages = (result["site_pages"] if scope == "site"
                             else result["session_pages"].setdefault(sid, {}))
                    if kind == "page.reset":
                        pages.pop(path, None)
                    else:
                        content = (self._form_html(op) if kind == "form.set"
                                   else op.get("content"))
                        pages[path] = content
                        self._validate_page(path, content, pages)
                else:
                    raise ValueError("Unsupported change operation")
            result["revision"] += 1
            self._write(result)
            return {"revision": result["revision"],
                    "sha256": hashlib.sha256(_canonical(result)).hexdigest()}

def main() -> None:
    import argparse
    parser = argparse.ArgumentParser(description="Apply a management-only mirror change set")
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--control-dir", type=Path, required=True)
    parser.add_argument("--changeset", type=Path, required=True)
    args = parser.parse_args()
    change = json.loads(args.changeset.read_text(encoding="utf-8"))
    print(json.dumps(ControlStore(args.bundle, args.control_dir).apply(change)))


if __name__ == "__main__":
    main()
