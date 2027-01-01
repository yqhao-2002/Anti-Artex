"""Bounded loopback-only concurrency probe for a deployed decoy gateway."""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
from pathlib import Path
import statistics
import time
import urllib.error
import urllib.request

from .acceptance import _local_base
from .site_bundle import validate_bundle
from .trace_report import build_report


def _get(base: str, path: str, cookie: str = "") -> tuple[int, object, float]:
    headers = {"Cookie": cookie} if cookie else {}
    request = urllib.request.Request(base + path, headers=headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    start = time.monotonic()
    try:
        response = opener.open(request, timeout=8)
    except urllib.error.HTTPError as error:
        response = error
    with response:
        response.read(4096)
        return response.status, response.headers, time.monotonic() - start


def run_probe(gateway_url: str, bundle: Path, gateway_db: Path, mirror_db: Path,
              sessions: int = 4, requests_per_session: int = 20,
              workers: int = 8, expected_limit: int | None = None) -> dict:
    if (not 1 <= sessions <= 8 or not 1 <= requests_per_session <= 40
            or not 1 <= workers <= 16):
        raise ValueError("Probe limits: sessions 1..8, requests 1..40, workers 1..16")
    if expected_limit is not None and not 1 <= expected_limit <= 10000:
        raise ValueError("expected_limit must be 1..10000")
    base = _local_base(gateway_url)
    meta = validate_bundle(bundle)
    manifest = json.loads((Path(bundle) / "manifest.json").read_text())
    routes = [item["path"] for item in manifest["endpoints"]
              if item["method"] == "GET" and "{" not in item["path"]
              and item["path"] not in meta["canary_paths"]
              and not item["path"].startswith("/api/v1/internal/exports")]
    follow_path = routes[0] if routes else "/"
    before = build_report(gateway_db, mirror_db)
    cookies = []
    for _ in range(sessions):
        status, headers, _ = _get(base, meta["canary_paths"][0])
        cookie = headers.get("Set-Cookie", "").split(";", 1)[0]
        if status != 200 or not cookie.startswith("aa_sid="):
            raise ValueError("Canary session did not enter the mirror")
        cookies.append(cookie)
    samples = {index: [] for index in range(sessions)}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        jobs = {
            pool.submit(_get, base, follow_path, cookie): index
            for index, cookie in enumerate(cookies)
            for _ in range(requests_per_session)
        }
        for future in as_completed(jobs):
            index = jobs[future]
            status, _, elapsed = future.result()
            samples[index].append((status, elapsed))
    normal_status, _, _ = _get(base, "/")
    after = build_report(gateway_db, mirror_db)
    per_session = {}
    all_times = []
    for index, rows in samples.items():
        statuses = Counter(status for status, _ in rows)
        all_times.extend(elapsed for _, elapsed in rows)
        if set(statuses) - {200, 429}:
            raise ValueError("Unexpected mirror response during bounded probe")
        if expected_limit is not None:
            allowed = min(requests_per_session, max(0, expected_limit - 1))
            if statuses[200] != allowed or statuses[429] != requests_per_session - allowed:
                raise ValueError("Mirror rate limit did not match configured limit")
        per_session[str(index + 1)] = {
            "ok": statuses[200], "rate_limited": statuses[429],
        }
    if normal_status != 200 or not all_times:
        raise ValueError("Normal origin became unavailable")
    return {
        "ok": True, "bundle_id": meta["build_id"],
        "sessions": sessions, "requests_per_session": requests_per_session,
        "workers": workers, "follow_path": follow_path,
        "per_session": per_session,
        "normal_after_burst": normal_status,
        "median_ms": round(statistics.median(all_times) * 1000, 1),
        "p95_ms": round(sorted(all_times)[int(0.95 * (len(all_times) - 1))] * 1000, 1),
        "gateway_chain_valid": after["gateway_chain"]["valid"],
        "mirror_chain_valid": after["mirror_chain"]["valid"],
        "gateway_events_added": after["gateway_chain"]["count"] - before["gateway_chain"]["count"],
        "mirror_events_added": after["mirror_chain"]["count"] - before["mirror_chain"]["count"],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Bounded local decoy concurrency probe")
    parser.add_argument("--gateway-url", required=True)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--gateway-db", type=Path, required=True)
    parser.add_argument("--mirror-db", type=Path, required=True)
    parser.add_argument("--sessions", type=int, default=4)
    parser.add_argument("--requests-per-session", type=int, default=20)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--expected-limit", type=int)
    args = parser.parse_args()
    print(json.dumps(run_probe(
        args.gateway_url, args.bundle, args.gateway_db, args.mirror_db,
        args.sessions, args.requests_per_session, args.workers,
        args.expected_limit,
    ), ensure_ascii=False))


if __name__ == "__main__":
    main()
