"""Build a self-contained frontend snapshot and an evidence-based API inventory.

The builder never copies backend code, credentials, databases, or API response values.
"""
from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlparse, unquote
import argparse
import json
import re
import shutil
import urllib.request

ASSET_SUFFIXES = {
    ".html", ".htm", ".js", ".css", ".svg", ".png", ".jpg", ".jpeg",
    ".webp", ".gif", ".ico", ".woff", ".woff2", ".ttf",
}
MAX_FILE = 8 * 1024 * 1024
API_LITERAL = re.compile(r"/(?:api|graphql)(?:/[A-Za-z0-9_$\{\}./-]+)*")
SOURCE_ROUTES = [
    re.compile(r"@(?:app|router|bp|api)\.(get|post|put|patch|delete)\(\s*['\"]([^'\"]+)", re.I),
    re.compile(r"\b(?:app|router)\.(get|post|put|patch|delete)\(\s*['\"]([^'\"]+)", re.I),
    re.compile(r"\b(GET|POST|PUT|PATCH|DELETE)\(\s*['\"]([^'\"]+)", re.I),
]


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        for key in ("href", "src"):
            if key in values:
                self.links.append(values[key])


def schema_from_value(value):
    """Keep only shape and scalar types; never persist sample values."""
    if isinstance(value, dict):
        return {
            "type": "object",
            "properties": {str(k): schema_from_value(v) for k, v in value.items()},
        }
    if isinstance(value, list):
        return {"type": "array", "items": schema_from_value(value[0]) if value else {"type": "object"}}
    if isinstance(value, bool):
        return {"type": "boolean"}
    if isinstance(value, int):
        return {"type": "integer"}
    if isinstance(value, float):
        return {"type": "number"}
    if value is None:
        return {"type": "string"}
    return {"type": "string"}


def schema_shape(schema, depth=0):
    """Keep only field names and types from a request schema."""
    if not isinstance(schema, dict) or depth > 8:
        return {}
    result = {}
    if isinstance(schema.get("type"), str):
        result["type"] = schema["type"]
    if isinstance(schema.get("properties"), dict):
        result["properties"] = {
            str(key): schema_shape(value, depth + 1)
            for key, value in list(schema["properties"].items())[:80]
        }
    if isinstance(schema.get("items"), dict):
        result["items"] = schema_shape(schema["items"], depth + 1)
    return result


def normalize_path(raw: str) -> str:
    path = urlparse(raw).path or "/"
    path = re.sub(r"\$" + r"\{[^}]+\}", "{id}", path)
    path = re.sub(r"/[0-9a-f]{8}-[0-9a-f-]{20,}", "/{id}", path, flags=re.I)
    path = re.sub(r"/(?:LG|R)-[A-Za-z0-9-]{6,}", "/{id}", path)
    path = re.sub(r"/[0-9a-fA-F]{8}-[0-9a-fA-F-]{20,}(?=/|$)", "/{id}", path)
    path = re.sub(r"/[0-9a-fA-F]{12,}(?=/|$)", "/{id}", path)
    path = re.sub(r"/\d{3,}(?=/|$)", "/{id}", path)
    return path.rstrip("/") or "/"


def resolve_ref(schema, document, depth=0):
    if not isinstance(schema, dict) or depth > 8:
        return schema if isinstance(schema, dict) else {}
    ref = schema.get("$ref")
    if ref and ref.startswith("#/"):
        node = document
        for part in ref[2:].split("/"):
            part = part.replace("~1", "/").replace("~0", "~")
            node = node.get(part, {}) if isinstance(node, dict) else {}
        return resolve_ref(node, document, depth + 1)
    result = {k: v for k, v in schema.items() if k != "$ref"}
    if "properties" in result:
        result["properties"] = {
            k: resolve_ref(v, document, depth + 1)
            for k, v in result["properties"].items()
        }
    if "items" in result:
        result["items"] = resolve_ref(result["items"], document, depth + 1)
    return result


def load_document(path: Path):
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".json":
        return json.loads(text)
    try:
        import yaml
    except ImportError as exc:
        raise RuntimeError("YAML input requires PyYAML; use JSON instead") from exc
    return yaml.safe_load(text)


def python_handler_routes(text: str):
    """Extract routes from BaseHTTPRequestHandler-style do_METHOD methods."""
    import ast
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        names = {f"{prefix}_{method}" for prefix in ("do", "handle")
                 for method in ("GET", "POST", "PUT", "PATCH", "DELETE",
                                "get", "post", "put", "patch", "delete")}
        if node.name not in names:
            continue
        method = node.name.rsplit("_", 1)[-1].upper()
        for branch in ast.walk(node):
            if not isinstance(branch, ast.If):
                continue
            exact, starts, ends = [], [], []
            for part in ast.walk(branch.test):
                if (isinstance(part, ast.Compare) and isinstance(part.left, ast.Name)
                        and part.left.id == "path" and len(part.comparators) == 1):
                    right = part.comparators[0]
                    if isinstance(right, ast.Constant) and isinstance(right.value, str):
                        exact.append(right.value)
                    if isinstance(right, (ast.Tuple, ast.List)):
                        exact.extend(x.value for x in right.elts
                                     if isinstance(x, ast.Constant) and isinstance(x.value, str))
                if (isinstance(part, ast.Call) and isinstance(part.func, ast.Attribute)
                        and isinstance(part.func.value, ast.Name)
                        and part.func.value.id == "path" and part.args
                        and isinstance(part.args[0], ast.Constant)
                        and isinstance(part.args[0].value, str)):
                    if part.func.attr == "startswith":
                        starts.append(part.args[0].value)
                    elif part.func.attr == "endswith":
                        ends.append(part.args[0].value)
            for route in exact:
                if route.startswith("/api/"):
                    found.append((method, route))
            for prefix in starts:
                if prefix.startswith("/api/"):
                    route = prefix + "{id}" + (ends[0] if ends else "")
                    found.append((method, route))
    return found


class Inventory:
    def __init__(self):
        self.endpoints = {}
        self.warnings = []

    def add(self, method, path, source, schema=None, mock_action=None):
        method = method.upper()
        path = normalize_path(path)
        if not path.startswith("/") or method not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
            return
        key = (method, path)
        entry = self.endpoints.setdefault(key, {
            "method": method, "path": path, "sources": [], "response_schema": None,
        })
        if source not in entry["sources"]:
            entry["sources"].append(source)
        if schema and (entry["response_schema"] is None or source == "openapi"):
            entry["response_schema"] = schema
        if mock_action in ("ack", "advance", "note"):
            entry["mock_action"] = mock_action

    def from_openapi(self, path: Path):
        doc = load_document(path)
        for route, methods in doc.get("paths", {}).items():
            for method, operation in methods.items():
                if method.lower() not in ("get", "post", "put", "patch", "delete"):
                    continue
                responses = operation.get("responses", {}) if isinstance(operation, dict) else {}
                schema = None
                for status, response in responses.items():
                    if str(status).startswith("2"):
                        content = response.get("content", {}) if isinstance(response, dict) else {}
                        media = content.get("application/json", {})
                        schema = resolve_ref(media.get("schema", {}), doc)
                        break
                self.add(method, route, "openapi", schema, operation.get("x-mirror"))
                entry = self.endpoints.get((method.upper(), normalize_path(route)))
                if entry is not None and isinstance(operation, dict):
                    operation_id = operation.get("operationId")
                    if isinstance(operation_id, str):
                        entry["operation_id"] = operation_id[:100]
                    tags = operation.get("tags", [])
                    if isinstance(tags, list):
                        entry["tags"] = [tag[:60] for tag in tags[:10]
                                         if isinstance(tag, str)]
                    entry["requires_auth"] = bool(
                        operation.get("security", doc.get("security", []))
                    )
                    entry["auth_error_statuses"] = sorted(
                        str(status) for status in responses
                        if str(status) in ("401", "403")
                    )
                    body = operation.get("requestBody", {})
                    if isinstance(body, dict):
                        content = body.get("content")
                        media = content.get("application/json", {}) if isinstance(content, dict) else {}
                        if isinstance(media, dict):
                            request_schema = resolve_ref(media.get("schema", {}), doc)
                            shape = schema_shape(request_schema)
                            if shape:
                                entry["request_schema"] = shape

    def from_browser_inventory(self, path: Path):
        doc = json.loads(path.read_text(encoding="utf-8"))
        for item in doc.get("endpoints", []):
            self.add(item.get("method", "GET"), item.get("path", "/"),
                     "browser_observation", item.get("response_schema"))

    def from_har(self, path: Path):
        doc = load_document(path)
        for item in doc.get("log", {}).get("entries", []):
            request = item.get("request", {})
            method = request.get("method", "GET")
            url = request.get("url", "")
            route = urlparse(url).path
            response = item.get("response", {})
            content = response.get("content", {})
            if not route.startswith("/") or not ("json" in content.get("mimeType", "").lower()
                    or route.startswith(("/api/", "/graphql", "/v1/", "/rest/"))):
                continue
            schema = None
            if "json" in content.get("mimeType", "") and content.get("text"):
                try:
                    schema = schema_from_value(json.loads(content["text"]))
                except (ValueError, TypeError):
                    pass
            self.add(method, url, "har_shape_only", schema)

    def from_frontend(self, root: Path):
        call = re.compile(r"\b(?:api|fetch)\(\s*['\"](/api/[^'\"]+)['\"]")
        verb_call = re.compile(
            r"\b(?:axios|client|http)\.(get|post|put|patch|delete)\("
            r"\s*['\"](/api/[^'\"]+)['\"]", re.I,
        )
        html_method = re.compile(
            r'<span[^>]*class=["\']method["\'][^>]*>\s*(GET|POST|PUT|PATCH|DELETE)'
            r'\s*</span>\s*<code>\s*(/api/[^<]+)</code>', re.I
        )
        html_link = re.compile(r'(?:href|action)=["\'](/api/[^"\']+)["\']', re.I)
        for file in root.rglob("*"):
            if not file.is_file() or file.suffix.lower() not in (".html", ".htm", ".js"):
                continue
            if file.stat().st_size > MAX_FILE:
                self.warnings.append(f"Skipped oversized frontend file: {file.name}")
                continue
            text = file.read_text(encoding="utf-8", errors="replace")
            if file.suffix.lower() == ".js":
                lines = text.splitlines()
                for line_index, line in enumerate(lines):
                    window = "\n".join(lines[line_index:line_index + 5])
                    matches = list(call.finditer(line))
                    for index, match in enumerate(matches):
                        next_call = call.search(window, match.end())
                        end = next_call.start() if next_call else min(len(window), match.end() + 600)
                        tail = window[match.end():end]
                        route = match.group(1)
                        if tail.lstrip().startswith("+"):
                            if route.endswith("/"):
                                route += "{id}"
                            route += "".join(re.findall(r'\+\s*["\'](/[^"\']+)["\']', tail))
                        verb = re.search(
                            r"\bmethod\s*:\s*['\"](GET|POST|PUT|PATCH|DELETE)['\"]",
                            tail, re.I,
                        )
                        method = verb.group(1).upper() if verb else "GET"
                        self.add(method, route, "frontend_call")
                    for match in verb_call.finditer(line):
                        self.add(match.group(1), match.group(2), "frontend_call")
            else:
                for match in html_method.finditer(text):
                    self.add(match.group(1), match.group(2), "html_documentation")
                for match in html_link.finditer(text):
                    self.add("GET", match.group(1), "html_link")

    def from_source(self, root: Path):
        suffixes = {".py", ".js", ".ts", ".go", ".java"}
        for file in root.rglob("*"):
            if not file.is_file() or file.suffix.lower() not in suffixes:
                continue
            if any(part in (".git", "node_modules", "venv", ".venv", "state") for part in file.parts):
                continue
            if file.stat().st_size > MAX_FILE:
                continue
            text = file.read_text(encoding="utf-8", errors="replace")
            if file.suffix.lower() == ".py":
                for method, route in python_handler_routes(text):
                    self.add(method, route, "python_handler")
            for pattern in SOURCE_ROUTES:
                for match in pattern.finditer(text):
                    if match.group(2).startswith("/"):
                        self.add(match.group(1), match.group(2), "source_route")

    def manifest(self, asset_count):
        endpoints = sorted(self.endpoints.values(), key=lambda x: (x["path"], x["method"]))
        unresolved = [
            f'{x["method"]} {x["path"]}' for x in endpoints
            if x["response_schema"] is None
        ]
        return {
            "format_version": 1,
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "asset_count": asset_count,
            "endpoints": endpoints,
            "coverage": {
                "discovered_routes": len(endpoints),
                "response_schema_known": len(endpoints) - len(unresolved),
                "missing_response_schema": unresolved,
                "warning": "A URL or frontend bundle cannot reveal every server-only route. "
                           "Supply source routes, OpenAPI, and sanitized HAR to improve coverage.",
            },
            "warnings": self.warnings,
        }


def validate_frontend_text(text: str, name: str, is_html: bool):
    if re.search(r"-----BEGIN [A-Z ]*PRIVATE KEY-----", text):
        raise ValueError(f"Private key material found in {name}")
    if re.search(r"\b(?:AKIA[0-9A-Z]{16}|sk-[A-Za-z0-9_-]{24,})\b", text):
        raise ValueError(f"Credential-like material found in {name}")
    if is_html:
        for match in re.finditer(r"<script\b([^>]*)>(.*?)</script\s*>", text, re.I | re.S):
            if "src=" not in match.group(1).lower() and match.group(2).strip():
                raise ValueError(
                    f"Inline script or embedded state found in {name}; "
                    "use a reviewed frontend build without live data"
                )


def external_urls(text: str, site_origin: str | None):
    if site_origin:
        text = text.replace(site_origin.rstrip("/"), "")
    urls = re.findall(r"https?://[^\s'\"<>\\)]+", text)
    return [x for x in urls if not x.startswith("http://www.w3.org/")]


def safe_copy_frontend(source: Path, target: Path, origin: str | None, inventory: Inventory):
    count = 0
    for file in source.rglob("*"):
        if file.is_symlink() or not file.is_file() or file.suffix.lower() not in ASSET_SUFFIXES:
            continue
        if any(part in (".git", "node_modules", "state", "venv", ".venv") for part in file.parts):
            continue
        if file.stat().st_size > MAX_FILE:
            inventory.warnings.append(f"Skipped oversized asset: {file.name}")
            continue
        relative = file.relative_to(source)
        dest = target / relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        if file.suffix.lower() in (".html", ".htm", ".js", ".css"):
            text = file.read_text(encoding="utf-8", errors="replace")
            validate_frontend_text(text, str(relative), file.suffix.lower() in (".html", ".htm"))
            urls = external_urls(text, origin)
            if urls:
                raise ValueError(f"External URL in {relative}: {urls[0]}. Map or remove it before building.")
            if origin:
                text = text.replace(origin.rstrip("/"), "")
            dest.write_text(text, encoding="utf-8")
        else:
            shutil.copy2(file, dest)
        count += 1
    inventory.from_frontend(target)
    return count


def safe_url_path(url_path: str, content_type: str) -> Path:
    path = unquote(urlparse(url_path).path)
    parts = Path(path.lstrip("/")).parts
    if ".." in parts or any(part.startswith(".") for part in parts):
        raise ValueError("Unsafe path in site capture")
    if not parts:
        return Path("index.html")
    result = Path(*parts)
    if "text/html" in content_type and result.suffix.lower() not in (".html", ".htm"):
        return result / "index.html"
    return result


def capture_public_site(url: str, target: Path, inventory: Inventory, max_pages=20):
    base = urlparse(url)
    if base.scheme not in ("http", "https") or not base.hostname:
        raise ValueError("URL must be HTTP(S)")
    origin = f"{base.scheme}://{base.netloc}"
    queue = deque([url])
    seen = set()
    count = 0
    while queue and count < max_pages:
        current = queue.popleft()
        parsed = urlparse(current)
        if parsed.netloc != base.netloc or parsed.scheme != base.scheme:
            continue
        if parsed.path.startswith(("/api/", "/graphql")) or parsed.query:
            continue
        clean = parsed._replace(fragment="").geturl()
        if clean in seen:
            continue
        seen.add(clean)
        request = urllib.request.Request(clean, headers={"User-Agent": "AntiArtexMirrorBuilder/0.1"})
        try:
            with urllib.request.urlopen(request, timeout=8) as response:
                content_type = response.headers.get("Content-Type", "").split(";")[0]
                data = response.read(MAX_FILE + 1)
        except Exception as exc:
            inventory.warnings.append(f"Could not capture {parsed.path}: {type(exc).__name__}")
            continue
        if len(data) > MAX_FILE:
            inventory.warnings.append(f"Skipped oversized response: {parsed.path}")
            continue
        if not (content_type.startswith(("text/html", "text/css", "application/javascript", "text/javascript", "image/"))
                or parsed.path.endswith((".js", ".css", ".svg", ".woff", ".woff2"))):
            continue
        try:
            relative = safe_url_path(parsed.path, content_type)
        except ValueError:
            continue
        dest = target / relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        if content_type.startswith(("text/html", "text/css", "application/javascript", "text/javascript")):
            text = data.decode("utf-8", errors="replace")
            validate_frontend_text(text, parsed.path, content_type.startswith("text/html"))
            urls = external_urls(text, origin)
            if urls:
                raise ValueError(f"External URL in {parsed.path}: {urls[0]}. Map or remove it.")
            text = text.replace(origin, "")
            dest.write_text(text, encoding="utf-8")
            if content_type.startswith("text/html"):
                parser = Links()
                parser.feed(text)
                for item in parser.links:
                    next_url = urljoin(origin + parsed.path, item)
                    if urlparse(next_url).netloc == base.netloc:
                        queue.append(next_url)
        else:
            dest.write_bytes(data)
        count += 1
    inventory.from_frontend(target)
    if queue:
        inventory.warnings.append("Capture stopped at page limit; raise --max-pages for more public assets.")
    return count


def build(args):
    output = Path(args.output).resolve()
    if output.exists() and any(output.iterdir()):
        raise ValueError("Output directory must be empty")
    output.mkdir(parents=True, exist_ok=True)
    site = output / "site"
    site.mkdir()
    inventory = Inventory()
    if args.source_dir:
        assets = safe_copy_frontend(Path(args.source_dir).resolve(), site, args.site_origin, inventory)
    else:
        assets = capture_public_site(args.url, site, inventory, args.max_pages)
    if args.openapi:
        inventory.from_openapi(Path(args.openapi))
    if args.har:
        inventory.from_har(Path(args.har))
    if args.browser_inventory:
        inventory.from_browser_inventory(Path(args.browser_inventory))
    if args.source_code:
        inventory.from_source(Path(args.source_code))
    manifest = inventory.manifest(assets)
    (output / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return manifest


def main():
    parser = argparse.ArgumentParser(description="Build a synthetic, offline website mirror")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--source-dir")
    source.add_argument("--url")
    parser.add_argument("--site-origin", help="Original origin to replace in frontend files")
    parser.add_argument("--openapi")
    parser.add_argument("--har", help="Sanitized HAR; only shapes are stored")
    parser.add_argument("--browser-inventory", help="Sanitized browser observation JSON")
    parser.add_argument("--source-code", help="Read server route declarations; never copy source")
    parser.add_argument("--max-pages", type=int, default=20)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    result = build(args)
    print(json.dumps(result["coverage"], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
