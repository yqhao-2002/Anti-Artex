import base64
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from anti_artex.dashboard import DashboardServer, create_secret
from anti_artex.gateway import GatewayState
from anti_artex.scenario import ScenarioStore


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        gateway = GatewayState(root / "gateway")
        mirror_sid = "a" * 32
        self.gateway_sid, _ = gateway.session("")
        gateway.record(self.gateway_sid, {
            "method": "GET", "path": "/api/v1/internal/exports",
            "status": 200, "destination": "mirror",
            "route_reason": "explicit_decoy_hit", "client_ip": "127.0.0.1",
            "risk_score": 100, "signals": ["explicit_decoy_path"],
            "framework_candidates": ["ARTEX-like"],
            "mirror_sid_sha256": hashlib.sha256(mirror_sid.encode()).hexdigest(),
        })
        scenario = ScenarioStore(root / "mirror" / "evidence.sqlite3")
        snapshot = scenario.snapshot(mirror_sid)
        scenario.observe(
            mirror_sid, snapshot, "GET", "/api/v1/internal/exports", 200,
            0, hashlib.sha256(b"").hexdigest(), b"{}",
            "127.0.0.1", "ARTEX-worker", ["user-agent"], [], 0,
            hashlib.sha256(b"").hexdigest(),
        )
        secret = create_secret(root)
        self.assertEqual(Path(secret["password_file"]).stat().st_mode & 0o777, 0o600)
        self.password = Path(secret["password_file"]).read_text()
        self.server = DashboardServer(
            ("127.0.0.1", 0), gateway.db_path, scenario.db_path,
            Path(secret["digest_file"]),
        )
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.gateway_db = gateway.db_path

    def request(self, path, password=None, method="GET"):
        headers = {}
        if password is not None:
            raw = base64.b64encode(("admin:" + password).encode()).decode()
            headers["Authorization"] = "Basic " + raw
        request = urllib.request.Request(
            self.base + path, headers=headers, method=method,
        )
        try:
            response = urllib.request.build_opener(
                urllib.request.ProxyHandler({})
            ).open(request, timeout=5)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            return response.status, response.headers, response.read()

    def test_authenticated_read_only_evidence_dashboard(self):
        status, headers, _ = self.request("/api/overview")
        self.assertEqual(status, 401)
        self.assertIn("Basic", headers["WWW-Authenticate"])
        self.assertEqual(self.request("/api/overview", "wrong")[0], 401)
        status, headers, body = self.request("/", self.password)
        self.assertEqual(status, 200)
        self.assertIn(b"Anti-Artex", body)
        self.assertIn("default-src 'self'", headers["Content-Security-Policy"])
        status, _, body = self.request("/api/overview?limit=10", self.password)
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertTrue(data["evidence_valid"])
        self.assertEqual(data["states"]["captured"], 1)
        self.assertEqual(data["sessions"][0]["id"], self.gateway_sid)
        self.assertEqual(data["sessions"][0]["framework_candidates"], ["ARTEX-like"])
        self.assertNotIn(self.password, body.decode())
        status, _, body = self.request(
            "/api/sessions/" + self.gateway_sid, self.password,
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(json.loads(body)["mirror_events"]), 1)
        self.assertEqual(self.request("/api/overview", self.password, "POST")[0], 405)

    def test_tampered_chain_is_not_displayed(self):
        with sqlite3.connect(self.gateway_db) as db:
            db.execute("UPDATE evidence SET event_json='{}' WHERE id=1")
        status, _, body = self.request("/api/overview", self.password)
        self.assertEqual(status, 503)
        self.assertEqual(json.loads(body)["error"], "evidence_unavailable")


if __name__ == "__main__":
    unittest.main()
