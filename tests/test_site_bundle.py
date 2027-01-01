import json
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from anti_artex.control import ControlStore
from anti_artex.mirror_server import MirrorServer
from anti_artex.site_bundle import build_bundle, validate_bundle

ROOT = Path(__file__).resolve().parents[1]


class SiteBundleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def make_site(self, with_contract=True):
        site = self.root / "other-site"
        site.mkdir()
        (site / "index.html").write_text(
            '<!doctype html><title>Other site</title><script src="/app.js"></script>',
            encoding="utf-8",
        )
        (site / "app.js").write_text("fetch('/api/v1/ping');", encoding="utf-8")
        contract = self.root / "other-openapi.json"
        if with_contract:
            contract.write_text(json.dumps({
                "openapi": "3.0.3",
                "paths": {
                    "/api/v1/ping": {
                        "get": {"responses": {
                            "200": {"content": {"application/json": {
                                "schema": {"type": "object", "properties": {
                                    "status": {"type": "string"},
                                }}
                            }}}
                        }}
                    }
                },
            }), encoding="utf-8")
        config = self.root / "other-site.json"
        spec = {
            "format_version": 1, "site_id": "other-site",
            "source_dir": "other-site",
            "canary_paths": ["/api/v1/internal/exports"],
            "required_routes": [{"method": "GET", "path": "/api/v1/ping"}],
            "fake_data": {
                "mode": "schema_generated",
                "unknown_api_status": 404,
                "session_state": "isolated",
            },
        }
        if with_contract:
            spec["openapi"] = "other-openapi.json"
        config.write_text(json.dumps(spec), encoding="utf-8")
        return config

    def test_two_independent_sites_build_and_serve_without_source_backend(self):
        lanport = self.root / "lanport-bundle"
        other = self.root / "other-bundle"
        build_bundle(ROOT / "examples/lanport/site.json", lanport)
        build_bundle(self.make_site(), other)
        self.assertNotEqual(validate_bundle(lanport)["build_id"],
                            validate_bundle(other)["build_id"])
        self.assertEqual(lanport.stat().st_mode & 0o777, 0o755)
        self.assertEqual((lanport / "bundle.json").stat().st_mode & 0o777, 0o644)
        self.assertEqual(validate_bundle(other)["site_id"], "other-site")
        self.assertFalse((lanport / "site/server.py").exists())
        self.assertFalse((other / "site/other-openapi.json").exists())
        state = self.root / "separate-state"
        server = MirrorServer(("127.0.0.1", 0), other,
                              state_dir=state, require_bundle=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(base + "/api/v1/ping", timeout=5) as response:
            self.assertEqual(response.status, 200)
            self.assertIn("status", json.load(response))
        with opener.open(base + "/api/v1/internal/exports", timeout=5) as response:
            self.assertEqual(response.status, 200)
            self.assertIn("items", json.load(response))
        self.assertTrue((state / "evidence.sqlite3").is_file())
        self.assertFalse((other / "state").exists())

    def test_declared_api_outside_api_prefix_uses_fake_handler(self):
        config = self.make_site()
        spec = json.loads(config.read_text())
        spec["required_routes"] = [{"method": "GET", "path": "/v2/accounts"}]
        spec["api_prefixes"] = ["/api/", "/v2/"]
        spec["canary_paths"] = ["/v2/accounts"]
        config.write_text(json.dumps(spec))
        (self.root / "other-site" / "app.js").write_text("fetch('/v2/accounts');")
        contract = self.root / "other-openapi.json"
        data = json.loads(contract.read_text())
        data["paths"]["/v2/accounts"] = data["paths"].pop("/api/v1/ping")
        contract.write_text(json.dumps(data))
        bundle = self.root / "nonstandard-route-bundle"
        build_bundle(config, bundle)
        plan = json.loads((bundle / "build_plan.json").read_text())
        self.assertTrue(next(item["is_decoy"] for item in plan["routes"]
                             if item["path"] == "/v2/accounts"))
        store = ControlStore(bundle, self.root / "nonstandard-control")
        with self.assertRaisesRegex(ValueError, "not editable"):
            store.apply({
                "format_version": 1,
                "bundle_id": validate_bundle(bundle)["build_id"],
                "base_revision": 0, "scope": "site",
                "ops": [{"type": "api.response.set", "path": "/v2/accounts",
                         "body": {"status": "fictional"}}],
            })
        server = MirrorServer(("127.0.0.1", 0), bundle, require_bundle=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(base + "/v2/accounts", timeout=5) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers.get_content_type(), "application/json")
            self.assertIn("status", json.load(response))
        request = urllib.request.Request(base + "/v2/accounts", data=b"{}")
        with self.assertRaises(urllib.error.HTTPError) as error:
            opener.open(request, timeout=5)
        self.assertEqual(error.exception.code, 404)
        with self.assertRaises(urllib.error.HTTPError) as error:
            opener.open(base + "/v2/unlisted", timeout=5)
        self.assertEqual(error.exception.code, 404)
        with self.assertRaises(urllib.error.HTTPError) as error:
            opener.open(base + "/v2", timeout=5)
        self.assertEqual(error.exception.code, 404)
        with sqlite3.connect(server.state_dir / "evidence.sqlite3") as db:
            signals = [
                json.loads(row[0])["detail"]["signal"]
                for row in db.execute("SELECT detail_json FROM events ORDER BY id")
            ]
        self.assertIn("api_probe", signals)
        self.assertIn("canary_catalog", signals)

    def test_missing_response_schema_does_not_publish_bundle(self):
        config = self.make_site(with_contract=False)
        output = self.root / "incomplete"
        with self.assertRaisesRegex(ValueError, "Uncovered API response schemas"):
            build_bundle(config, output)
        self.assertFalse(output.exists())
        self.assertEqual(list(self.root.glob(".anti-artex-bundle-*")), [])

    def test_required_route_and_canary_must_be_served(self):
        config = self.make_site()
        spec = json.loads(config.read_text())
        spec["canary_paths"] = ["/api/v1/not-present"]
        config.write_text(json.dumps(spec))
        with self.assertRaisesRegex(ValueError, "Canary path has no GET response"):
            build_bundle(config, self.root / "bad-canary")
        spec["canary_paths"] = ["/api/v1/internal/exports"]
        spec["required_routes"] = [{"method": "GET", "path": "/api/v1/hidden"}]
        config.write_text(json.dumps(spec))
        with self.assertRaisesRegex(ValueError, "Required route not discovered"):
            build_bundle(config, self.root / "bad-required")

    def test_api_prefix_cannot_cover_whole_site(self):
        config = self.make_site()
        spec = json.loads(config.read_text())
        spec["api_prefixes"] = ["/"]
        config.write_text(json.dumps(spec))
        with self.assertRaisesRegex(ValueError, "API prefixes"):
            build_bundle(config, self.root / "wide-prefix")

    def test_bundle_file_change_is_rejected_at_startup(self):
        output = self.root / "bundle"
        build_bundle(self.make_site(), output)
        (output / "site/index.html").write_text("<title>changed</title>")
        with self.assertRaisesRegex(ValueError, "hash mismatch"):
            validate_bundle(output)
        with self.assertRaisesRegex(ValueError, "hash mismatch"):
            MirrorServer(("127.0.0.1", 0), output, require_bundle=True)


if __name__ == "__main__":
    unittest.main()
