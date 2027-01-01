"""Loopback preview bridge to a mirror on an isolated Docker network."""
from __future__ import annotations

import argparse
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UPSTREAM_HOST = "mirror"
UPSTREAM_PORT = 8080
MAX_REQUEST = 1024 * 1024
MAX_RESPONSE = 8 * 1024 * 1024
HOP_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "transfer-encoding", "upgrade",
}


class PreviewHandler(BaseHTTPRequestHandler):
    def log_message(self, _format, *_args):
        pass

    def _forward(self):
        if not self.path.startswith("/") or self.path.startswith("//"):
            self.send_error(400)
            return
        if self.headers.get("Transfer-Encoding"):
            self.send_error(411)
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.send_error(400)
            return
        if size < 0 or size > MAX_REQUEST:
            self.send_error(413)
            return
        body = self.rfile.read(size) if size else None
        connection_tokens = {
            item.strip().lower()
            for item in self.headers.get("Connection", "").split(",")
        }
        excluded = HOP_HEADERS | connection_tokens | {"host"}
        headers = {
            key: value for key, value in self.headers.items()
            if key.lower() not in excluded
        }
        host = getattr(self.server, "upstream_host", UPSTREAM_HOST)
        port = getattr(self.server, "upstream_port", UPSTREAM_PORT)
        headers["Host"] = f"{host}:{port}"
        upstream = HTTPConnection(host, port, timeout=10)
        try:
            upstream.request(self.command, self.path, body=body, headers=headers)
            response = upstream.getresponse()
            payload = response.read(MAX_RESPONSE + 1)
            if len(payload) > MAX_RESPONSE:
                self.send_error(502)
                return
            self.send_response(response.status)
            for key, value in response.getheaders():
                if key.lower() not in HOP_HEADERS | {"content-length", "server", "date"}:
                    self.send_header(key, value)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(payload)
        except (OSError, HTTPException):
            self.send_error(502)
        finally:
            upstream.close()

    do_GET = _forward
    do_POST = _forward
    do_PUT = _forward
    do_PATCH = _forward
    do_DELETE = _forward
    do_HEAD = _forward


def main() -> None:
    parser = argparse.ArgumentParser(description="Local preview bridge")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--upstream-host", default=UPSTREAM_HOST)
    parser.add_argument("--upstream-port", type=int, default=UPSTREAM_PORT)
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), PreviewHandler)
    server.upstream_host = args.upstream_host
    server.upstream_port = args.upstream_port
    print(f"Preview listening on {args.host}:{args.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
