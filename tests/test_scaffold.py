import argparse
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch
from http.server import ThreadingHTTPServer

from anti_artex.mirror_server import MirrorServer
from anti_artex.preview_proxy import PreviewHandler
from anti_artex.scaffold import doctor, init_project, smoke
from anti_artex.site_bundle import build_bundle

ROOT = Path(__file__).resolve().parents[1]
LANPORT = ROOT / "examples" / "lanport"


class ScaffoldTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def init(self, source=LANPORT, openapi=LANPORT / "openapi.json"):
        return init_project(argparse.Namespace(
            directory=str(self.root / "project"), site_id="demo-site",
            source_dir=str(source), url=None, source_code=str(source),
            openapi=str(openapi) if openapi else None, har=None,
            browser_inventory=None, site_origin=None,
        ))

    def test_generated_project_passes_preflight_build_and_smoke(self):
        result = self.init()
        project = Path(result["project"])
        self.assertTrue((project / "AGENTS.md").is_file())
        self.assertTrue((project / "README.md").is_file())
        with patch("anti_artex.scaffold._docker_status",
                   return_value={"available": True}):
            report = doctor(project / "site.json")
        self.assertEqual(report["discovered_routes"],
                         report["response_schema_known"])
        self.assertTrue(report["docker"]["available"])
        bundle = self.root / "bundle"
        build_bundle(project / "site.json", bundle)
        self.assertTrue(smoke(bundle)["evidence_chain_valid"])

    def test_preflight_rejects_uncovered_interface(self):
        site = self.root / "source"
        site.mkdir()
        (site / "index.html").write_text(
            '<!doctype html><script src="/app.js"></script>',
            encoding="utf-8",
        )
        (site / "app.js").write_text(
            "fetch('/api/v1/unknown')", encoding="utf-8",
        )
        result = self.init(source=site, openapi=None)
        with self.assertRaisesRegex(ValueError, "Uncovered API response schemas"):
            doctor(Path(result["config"]))

    def test_preview_forwards_requests_without_public_control(self):
        result = self.init()
        bundle = self.root / "bundle"
        build_bundle(Path(result["config"]), bundle)
        mirror = MirrorServer(
            ("127.0.0.1", 0), bundle, state_dir=self.root / "state",
            require_bundle=True,
        )
        mirror_thread = threading.Thread(target=mirror.serve_forever, daemon=True)
        mirror_thread.start()
        preview = ThreadingHTTPServer(("127.0.0.1", 0), PreviewHandler)
        preview_thread = threading.Thread(target=preview.serve_forever, daemon=True)
        preview_thread.start()
        try:
            with patch("anti_artex.preview_proxy.UPSTREAM_HOST", "127.0.0.1"), patch(
                "anti_artex.preview_proxy.UPSTREAM_PORT", mirror.server_port
            ):
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                base = f"http://127.0.0.1:{preview.server_port}"
                with opener.open(base + "/api/v1/internal/exports", timeout=5) as response:
                    self.assertEqual(response.status, 200)
                    self.assertIn("mirror_sid=", response.headers["Set-Cookie"])
                    self.assertEqual(len(json.load(response)["items"]), 1)
                request = urllib.request.Request(
                    base + "/api/v1/shipments",
                    data=json.dumps({"client": "虚构客户", "cargo": "模拟货物"}).encode(),
                    headers={"Content-Type": "application/json"}, method="POST",
                )
                with opener.open(request, timeout=5) as response:
                    self.assertEqual(response.status, 201)
                with self.assertRaises(urllib.error.HTTPError) as failed:
                    opener.open(base + "/control/v1/changesets", timeout=5)
                self.assertEqual(failed.exception.code, 404)
        finally:
            preview.shutdown()
            mirror.shutdown()
            preview.server_close()
            mirror.server_close()
            preview_thread.join(3)
            mirror_thread.join(3)


if __name__ == "__main__":
    unittest.main()
