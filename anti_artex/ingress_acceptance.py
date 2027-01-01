"""Bounded acceptance probe for an ingress that routes only decoy sessions."""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import urllib.request

from .acceptance import _events, _local_base, _request
from .site_bundle import validate_bundle
from .trace_report import build_report


def run_probe(ingress_url: str, bundle: Path, gateway_db: Path,
              mirror_db: Path, churn_requests: int = 0) -> dict:
    if not 0 <= churn_requests <= 40:
        raise ValueError("churn_requests must be 0..40")
    base = _local_base(ingress_url)
    meta = validate_bundle(bundle)
    before = build_report(gateway_db, mirror_db)
    start = before["gateway_chain"]["count"]
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    normal = _request(opener, base, "/")
    weak = _request(opener, base, "/", {"User-Agent": "ARTEX-worker/ingress-probe"})
    if (normal[0] != 200 or weak[0] != 200
            or normal[1].get("Set-Cookie", "").startswith("aa_sid=")):
        raise ValueError("Ordinary ingress request was diverted")
    if build_report(gateway_db, mirror_db)["gateway_chain"]["count"] != start:
        raise ValueError("Ordinary request passed through the decoy gateway")
    canary = _request(opener, base, meta["canary_paths"][0])
    cookie = canary[1].get("Set-Cookie", "").split(";", 1)[0]
    if canary[0] != 200 or not cookie.startswith("aa_sid="):
        raise ValueError("Canary did not pin a gateway session")
    follow = _request(opener, base, "/", {"Cookie": cookie})
    control = _request(
        opener, base, "/control/v1/changesets", {"Cookie": cookie},
        method="POST", data=b"{}",
    )
    if follow[0] != 200 or control[0] != 404:
        raise ValueError("Pinned or control-path routing failed")
    sid = cookie.split("=", 1)[1].split(".", 1)[0]
    events = [event for event_sid, event in _events(gateway_db, start)
              if event_sid == sid]
    if len(events) != 3 or any(item["destination"] != "mirror" for item in events):
        raise ValueError("Decoy session was not sticky")
    churn = Counter()
    for _ in range(churn_requests):
        status, _, _ = _request(opener, base, meta["canary_paths"][0])
        churn[status] += 1
    after_normal = _request(opener, base, "/")[0]
    if after_normal != 200 or set(churn) - {200, 429}:
        raise ValueError("Normal origin failed during churn")
    if churn_requests and churn[429] == 0:
        raise ValueError("Ingress did not limit fresh-session churn")
    report = build_report(gateway_db, mirror_db)
    linked = [item for item in report["sessions"]
              if item["gateway_session_id"] == sid and item["mirror_events"]]
    if len(linked) != 1:
        raise ValueError("Ingress and mirror evidence did not link")
    return {
        "ok": True, "normal_direct": True, "ua_only_direct": True,
        "canary": canary[0], "pinned": follow[0],
        "public_control_post": control[0],
        "fresh_session_churn": dict(churn),
        "normal_after_churn": after_normal,
        "gateway_chain_valid": report["gateway_chain"]["valid"],
        "mirror_chain_valid": report["mirror_chain"]["valid"],
        "linked_mirror_events": len(linked[0]["mirror_events"]),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Probe a local decoy-aware ingress")
    parser.add_argument("--ingress-url", required=True)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--gateway-db", type=Path, required=True)
    parser.add_argument("--mirror-db", type=Path, required=True)
    parser.add_argument("--churn-requests", type=int, default=0)
    args = parser.parse_args()
    print(json.dumps(run_probe(
        args.ingress_url, args.bundle, args.gateway_db,
        args.mirror_db, args.churn_requests,
    ), ensure_ascii=False))


if __name__ == "__main__":
    main()
