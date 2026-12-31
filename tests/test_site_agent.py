import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from anti_artex.mirror_server import MirrorServer
from anti_artex.site_bundle import build_bundle, validate_bundle

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "examples/lanport/site.json"


class SiteAgentBase:
    def propose_plan(self, context):
        return {"field_values": {}, "review_candidates": []}


class SiteAgentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_coding_agent_builds_page_form_script_and_fake_workflow(self):
        class Agent(SiteAgentBase):
            model = "test-coding-agent"

            def propose_site(self, context):
                assert context["files"]
                assert any(item["method"] == "POST" and
                           item["path"] == "/api/v1/shipments"
                           for item in context["routes"])
                return {
                    "summary": "Add a fictional shipment workflow page",
                    "edits": [{
                        "path": "index.html",
                        "old": "</body>",
                        "new": '<a href="/workflow.html">演示运单工作台</a></body>',
                    }],
                    "new_files": [{
                        "path": "workflow.html",
                        "content": (
                            '<!doctype html><html><head><meta charset="utf-8">'
                            '<link rel="stylesheet" href="/workflow.css"></head>'
                            '<body><h1>虚构运单工作台</h1>'
                            '<form id="demo-form"><input name="client" required>'
                            '<input name="cargo" required><button>创建</button></form>'
                            '<script src="/workflow.js"></script></body></html>'
                        ),
                    }, {
                        "path": "workflow.css",
                        "content": "body{font:16px sans-serif;max-width:42rem;margin:auto}",
                    }, {
                        "path": "workflow.js",
                        "content": (
                            "document.getElementById('demo-form').addEventListener("
                            "'submit',async e=>{e.preventDefault();await fetch("
                            "'/api/v1/shipments',{method:'POST',headers:{"
                            "'Content-Type':'application/json'},body:JSON.stringify("
                            "Object.fromEntries(new FormData(e.target)))})});"
                        ),
                    }],
                }

        bundle = self.root / "bundle"
        build_bundle(CONFIG, bundle, builder=Agent())
        meta = validate_bundle(bundle)
        self.assertEqual(meta["site_agent_status"], "applied")
        report = json.loads((bundle / "construction_report.json").read_text())
        self.assertEqual(report["unknown_frontend_routes"], 0)
        self.assertEqual(len(report["changed_files"]), 4)
        server = MirrorServer(("127.0.0.1", 0), bundle,
                              state_dir=self.root / "state", require_bundle=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        base = f"http://127.0.0.1:{server.server_port}"
        with opener.open(base + "/workflow.html", timeout=5) as response:
            self.assertIn("虚构运单工作台", response.read().decode())
        request = urllib.request.Request(
            base + "/api/v1/shipments",
            data=json.dumps({"client": "虚构客户", "cargo": "模拟货物"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(request, timeout=5) as response:
            self.assertEqual(response.status, 201)
            self.assertTrue(json.load(response)["id"].startswith("FAKE-"))

    def test_agent_repairs_unknown_route_after_validation_feedback(self):
        class Agent(SiteAgentBase):
            def __init__(self):
                self.calls = 0

            def propose_site(self, context):
                self.calls += 1
                if self.calls == 1:
                    return {"new_files": [{
                        "path": "workflow.js",
                        "content": "fetch('/api/v1/not-in-contract')",
                    }]}
                assert "unknown API" in context["validation_feedback"][-1]
                return {"new_files": [{
                    "path": "workflow.js",
                    "content": "fetch('/api/v1/shipments',{method:'POST'})",
                }]}

        agent = Agent()
        bundle = self.root / "repaired"
        build_bundle(CONFIG, bundle, builder=agent)
        report = json.loads((bundle / "construction_report.json").read_text())
        self.assertEqual(report["attempts"], 2)
        self.assertEqual(agent.calls, 2)
        self.assertEqual(report["unknown_frontend_routes"], 0)
        self.assertTrue((bundle / "site/workflow.js").is_file())

    def test_unknown_api_and_external_url_are_rejected_before_publish(self):
        class Agent(SiteAgentBase):
            def __init__(self, content):
                self.content = content

            def propose_site(self, context):
                return {"edits": [], "new_files": [{
                    "path": "extra.js", "content": self.content,
                }]}

        for name, content, message in [
            ("unknown", "fetch('/api/v1/not-in-contract')", "unknown API"),
            ("external", "fetch('https://outside.example/data')", "external URL"),
        ]:
            output = self.root / name
            with self.assertRaisesRegex(ValueError, message):
                build_bundle(CONFIG, output, builder=Agent(content))
            self.assertFalse(output.exists())


    def test_multiline_fetch_method_scan(self):
        from anti_artex.mirror_builder import Inventory

        site = self.root / "multiline"
        site.mkdir()
        (site / "app.js").write_text(
            "fetch('/api/v1/reservations', {\n"
            "  method: 'POST',\n"
            "  body: JSON.stringify({event_id:'fake'})\n"
            "});",
            encoding="utf-8",
        )
        inventory = Inventory()
        inventory.from_frontend(site)
        self.assertIn(("POST", "/api/v1/reservations"), inventory.endpoints)
        self.assertNotIn(("GET", "/api/v1/reservations"), inventory.endpoints)

if __name__ == "__main__":
    unittest.main()
