"""Generate a bounded Nginx ingress template from a validated decoy bundle."""
from __future__ import annotations

import argparse
import ipaddress
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

from .site_bundle import validate_bundle

CANARY = re.compile(r"/[A-Za-z0-9._~/-]+\Z")
HOSTNAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")


def _upstream(raw: str, *, allow_https: bool) -> tuple[str, str, str]:
    parsed = urlsplit(raw)
    schemes = ("http", "https") if allow_https else ("http",)
    if (parsed.scheme not in schemes or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise ValueError("Upstream must be an HTTP(S) origin without credentials or path")
    host = parsed.hostname
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if not HOSTNAME.fullmatch(host):
            raise ValueError("Invalid upstream hostname")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if not 1 <= port <= 65535:
        raise ValueError("Invalid upstream port")
    server = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    return parsed.scheme, server, host


def render(bundle: Path, origin: str, gateway: str, listen_host: str = "127.0.0.1",
           listen_port: int = 18772, decoy_rate: int = 10,
           decoy_burst: int = 20) -> str:
    meta = validate_bundle(bundle)
    try:
        address = ipaddress.ip_address(listen_host)
    except ValueError as exc:
        raise ValueError("Listen host must be an IP literal") from exc
    if (not 1 <= listen_port <= 65535 or not 1 <= decoy_rate <= 1000
            or not 0 <= decoy_burst <= 1000):
        raise ValueError("Invalid listen port or decoy rate limit")
    origin_scheme, origin_server, origin_host = _upstream(origin, allow_https=True)
    gateway_scheme, gateway_server, _ = _upstream(gateway, allow_https=False)
    if origin_server == gateway_server and origin_scheme == gateway_scheme:
        raise ValueError("Origin and gateway must be different")
    canaries = meta["canary_paths"]
    if any(not CANARY.fullmatch(path)
           or any(part in (".", "..") for part in path.split("/"))
           for path in canaries):
        raise ValueError("Canary path cannot be represented safely in Nginx")
    entries = "\n".join(f"        {path} 1;" for path in canaries)
    listen = f"[{address}]:{listen_port}" if address.version == 6 else f"{address}:{listen_port}"
    burst = f" burst={decoy_burst} nodelay" if decoy_burst else ""
    return f"""worker_processes 1;
error_log /dev/stderr crit;
pid /tmp/anti-artex-nginx.pid;
events {{ worker_connections 1024; }}
http {{
    access_log off;
    client_body_temp_path /tmp/anti-artex-client;
    proxy_temp_path /tmp/anti-artex-proxy;
    limit_req_zone $aa_limit_key zone=aa_decoy:10m rate={decoy_rate}r/s;
    upstream aa_origin {{ server {origin_server}; }}
    upstream aa_gateway {{ server {gateway_server}; }}
    map $uri $aa_canary {{
        default 0;
{entries}
    }}
    map $cookie_aa_sid $aa_has_sid {{
        default 1;
        "" 0;
    }}
    map "$aa_canary:$aa_has_sid" $aa_route_decoy {{
        default 0;
        ~^1: 1;
        0:1 1;
    }}
    map $aa_route_decoy $aa_backend {{
        0 {origin_scheme}://aa_origin;
        1 {gateway_scheme}://aa_gateway;
    }}
    map $aa_route_decoy $aa_limit_key {{
        0 "";
        1 $binary_remote_addr;
    }}
    server {{
        listen {listen};
        server_name _;
        client_max_body_size 1m;
        limit_req zone=aa_decoy{burst};
        limit_req_status 429;
        limit_req_log_level info;
        location / {{
            proxy_http_version 1.1;
            proxy_set_header Host $host;
            proxy_set_header X-Forwarded-For $remote_addr;
            proxy_set_header Connection "";
            proxy_connect_timeout 2s;
            proxy_read_timeout 8s;
            proxy_next_upstream off;
            proxy_ssl_server_name on;
            proxy_ssl_name {origin_host};
            proxy_pass $aa_backend;
        }}
    }}
}}
"""


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate a decoy-aware Nginx config")
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--origin", required=True)
    parser.add_argument("--gateway", required=True)
    parser.add_argument("--listen-host", default="127.0.0.1")
    parser.add_argument("--listen-port", type=int, default=18772)
    parser.add_argument("--decoy-rate", type=int, default=10)
    parser.add_argument("--decoy-burst", type=int, default=20)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    output = render(
        args.bundle, args.origin, args.gateway,
        args.listen_host, args.listen_port, args.decoy_rate, args.decoy_burst,
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(output)
    print(f"Generated {args.output}")


if __name__ == "__main__":
    main()
