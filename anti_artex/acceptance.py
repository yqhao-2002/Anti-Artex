"""Bounded, local-only deployment acceptance probe for a declared decoy bundle."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sqlite3
import urllib.error
import urllib.request
from urllib.parse import urlsplit
import uuid

from .site_bundle import validate_bundle
from .trace_report import build_report

LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _local_base(raw: str) -> str:
    parsed = urlsplit(raw)
    if (parsed.scheme != "http" or parsed.hostname not in LOCAL_HOSTS
            or parsed.username or parsed.password or parsed.path not in ("", "/")
            or parsed.query or parsed.fragment):
        raise ValueError("Probe target must be a local HTTP origin URL")
    return raw.rstrip("/")


def _request(opener, base: str, path: str, headers: dict | None = None,
             method: str = "GET", data: bytes | None = None) -> tuple[int, object, bytes]:
    request = urllib.request.Request(
        base + path, headers=headers or {}, method=method, data=data,
    )
    try:
        response = opener.open(request, timeout=8)
    except urllib.error.HTTPError as error:
        response = error
    with response:
        return response.status, response.headers, response.read(1024 * 1024 + 1)


def _events(path: Path, after: int) -> list[tuple[str, dict]]:
    with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as db:
        return [(sid, json.loads(raw)) for sid, raw in db.execute(
            "SELECT sid,event_json FROM evidence WHERE id>? ORDER BY id", (after,),
        )]


def run_probe(gateway_url: str, bundle: Path, gateway_db: Path,
              mirror_db: Path) -> dict:
    base = _local_base(gateway_url)
    meta = validate_bundle(Path(bundle))
    canaries = meta["canary_paths"]
    if not canaries:
        raise ValueError("Bundle has no declared canary")
    canary = canaries[0]
    if not Path(gateway_db).is_file() or not Path(mirror_db).is_file():
        raise ValueError("Both evidence databases must exist")
    before = build_report(gateway_db, mirror_db)
    previous = before["gateway_chain"]["count"]
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    marker = "probe-" + uuid.uuid4().hex
    normal = _request(opener, base, "/")
    cookie = normal[1].get("Set-Cookie", "").split(";", 1)[0]
    if normal[0] != 200 or not cookie.startswith("aa_sid="):
        raise ValueError("Origin or signed gateway session is unavailable")
    canary_result = _request(
        opener, base, canary + "?probe=" + marker,
        {"Cookie": cookie + "; origin_auth=" + marker,
         "Authorization": "Bearer " + marker},
    )
    if canary_result[0] != 200 or marker.encode() in canary_result[2]:
        raise ValueError("Canary did not return an isolated decoy response")
    follow = _request(opener, base, "/", {"Cookie": cookie})
    unknown = _request(opener, base, "/api/__anti_artex_probe__",
                       {"Cookie": cookie})
    control = _request(opener, base, "/control/v1/changesets",
                       {"Cookie": cookie})
    control_post = _request(
        opener, base, "/control/v1/changesets",
        {"Cookie": cookie, "Content-Type": "application/json"},
        method="POST", data=json.dumps({"token": marker}).encode(),
    )
    ambiguous = _request(opener, base, "/%2e%2e/control/v1/changesets")
    weak_marker = _request(
        opener, base, "/", {"User-Agent": "ARTEX-worker/controlled-probe"},
    )
    second = _request(opener, base, canary)
    if ([follow[0], unknown[0], control[0], control_post[0],
         ambiguous[0], weak_marker[0], second[0]]
            != [200, 404, 404, 404, 400, 200, 200]):
        raise ValueError("Gateway or mirror HTTP acceptance failed")
    events = _events(Path(gateway_db), previous)
    destinations = [event.get("destination") for _, event in events]
    if destinations != ["origin", "mirror", "mirror", "mirror",
                        "mirror", "mirror", "origin", "mirror"]:
        raise ValueError("Gateway routing acceptance failed")
    if marker in json.dumps(events, ensure_ascii=False):
        raise ValueError("Raw probe token entered gateway evidence")
    first_sid = cookie.split("=", 1)[1].split(".", 1)[0]
    first_mirror = next((
        event["mirror_sid_sha256"] for sid, event in events
        if sid == first_sid and event.get("mirror_sid_sha256")
    ), None)
    second_mirror = events[-1][1].get("mirror_sid_sha256")
    if not first_mirror or not second_mirror or first_mirror == second_mirror:
        raise ValueError("Mirror sessions are not isolated")
    report = build_report(gateway_db, mirror_db)
    linked = [
        item for item in report["sessions"]
        if item["gateway_session_id"] == first_sid and item["mirror_events"]
    ]
    if len(linked) != 1:
        raise ValueError("Gateway and mirror evidence did not link")
    return {
        "ok": True, "bundle_id": meta["build_id"],
        "http_status": {
            "normal": normal[0], "canary": canary_result[0],
            "pinned": follow[0], "unknown_api": unknown[0],
            "public_control": control[0],
            "public_control_post": control_post[0],
            "ambiguous_path": ambiguous[0],
            "ua_only": weak_marker[0],
        },
        "gateway_destinations": destinations,
        "distinct_mirror_sessions": True,
        "gateway_chain_valid": report["gateway_chain"]["valid"],
        "mirror_chain_valid": report["mirror_chain"]["valid"],
        "linked_mirror_events": len(linked[0]["mirror_events"]),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Probe a local trial ingress")
    parser.add_argument("--gateway-url", required=True)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--gateway-db", type=Path, required=True)
    parser.add_argument("--mirror-db", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(run_probe(
        args.gateway_url, args.bundle, args.gateway_db, args.mirror_db,
    ), ensure_ascii=False))


if __name__ == "__main__":
    main()
