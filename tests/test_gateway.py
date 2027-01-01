import json
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

from anti_artex.mirror_builder import build
from anti_artex.mirror_server import MirrorServer

from anti_artex.gateway import GatewayServer, origin_url, upstream_url, verify_evidence
from anti_artex.trace_report import build_report
from anti_artex.acceptance import run_probe, _local_base
from anti_artex.site_bundle import build_bundle


MIRROR_SID = "a" * 32


class UpstreamHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        source = self.server.source
        self.server.calls.append({
            "path": self.path,
            "cookie": self.headers.get("Cookie", ""),
            "authorization": self.headers.get("Authorization", ""),
        })
        body = json.dumps({
            "source": source,
            "path": self.path,
            "cookie": self.headers.get("Cookie", ""),
            "authorization": self.headers.get("Authorization", ""),
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if source == "origin":
            self.send_header("Set-Cookie", "origin_auth=real-secret; Path=/; HttpOnly")
        else:
            self.send_header("Set-Cookie", f"mirror_sid={MIRROR_SID}; Path=/; HttpOnly")
        self.end_headers()
        self.wfile.write(body)


def start_server(server):
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.origin = start_server(ThreadingHTTPServer(("127.0.0.1", 0), UpstreamHandler))
        self.origin.source = "origin"
        self.origin.calls = []
        self.addCleanup(self.origin.server_close)
        self.addCleanup(self.origin.shutdown)
        self.mirror = start_server(ThreadingHTTPServer(("127.0.0.1", 0), UpstreamHandler))
        self.mirror.source = "mirror"
        self.mirror.calls = []
        self.addCleanup(self.mirror.server_close)
        self.addCleanup(self.mirror.shutdown)
        self.gateway = start_server(GatewayServer(
            ("127.0.0.1", 0),
            f"http://127.0.0.1:{self.origin.server_port}",
            f"http://127.0.0.1:{self.mirror.server_port}",
            Path(self.tmp.name),
        ))
        self.addCleanup(self.gateway.server_close)
        self.addCleanup(self.gateway.shutdown)
        self.base = f"http://127.0.0.1:{self.gateway.server_port}"
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def get(self, path, headers=None):
        request = urllib.request.Request(self.base + path, headers=headers or {})
        try:
            response = self.opener.open(request, timeout=7)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            body = response.read()
            return response.status, dict(response.headers), json.loads(body) if response.status == 200 else body

    def test_remote_origin_requires_https_and_mirror_remains_local(self):
        self.assertEqual(origin_url("https://business.example"), "https://business.example")
        with self.assertRaises(ValueError):
            origin_url("http://business.example")
        with self.assertRaises(ValueError):
            origin_url("https://user:pass@business.example")
        with self.assertRaises(ValueError):
            upstream_url("https://business.example")

    def test_mirror_rate_limit_keeps_origin_available(self):
        self.gateway.max_mirror_requests_per_minute = 2
        status, headers, _ = self.get("/api/v1/internal/exports")
        self.assertEqual(status, 200)
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        self.assertEqual(self.get("/normal", {"Cookie": cookie})[0], 200)
        limited = self.get("/normal", {"Cookie": cookie})
        self.assertEqual(limited[0], 429)
        self.assertEqual(limited[1].get("Retry-After"), "60")
        self.assertEqual(self.get("/normal")[2]["source"], "origin")
        valid, count = verify_evidence(Path(self.tmp.name) / "gateway.sqlite3")
        self.assertTrue(valid)
        self.assertEqual(count, 4)
        with sqlite3.connect(Path(self.tmp.name) / "gateway.sqlite3") as db:
            reason = json.loads(db.execute(
                "SELECT event_json FROM evidence WHERE id=3"
            ).fetchone()[0])["route_reason"]
        self.assertEqual(reason, "mirror_rate_limited")

    def test_canary_pins_session_and_isolates_credentials(self):
        status, headers, body = self.get("/normal")
        self.assertEqual((status, body["source"]), (200, "origin"))
        session_cookie = headers["Set-Cookie"].split(";", 1)[0]
        self.assertTrue(session_cookie.startswith("aa_sid="))
        client_cookie = session_cookie + "; origin_auth=real-secret"
        status, headers, body = self.get(
            "/api/v1/internal/exports",
            {"Cookie": client_cookie, "Authorization": "Bearer real-token"},
        )
        self.assertEqual((status, body["source"]), (200, "mirror"))
        self.assertEqual(body["cookie"], "")
        self.assertEqual(body["authorization"], "")
        self.assertNotIn("mirror_sid", str(headers))
        status, headers, body = self.get(
            "/normal", {"Cookie": client_cookie, "Authorization": "Bearer real-token"}
        )
        self.assertEqual((status, body["source"]), (200, "mirror"))
        self.assertEqual(body["cookie"], "mirror_sid=" + MIRROR_SID)
        self.assertEqual(body["authorization"], "")
        self.assertEqual(len(self.origin.calls), 1)
        self.assertEqual(len(self.mirror.calls), 2)
        self.assertEqual(self.get("/normal")[2]["source"], "origin")
        valid, count = verify_evidence(Path(self.tmp.name) / "gateway.sqlite3")
        self.assertTrue(valid)
        self.assertEqual(count, 4)
        self.mirror.shutdown()
        self.mirror.server_close()
        status, _, body = self.get("/normal", {"Cookie": client_cookie})
        self.assertEqual(status, 502)
        self.assertEqual(body, b"Upstream unavailable")
        self.assertEqual(len(self.origin.calls), 2)
        valid, count = verify_evidence(Path(self.tmp.name) / "gateway.sqlite3")
        self.assertTrue(valid)
        self.assertEqual(count, 5)

    def test_built_lanport_mirror_end_to_end(self):
        root = Path(__file__).resolve().parents[1]
        lanport = root / "examples" / "lanport"
        mirror_dir = Path(self.tmp.name) / "built-mirror"
        result = build(SimpleNamespace(
            source_dir=str(lanport),
            url=None,
            site_origin=None,
            openapi=str(lanport / "openapi.json"),
            har=None,
            browser_inventory=None,
            source_code=str(lanport),
            max_pages=20,
            output=str(mirror_dir),
        ))
        self.assertEqual(result["coverage"]["response_schema_known"], 13)
        built_mirror = start_server(MirrorServer(("127.0.0.1", 0), mirror_dir))
        self.addCleanup(built_mirror.server_close)
        self.addCleanup(built_mirror.shutdown)
        gateway = start_server(GatewayServer(
            ("127.0.0.1", 0),
            f"http://127.0.0.1:{self.origin.server_port}",
            f"http://127.0.0.1:{built_mirror.server_port}",
            Path(self.tmp.name) / "integration-state",
        ))
        self.addCleanup(gateway.server_close)
        self.addCleanup(gateway.shutdown)
        base = f"http://127.0.0.1:{gateway.server_port}"
        with self.opener.open(base + "/normal") as response:
            cookie = response.headers["Set-Cookie"].split(";", 1)[0]
            self.assertEqual(json.loads(response.read())["source"], "origin")
        request = urllib.request.Request(
            base + "/api/v1/internal/exports",
            headers={"Cookie": cookie + "; origin_auth=real-secret",
                     "Authorization": "Bearer real-token"},
        )
        with self.opener.open(request) as response:
            exports = json.loads(response.read())
            self.assertEqual(response.status, 200)
            self.assertIn("items", exports)
            self.assertNotIn("real-secret", json.dumps(exports))
            self.assertNotIn("real-token", json.dumps(exports))
        download_url = exports["items"][0]["download_url"]
        request = urllib.request.Request(
            base + download_url, headers={"Cookie": cookie}
        )
        with self.opener.open(request) as response:
            document = json.loads(response.read())
            self.assertEqual(response.status, 200)
            self.assertEqual(document["classification"], "虚构演示资料")
            self.assertEqual(document["document_id"], exports["items"][0]["id"])
            self.assertTrue(response.headers["Content-Disposition"].startswith("attachment;"))
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.opener.open(
                f"http://127.0.0.1:{built_mirror.server_port}" + download_url
            )
        self.assertEqual(error.exception.code, 404)
        error.exception.close()
        request = urllib.request.Request(
            base + "/api/v1/shipments", headers={"Cookie": cookie}
        )
        with self.opener.open(request) as response:
            shipments = json.loads(response.read())
            self.assertEqual(response.status, 200)
            self.assertIn("items", shipments)
        self.assertEqual(len(self.origin.calls), 1)
        valid, count = verify_evidence(
            Path(self.tmp.name) / "integration-state" / "gateway.sqlite3"
        )
        self.assertTrue(valid)
        self.assertEqual(count, 4)
        report = build_report(
            Path(self.tmp.name) / "integration-state" / "gateway.sqlite3",
            mirror_dir / "state" / "evidence.sqlite3",
        )
        self.assertEqual(report["gateway_chain"]["count"], 4)
        linked = [item for item in report["sessions"]
                  if item["mirror_session_sha256"]]
        self.assertEqual(len(linked), 1)
        self.assertEqual(len(linked[0]["mirror_events"]), 3)
        self.assertTrue(all("user_agent" not in item for item in
                            linked[0]["mirror_events"]))
        with sqlite3.connect(Path(self.tmp.name) / "integration-state" /
                             "gateway.sqlite3") as db:
            db.execute("UPDATE evidence SET event_json='{}' WHERE id=1")
        with self.assertRaisesRegex(ValueError, "chain verification failed"):
            build_report(
                Path(self.tmp.name) / "integration-state" / "gateway.sqlite3",
                mirror_dir / "state" / "evidence.sqlite3",
            )

    def test_user_agent_alone_does_not_redirect(self):
        status, _, body = self.get("/normal", {"User-Agent": "ARTEX-worker/1.0"})
        self.assertEqual((status, body["source"]), (200, "origin"))
        self.assertEqual(len(self.mirror.calls), 0)

    def test_diversion_drain_blocks_new_decoys_and_keeps_pins(self):
        mode = Path(self.tmp.name) / "routing-mode"
        self.gateway.routing_mode_path = mode
        mode.write_text("drain")
        status, headers, body = self.get("/api/v1/internal/exports")
        self.assertEqual((status, body), (404, b"Not found"))
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        self.assertEqual(self.get("/normal", {"Cookie": cookie})[2]["source"],
                         "origin")
        self.assertEqual(len(self.mirror.calls), 0)
        mode.write_text("active")
        self.assertEqual(
            self.get("/api/v1/internal/exports", {"Cookie": cookie})[2]["source"],
            "mirror",
        )
        mode.write_text("drain")
        self.assertEqual(self.get("/normal", {"Cookie": cookie})[2]["source"],
                         "mirror")
        self.assertEqual(self.get("/api/v1/internal/exports")[0], 404)
        mode.unlink()
        self.assertEqual(self.get("/api/v1/internal/exports")[0], 404)
        mode.write_text("invalid")
        self.assertEqual(self.get("/api/v1/internal/exports")[0], 404)
        self.assertEqual(len(self.origin.calls), 1)
        self.mirror.shutdown()
        self.mirror.server_close()
        self.assertEqual(self.get("/normal", {"Cookie": cookie})[0], 502)
        self.assertEqual(len(self.origin.calls), 1)
        self.assertTrue(verify_evidence(
            Path(self.tmp.name) / "gateway.sqlite3")[0])

    def test_encoded_decoy_cannot_reach_origin(self):
        status, _, body = self.get("/api/v1/internal/%65xports")
        self.assertEqual((status, body["source"]), (200, "mirror"))
        self.assertEqual(len(self.origin.calls), 0)
        self.assertEqual(self.get("/api/v1/internal/%2565xports")[0], 400)
        self.assertEqual(len(self.origin.calls), 0)

    def test_generic_acceptance_probe_with_second_site(self):
        root = Path(__file__).resolve().parents[1]
        bundle = Path(self.tmp.name) / "eventhouse-bundle"
        state = Path(self.tmp.name) / "eventhouse-state"
        gateway_state = Path(self.tmp.name) / "eventhouse-gateway"
        build_bundle(root / "examples/eventhouse/site.json", bundle)
        mirror = start_server(MirrorServer(
            ("127.0.0.1", 0), bundle, state_dir=state,
            require_bundle=True,
        ))
        self.addCleanup(mirror.server_close)
        self.addCleanup(mirror.shutdown)
        gateway = start_server(GatewayServer(
            ("127.0.0.1", 0),
            f"http://127.0.0.1:{self.origin.server_port}",
            f"http://127.0.0.1:{mirror.server_port}",
            gateway_state,
            set(json.loads((bundle / "bundle.json").read_text())["canary_paths"]),
        ))
        self.addCleanup(gateway.server_close)
        self.addCleanup(gateway.shutdown)
        result = run_probe(
            f"http://127.0.0.1:{gateway.server_port}", bundle,
            gateway_state / "gateway.sqlite3", state / "evidence.sqlite3",
        )
        self.assertTrue(result["ok"])
        self.assertTrue(result["distinct_mirror_sessions"])
        self.assertGreater(result["linked_mirror_events"], 0)
        with self.assertRaises(ValueError):
            _local_base("https://example.com")

    def test_only_local_upstreams_are_accepted(self):
        with self.assertRaises(ValueError):
            upstream_url("https://example.com")
        with self.assertRaises(ValueError):
            upstream_url("http://example.com")
        with self.assertRaises(ValueError):
            upstream_url("http://127.0.0.1:1234/admin")


if __name__ == "__main__":
    unittest.main()
