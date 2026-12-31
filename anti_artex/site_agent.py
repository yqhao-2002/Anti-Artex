"""Constrained coding-agent edits to an isolated static mirror workspace."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path, PurePosixPath
from typing import Protocol

from .mirror_builder import Inventory, external_urls, validate_frontend_text

ASSETS = {".html", ".htm", ".css", ".js"}
MAX_EDIT_FILES = 8
MAX_NEW_FILES = 4
MAX_TOTAL_TEXT = 64 * 1024


class SiteCodingAgent(Protocol):
    def propose_site(self, context: dict) -> dict: ...


def _route_context(manifest: dict) -> list[dict]:
    routes = []
    for item in manifest["endpoints"][:100]:
        request = item.get("request_schema") or {}
        response = item.get("response_schema") or {}
        fields = request.get("properties") or response.get("properties") or {}
        routes.append({
            "method": item["method"], "path": item["path"],
            "fields": list(fields)[:20] if isinstance(fields, dict) else [],
        })
    return routes


def site_context(site: Path, manifest: dict) -> dict:
    previews = []
    files = sorted(
        (path for path in site.rglob("*") if path.is_file() and path.suffix in ASSETS),
        key=lambda path: (path.name != "index.html", path.suffix != ".js", path.as_posix()),
    )
    budget = 30000
    for path in files[:12]:
        if path.stat().st_size > 128 * 1024 or budget <= 0:
            continue
        value = path.read_text(encoding="utf-8", errors="replace")
        preview = value if len(value) <= 5000 else value[:2500] + "\n...[middle omitted]...\n" + value[-2500:]
        preview = preview[:budget]
        budget -= len(preview)
        previews.append({
            "path": path.relative_to(site).as_posix(),
            "size": len(value), "preview": preview,
        })
    return {
        "routes": _route_context(manifest),
        "available_files": [path.relative_to(site).as_posix() for path in files[:200]],
        "files": previews,
        "existing_forms": sum(
            len(re.findall(r"<form\b", item["preview"], re.I))
            for item in previews if item["path"].endswith((".html", ".htm"))
        ),
    }


def _path(site: Path, raw: str) -> Path:
    if not isinstance(raw, str) or not raw or raw.startswith("/"):
        raise ValueError("Site edit path must be relative")
    path = PurePosixPath(raw)
    if any(part in (".", "..", "") or part.startswith(".") for part in path.parts):
        raise ValueError("Unsafe site edit path")
    if path.suffix.lower() not in ASSETS:
        raise ValueError("Site agent may edit only HTML, CSS or JS")
    target = site.joinpath(*path.parts)
    if not target.resolve().is_relative_to(site.resolve()) or target.is_symlink():
        raise ValueError("Site edit escapes staging directory")
    return target


def _validate_text(path: Path, text: str, site: Path) -> None:
    if not isinstance(text, str) or len(text.encode()) > 128 * 1024:
        raise ValueError("Site agent file is too large")
    if re.search(r"<input[^>]+type\s*=\s*['\"]?password", text, re.I):
        raise ValueError("Site agent may not add password inputs")
    validate_frontend_text(text, path.relative_to(site).as_posix(),
                           path.suffix.lower() in (".html", ".htm"))
    urls = external_urls(text, None)
    if urls:
        raise ValueError("Site agent added an external URL")


def construct_site(site: Path, manifest: dict,
                   agent: SiteCodingAgent,
                   feedback: list[str] | None = None) -> dict:
    context = site_context(site, manifest)
    if feedback:
        context["validation_feedback"] = feedback[-2:]
    proposal = None
    inspected = {item["path"] for item in context["files"]}
    for _ in range(3):
        proposal = agent.propose_site(context)
        if not isinstance(proposal, dict):
            raise ValueError("Site agent proposal must be an object")
        requested = proposal.get("inspect_files")
        if requested is None:
            break
        if (not isinstance(requested, list) or not requested
                or len(requested) > 4):
            raise ValueError("Invalid file inspection request")
        added = 0
        for raw in requested:
            target = _path(site, raw)
            name = target.relative_to(site).as_posix()
            if name in inspected or not target.is_file() or target.stat().st_size > 128 * 1024:
                continue
            context["files"].append({
                "path": name, "size": target.stat().st_size,
                "preview": target.read_text(encoding="utf-8", errors="replace")[:5000],
            })
            inspected.add(name)
            added += 1
        if not added:
            raise ValueError("Site agent requested no new authorized files")
    else:
        raise ValueError("Site agent exhausted file inspection rounds")
    edits = proposal.get("edits", [])
    new_files = proposal.get("new_files", [])
    if (not isinstance(edits, list) or not isinstance(new_files, list)
            or len(edits) > MAX_EDIT_FILES or len(new_files) > MAX_NEW_FILES):
        raise ValueError("Site agent exceeded edit limits")
    pending: dict[Path, str] = {}
    total = 0
    for item in edits:
        if not isinstance(item, dict):
            raise ValueError("Invalid site edit")
        target = _path(site, item.get("path"))
        old, new = item.get("old"), item.get("new")
        if not target.is_file() or not isinstance(old, str) or not old or not isinstance(new, str):
            raise ValueError("Invalid replacement edit")
        current = pending.get(target, target.read_text(encoding="utf-8"))
        if current.count(old) != 1:
            raise ValueError(f"Site edit is not an exact unique replacement: {target.name}")
        pending[target] = current.replace(old, new, 1)
        total += len(new.encode())
    for item in new_files:
        if not isinstance(item, dict):
            raise ValueError("Invalid new site file")
        target = _path(site, item.get("path"))
        content = item.get("content")
        if target.exists() or target in pending or not isinstance(content, str):
            raise ValueError("New site file already exists or has invalid content")
        pending[target] = content
        total += len(content.encode())
    if total > MAX_TOTAL_TEXT:
        raise ValueError("Site agent exceeded total text limit")
    for target, content in pending.items():
        _validate_text(target, content, site)
    for target, content in pending.items():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    inventory = Inventory()
    inventory.from_frontend(site)
    known = {(item["method"], item["path"]): item for item in manifest["endpoints"]}
    unknown = sorted(key for key in inventory.endpoints if key not in known)
    if unknown:
        raise ValueError("Site agent introduced unknown API calls: " + str(unknown[:5]))
    return {
        "format_version": 1, "agent_model": getattr(agent, "model", None),
        "status": "applied" if pending else "no_changes",
        "summary": str(proposal.get("summary", ""))[:300],
        "changed_files": [
            {"path": path.relative_to(site).as_posix(),
             "sha256": hashlib.sha256(content.encode()).hexdigest()}
            for path, content in sorted(pending.items())
        ],
        "known_frontend_routes": len(inventory.endpoints),
        "unknown_frontend_routes": 0,
    }
