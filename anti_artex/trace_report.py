"""Export a bounded, verifiable gateway-to-mirror session timeline."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import sqlite3

from .gateway import verify_evidence as verify_gateway
from .scenario import verify_evidence as verify_mirror

GENESIS = "0" * 64


def _read_only(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    db.execute("PRAGMA query_only=ON")
    return db


def _tail(db: sqlite3.Connection, table: str, columns: str, limit: int) -> list[tuple]:
    rows = db.execute(
        f"SELECT {columns} FROM {table} ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    return list(reversed(rows))


def build_report(gateway_db: Path, mirror_db: Path, limit: int = 1000) -> dict:
    gateway_db, mirror_db = Path(gateway_db), Path(mirror_db)
    if not gateway_db.is_file() or not mirror_db.is_file():
        raise ValueError("Both evidence databases must exist")
    if not 1 <= limit <= 10000:
        raise ValueError("Event limit must be 1..10000")
    gateway_valid, gateway_count = verify_gateway(gateway_db)
    mirror_valid, mirror_count = verify_mirror(mirror_db)
    if not gateway_valid or not mirror_valid:
        raise ValueError("Evidence chain verification failed")

    gateway = _read_only(gateway_db)
    mirror = _read_only(mirror_db)
    try:
        gateway_head = gateway.execute(
            "SELECT event_hash FROM evidence ORDER BY id DESC LIMIT 1"
        ).fetchone()
        mirror_head = mirror.execute(
            "SELECT event_hash FROM events ORDER BY id DESC LIMIT 1"
        ).fetchone()
        gateway_rows = _tail(
            gateway, "evidence", "id,at,sid,event_json,event_hash", limit,
        )
        mirror_rows = _tail(
            mirror, "events", "id,at,sid,kind,detail_json,event_hash", limit,
        )
    finally:
        gateway.close()
        mirror.close()

    sessions: dict[str, dict] = {}
    mirror_to_gateway: dict[str, str] = {}
    for event_id, at, sid, raw, event_hash in gateway_rows:
        event = json.loads(raw)
        entry = sessions.setdefault(sid, {
            "gateway_session_id": sid,
            "mirror_session_sha256": None,
            "source_ips_observed": [],
            "gateway_events": [], "mirror_events": [],
        })
        source = event.get("client_ip")
        if isinstance(source, str) and source not in entry["source_ips_observed"]:
            entry["source_ips_observed"].append(source)
        linked = event.get("mirror_sid_sha256")
        if isinstance(linked, str) and len(linked) == 64:
            owner = mirror_to_gateway.get(linked)
            if owner is not None and owner != sid:
                raise ValueError("Mirror session maps to multiple gateway sessions")
            mirror_to_gateway[linked] = sid
            entry["mirror_session_sha256"] = linked
        entry["gateway_events"].append({
            "id": event_id, "at": at, "method": event.get("method"),
            "path": event.get("path"), "status": event.get("status"),
            "destination": event.get("destination"),
            "route_reason": event.get("route_reason"),
            "risk_score": event.get("risk_score"),
            "signals": event.get("signals", []),
            "framework_candidates": event.get("framework_candidates", []),
            "request_sha256": event.get("request_sha256"),
            "response_sha256": event.get("response_sha256"),
            "event_hash": event_hash,
        })

    unmatched = 0
    for event_id, at, sid, kind, raw, event_hash in mirror_rows:
        owner = mirror_to_gateway.get(hashlib.sha256(sid.encode()).hexdigest())
        if owner is None:
            unmatched += 1
            continue
        detail = json.loads(raw).get("detail", {})
        sessions[owner]["mirror_events"].append({
            "id": event_id, "at": at, "kind": kind,
            "method": detail.get("method"), "path": detail.get("path"),
            "status": detail.get("status"), "signal": detail.get("signal"),
            "control_revision": detail.get("control_revision"),
            "request_sha256": detail.get("request_sha256"),
            "response_sha256": detail.get("response_sha256"),
            "event_hash": event_hash,
        })
    report = {
        "format_version": 1,
        "gateway_chain": {"valid": True, "count": gateway_count,
                          "head_hash": gateway_head[0] if gateway_head else GENESIS},
        "mirror_chain": {"valid": True, "count": mirror_count,
                         "head_hash": mirror_head[0] if mirror_head else GENESIS},
        "export_limit_per_chain": limit,
        "unmatched_mirror_events_in_export": unmatched,
        "sessions": sorted(sessions.values(), key=lambda item: item["gateway_session_id"]),
    }
    canonical = json.dumps(
        report, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode()
    report["sha256"] = hashlib.sha256(canonical).hexdigest()
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Export joined defensive evidence")
    parser.add_argument("--gateway-db", type=Path, required=True)
    parser.add_argument("--mirror-db", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--limit", type=int, default=1000)
    args = parser.parse_args()
    report = build_report(args.gateway_db, args.mirror_db, args.limit)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    print(json.dumps({
        "output": str(args.output), "sha256": report["sha256"],
        "sessions": len(report["sessions"]),
        "gateway_events": report["gateway_chain"]["count"],
        "mirror_events": report["mirror_chain"]["count"],
    }))


if __name__ == "__main__":
    main()
