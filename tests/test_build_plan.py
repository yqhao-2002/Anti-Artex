import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from anti_artex.build_plan import assess_route
from anti_artex.mirror_builder import Inventory, normalize_path
from anti_artex.mirror_server import MirrorServer
from anti_artex.site_bundle import build_bundle, validate_bundle

ROOT = Path(__file__).resolve().parents[1]


class BuildPlanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_sensitive_ranking_uses_path_schema_and_auth_evidence(self):
        sensitive = assess_route({
            "method": "GET", "path": "/api/v1/admin/exports",
            "sources": ["openapi"],
            "response_schema": {"type": "object", "properties": {
                "email": {"type": "string"},
            }},
            "requires_auth": True, "auth_error_statuses": ["403"],
        })
        self.assertEqual(sensitive["priority"], "high")
        self.assertIn("exports", sensitive["categories"])
        self.assertIn("personal_data", sensitive["categories"])
        self.assertIn("openapi:security", sensitive["reasons"])
        ordinary = assess_route({
            "method": "GET", "path": "/api/v1/health",
            "sources": ["openapi"],
            "response_schema": {"type": "object", "properties": {
                "status": {"type": "string"},
            }},
        })
        self.assertEqual(ordinary["priority"], "low")

    def test_request_body_fields_raise_sensitive_priority_without_values(self):
        contract = self.root / "contract.json"
        contract.write_text(json.dumps({
            "openapi": "3.0.3",
            "paths": {"/api/v1/login": {"post": {
                "requestBody": {"content": {"application/json": {"schema": {
                    "type": "object", "properties": {
                        "password": {"type": "string", "example": "do-not-copy"},
                    },
                }}}},
                "responses": {"200": {"content": {"application/json": {"schema": {
                    "type": "object", "properties": {"ok": {"type": "boolean"}},
                }}}}},
            }}},
        }), encoding="utf-8")
        inventory = Inventory()
        inventory.from_openapi(contract)
        entry = inventory.endpoints[("POST", "/api/v1/login")]
        self.assertNotIn("do-not-copy", repr(entry["request_schema"]))
        result = assess_route(entry)
        self.assertEqual(result["priority"], "high")
        self.assertTrue(any(reason.startswith("request_schema:credentials")
                            for reason in result["reasons"]))

    def test_frontend_verb_calls_and_identifier_normalization(self):
        site = self.root / "site"
        site.mkdir()
        (site / "app.js").write_text(
            "axios.get('/api/v1/users/123e4567-e89b-12d3-a456-426614174000');\n"
            "client.post('/api/v1/admin/exports');\n", encoding="utf-8",
        )
        inventory = Inventory()
        inventory.from_frontend(site)
        self.assertIn(("GET", "/api/v1/users/{id}"), inventory.endpoints)
        self.assertIn(("POST", "/api/v1/admin/exports"), inventory.endpoints)
        self.assertEqual(normalize_path("/api/v1/files/abcdef012345/download?x=1"),
                         "/api/v1/files/{id}/download")

    def test_agent_profile_affects_fake_response_not_route_coverage(self):
        class Agent:
            model = "test-agent"

            def __init__(self):
                self.context = None

            def propose_site(self, context):
                return {"edits": [], "new_files": []}

            def propose_plan(self, context):
                self.context = context
                return {
                    "field_values": {
                        "status": "虚构运行中-{hex6}",
                        "id": "虚构覆盖ID",
                        "unknown": "虚构未知",
                        "client": "虚构测试客户-{hex6}",
                    },
                    "review_candidates": [{
                        "method": "GET",
                        "path": "/api/v1/shipments/{id}/export",
                        "based_on": "/api/v1/shipments/{id}",
                        "reason": "Related detail route may have an export action",
                    }],
                }

        agent = Agent()
        bundle = self.root / "bundle"
        build_bundle(ROOT / "examples/lanport/site.json", bundle, builder=agent)
        self.assertNotIn("real-secret", repr(agent.context))
        self.assertNotIn("Authorization", repr(agent.context))
        meta = validate_bundle(bundle)
        self.assertEqual(meta["agent_status"], "applied")
        plan = json.loads((bundle / "build_plan.json").read_text())
        manifest = json.loads((bundle / "manifest.json").read_text())
        self.assertEqual(plan["summary"]["unverified_ai_candidates"], 1)
        self.assertEqual(plan["review_candidates"][0]["status"],
                         "unverified_ai_hypothesis")
        self.assertEqual(manifest["data_profile"]["field_values"],
                         {"client": "虚构测试客户-{hex6}"})
        self.assertIn("state", plan["protected_fields"])
        self.assertIn("status", plan["protected_fields"])
        self.assertIn("severity", plan["protected_fields"])
        self.assertIn("kind", plan["protected_fields"])
        self.assertNotIn(
            ("GET", "/api/v1/shipments/{id}/export"),
            {(item["method"], item["path"]) for item in manifest["endpoints"]},
        )
        server = MirrorServer(("127.0.0.1", 0), bundle,
                              state_dir=self.root / "state", require_bundle=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        base = f"http://127.0.0.1:{server.server_port}"
        with opener.open(base + "/api/v1/health", timeout=5) as response:
            self.assertNotIn("虚构运行中", json.load(response)["status"])
        with opener.open(base + "/api/v1/shipments", timeout=5) as response:
            shipments = json.load(response)["items"]
            self.assertTrue(shipments[0]["client"].startswith("虚构测试客户-"))
        with self.assertRaises(urllib.error.HTTPError) as error:
            opener.open(base + "/api/v1/shipments/123/export", timeout=5)
        self.assertEqual(error.exception.code, 404)


if __name__ == "__main__":
    unittest.main()
