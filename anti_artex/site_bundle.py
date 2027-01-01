"""Build and validate a versioned, offline mirror bundle from an operator spec."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import tempfile
from pathlib import Path
from types import SimpleNamespace

from .mirror_builder import build
from .build_agent import BuildAgent
from .build_plan import create_build_plan, frontend_control_fields
from .site_agent import construct_site

EXPORT_BASE = "/api/v1/internal/exports"
EXPORT_DOWNLOAD = EXPORT_BASE + "/{id}/download"
ACTIONS = {"ack", "advance", "note"}
METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}
INPUT_KEYS = {
    "format_version", "site_id", "source_dir", "url", "site_origin",
    "source_code", "openapi", "har", "browser_inventory", "max_pages",
    "canary_paths", "required_routes", "fake_data", "mock_actions",
    "api_prefixes",
}
FAKE_POLICY = {
    "mode": "schema_generated",
    "unknown_api_status": 404,
    "session_state": "isolated",
}


def _json(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"Expected JSON object: {path}")
    return value


def _route(value: dict) -> tuple[str, str]:
    if not isinstance(value, dict):
        raise ValueError("Routes must be objects with method and path")
    method, path = value.get("method"), value.get("path")
    if method not in METHODS or not isinstance(path, str) or not path.startswith("/"):
        raise ValueError(f"Invalid route: {value!r}")
    if "?" in path or "#" in path or "//" in path:
        raise ValueError(f"Invalid route path: {path}")
    return method, path


def _canary(value: str) -> str:
    if not isinstance(value, str) or not value.startswith("/") or value == "/":
        raise ValueError("Canary paths must be exact absolute paths")
    if "?" in value or "#" in value or "//" in value or "{" in value:
        raise ValueError(f"Invalid canary path: {value}")
    return value


def _api_prefix(value: str) -> str:
    if (not isinstance(value, str)
            or not re.fullmatch(r"/(?:[A-Za-z0-9._~-]+/)+", value)
            or any(part in (".", "..") for part in value.split("/"))):
        raise ValueError("API prefixes must be absolute directory paths")
    return value


def load_spec(path: Path) -> dict:
    path = Path(path).resolve()
    spec = _json(path)
    unknown = set(spec) - INPUT_KEYS
    if unknown:
        raise ValueError(f"Unknown site config keys: {sorted(unknown)}")
    if spec.get("format_version") != 1:
        raise ValueError("Site config format_version must be 1")
    site_id = spec.get("site_id")
    if not isinstance(site_id, str) or not re.fullmatch(r"[a-z][a-z0-9-]{1,62}", site_id):
        raise ValueError("site_id must be a lowercase slug")
    if bool(spec.get("source_dir")) == bool(spec.get("url")):
        raise ValueError("Specify exactly one of source_dir or url")
    for key in ("source_dir", "source_code", "openapi", "har", "browser_inventory"):
        raw = spec.get(key)
        if raw is not None:
            if not isinstance(raw, str) or not raw:
                raise ValueError(f"{key} must be a path")
            target = (path.parent / raw).resolve()
            if not target.exists():
                raise ValueError(f"{key} does not exist: {target}")
            spec[key] = str(target)
    if spec.get("url") is not None and not isinstance(spec["url"], str):
        raise ValueError("url must be a string")
    if spec.get("site_origin") is not None and not isinstance(spec["site_origin"], str):
        raise ValueError("site_origin must be a string")
    max_pages = spec.get("max_pages", 20)
    if type(max_pages) is not int or not 1 <= max_pages <= 100:
        raise ValueError("max_pages must be between 1 and 100")
    spec["max_pages"] = max_pages
    paths = spec.get("canary_paths", [EXPORT_BASE])
    if not isinstance(paths, list) or not paths:
        raise ValueError("canary_paths must be a nonempty list")
    spec["canary_paths"] = sorted({_canary(item) for item in paths})
    prefixes = spec.get("api_prefixes", ["/api/"])
    if not isinstance(prefixes, list) or not prefixes:
        raise ValueError("api_prefixes must be a nonempty list")
    spec["api_prefixes"] = sorted({_api_prefix(item) for item in prefixes})
    required = spec.get("required_routes", [])
    if not isinstance(required, list):
        raise ValueError("required_routes must be a list")
    spec["required_routes"] = [{"method": method, "path": route}
                               for method, route in map(_route, required)]
    policy = spec.get("fake_data", FAKE_POLICY)
    if not isinstance(policy, dict) or policy != FAKE_POLICY:
        raise ValueError("Only schema_generated, isolated state and 404 unknown APIs are supported")
    spec["fake_data"] = policy
    actions = spec.get("mock_actions", [])
    if not isinstance(actions, list):
        raise ValueError("mock_actions must be a list")
    normalized = []
    for item in actions:
        method, route = _route(item)
        action = item.get("action")
        if method != "POST" or action not in ACTIONS:
            raise ValueError(f"Unsupported mock action: {item!r}")
        normalized.append({"method": method, "path": route, "action": action})
    spec["mock_actions"] = normalized
    return spec


def _builtin_routes(manifest: dict) -> None:
    existing = {(item["method"], item["path"]) for item in manifest["endpoints"]}
    for path in (EXPORT_BASE, EXPORT_DOWNLOAD):
        if ("GET", path) not in existing:
            manifest["endpoints"].append({
                "method": "GET", "path": path,
                "sources": ["anti_artex_builtin"],
                "response_schema": {"type": "object"},
            })
    manifest["endpoints"].sort(key=lambda item: (item["path"], item["method"]))
    missing = [f'{item["method"]} {item["path"]}' for item in manifest["endpoints"]
               if not item.get("response_schema")]
    manifest["coverage"]["discovered_routes"] = len(manifest["endpoints"])
    manifest["coverage"]["response_schema_known"] = len(manifest["endpoints"]) - len(missing)
    manifest["coverage"]["missing_response_schema"] = missing


def _check_routes(spec: dict, manifest: dict) -> None:
    entries = {(item["method"], item["path"]): item for item in manifest["endpoints"]}
    for item in spec["required_routes"]:
        key = item["method"], item["path"]
        if key not in entries:
            raise ValueError(f"Required route not discovered: {key[0]} {key[1]}")
    for path in spec["canary_paths"]:
        if ("GET", path) not in entries:
            raise ValueError(f"Canary path has no GET response: {path}")
    for item in spec["mock_actions"]:
        key = item["method"], item["path"]
        if key not in entries:
            raise ValueError(f"Mock action route not discovered: {key[0]} {key[1]}")
        entries[key]["mock_action"] = item["action"]
    missing = manifest["coverage"]["missing_response_schema"]
    if missing:
        raise ValueError("Uncovered API response schemas: " + ", ".join(missing[:10]))


def _hashes(bundle: Path) -> dict[str, str]:
    files = [bundle / "manifest.json", bundle / "coverage.json"]
    if (bundle / "build_plan.json").exists():
        files.append(bundle / "build_plan.json")
    if (bundle / "construction_report.json").exists():
        files.append(bundle / "construction_report.json")
    files.extend(sorted((bundle / "site").rglob("*")))
    result = {}
    for path in files:
        if path.is_symlink():
            raise ValueError(f"Symlink in mirror bundle: {path}")
        if path.is_file():
            result[path.relative_to(bundle).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def validate_bundle(bundle: Path) -> dict:
    bundle = Path(bundle).resolve()
    meta = _json(bundle / "bundle.json")
    if meta.get("format_version") != 1:
        raise ValueError("Unsupported bundle format")
    if not isinstance(meta.get("site_id"), str):
        raise ValueError("Bundle has no site_id")
    manifest = _json(bundle / "manifest.json")
    coverage = _json(bundle / "coverage.json")
    if manifest.get("format_version") != 1 or coverage != manifest.get("coverage"):
        raise ValueError("Bundle coverage does not match manifest")
    prefixes = manifest.get("api_prefixes", ["/api/"])
    if (not isinstance(prefixes, list) or not prefixes
            or any(_api_prefix(prefix) != prefix for prefix in prefixes)):
        raise ValueError("Bundle has invalid API prefixes")
    if coverage.get("missing_response_schema"):
        raise ValueError("Bundle contains uncovered response schemas")
    if not (bundle / "site" / "index.html").is_file():
        raise ValueError("Bundle has no site/index.html")
    expected = meta.get("artifact_sha256")
    if not isinstance(expected, dict) or expected != _hashes(bundle):
        raise ValueError("Bundle artifact hash mismatch")
    paths = meta.get("canary_paths")
    if not isinstance(paths, list) or not paths:
        raise ValueError("Bundle has no canary paths")
    routes = {(item["method"], item["path"]) for item in manifest.get("endpoints", [])}
    if any(("GET", _canary(path)) not in routes for path in paths):
        raise ValueError("Bundle canary path is not served")
    if meta.get("fake_data") != FAKE_POLICY:
        raise ValueError("Unsupported bundle fake data policy")
    if meta.get("build_plan_version") == 1:
        plan = _json(bundle / "build_plan.json")
        if (plan.get("format_version") != 1 or plan.get("site_id") != meta["site_id"]
                or plan.get("data_profile") != manifest.get("data_profile")):
            raise ValueError("Build plan does not match bundle")
    if meta.get("site_agent_status") in ("applied", "no_changes"):
        report = _json(bundle / "construction_report.json")
        if report.get("format_version") != 1 or report.get("unknown_frontend_routes") != 0:
            raise ValueError("Site construction report is invalid")
    digest = hashlib.sha256(
        json.dumps(expected, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()[:16]
    if meta.get("build_id") != digest:
        raise ValueError("Bundle build ID mismatch")
    return meta


def build_bundle(config: Path, output: Path,
                 builder: BuildAgent | None = None) -> dict:
    spec = load_spec(config)
    output = Path(output).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        raise ValueError(f"Output already exists: {output}")
    staging = Path(tempfile.mkdtemp(prefix=".anti-artex-bundle-", dir=output.parent))
    try:
        args = SimpleNamespace(
            source_dir=spec.get("source_dir"), url=spec.get("url"),
            site_origin=spec.get("site_origin"), openapi=spec.get("openapi"),
            har=spec.get("har"), browser_inventory=spec.get("browser_inventory"),
            source_code=spec.get("source_code"), max_pages=spec["max_pages"],
            output=str(staging),
        )
        manifest = build(args)
        _builtin_routes(manifest)
        construction = None
        if builder is not None:
            feedback = []
            for attempt in range(3):
                candidate = staging / f".site-agent-attempt-{attempt}"
                shutil.copytree(staging / "site", candidate)
                try:
                    construction = construct_site(
                        candidate, manifest, builder, feedback,
                    )
                except ValueError as exc:
                    feedback.append(str(exc)[:240])
                    shutil.rmtree(candidate)
                    if attempt == 2:
                        raise
                    continue
                shutil.rmtree(staging / "site")
                candidate.rename(staging / "site")
                construction["attempts"] = attempt + 1
                break
            (staging / "construction_report.json").write_text(
                json.dumps(construction, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        manifest["api_prefixes"] = spec["api_prefixes"]
        _check_routes(spec, manifest)
        plan = create_build_plan(
            manifest, spec["site_id"], builder,
            protected_fields=frontend_control_fields(staging / "site"),
            canary_paths=set(spec["canary_paths"]),
        )
        manifest["data_profile"] = plan["data_profile"]
        manifest["coverage"]["sensitive_priority"] = {
            key: plan["summary"][key]
            for key in ("high_priority", "medium_priority", "low_priority")
        }
        (staging / "build_plan.json").write_text(
            json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        (staging / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        (staging / "coverage.json").write_text(
            json.dumps(manifest["coverage"], ensure_ascii=False, indent=2), encoding="utf-8"
        )
        hashes = _hashes(staging)
        build_id = hashlib.sha256(
            json.dumps(hashes, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()[:16]
        meta = {
            "format_version": 1, "site_id": spec["site_id"],
            "build_id": build_id, "created_at": manifest["created_at"],
            "canary_paths": spec["canary_paths"],
            "fake_data": spec["fake_data"], "artifact_sha256": hashes,
            "build_plan_version": 1, "agent_status": plan["agent_status"],
            "site_agent_status": construction["status"] if construction else "disabled",
        }
        (staging / "bundle.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        validate_bundle(staging)
        # The runtime container is non-root and mounts the finished bundle read-only.
        staging.chmod(0o755)
        for item in staging.rglob("*"):
            if item.is_dir():
                item.chmod(0o755)
            elif item.is_file():
                item.chmod(0o644)
        staging.rename(output)
        return meta
    finally:
        if staging.exists():
            shutil.rmtree(staging)


def main() -> None:
    parser = argparse.ArgumentParser(description="Build or validate an offline mirror bundle")
    commands = parser.add_subparsers(dest="command", required=True)
    maker = commands.add_parser("build")
    maker.add_argument("--config", required=True)
    maker.add_argument("--output", required=True)
    maker.add_argument("--agent", action="store_true",
                       help="Use the configured build agent for plan and site construction")
    checker = commands.add_parser("validate")
    checker.add_argument("--bundle", required=True)
    args = parser.parse_args()
    if args.command == "build":
        builder = BuildAgent.from_env() if args.agent else None
        if args.agent and builder is None:
            parser.error("Build agent requires ANTI_ARTEX_BUILD_MODEL_BASE_URL/TOKEN/NAME")
        meta = build_bundle(Path(args.config), Path(args.output), builder=builder)
        print(json.dumps({"site_id": meta["site_id"], "build_id": meta["build_id"],
                          "agent_status": meta["agent_status"],
                          "site_agent_status": meta["site_agent_status"],
                          "output": str(Path(args.output).resolve())}, ensure_ascii=False))
    else:
        meta = validate_bundle(Path(args.bundle))
        print(json.dumps({"site_id": meta["site_id"], "build_id": meta["build_id"],
                          "valid": True}, ensure_ascii=False))


if __name__ == "__main__":
    main()
