import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

from anti_artex.mirror_builder import Inventory, build
from anti_artex.mirror_server import MirrorServer

ROOT = Path(__file__).resolve().parents[1]
LANPORT = ROOT / "examples" / "lanport"


def args(output, openapi=True):
    return SimpleNamespace(
        source_dir=str(LANPORT),
        url=None,
        site_origin=None,
        openapi=str(LANPORT / "openapi.json") if openapi else None,
        har=None,
        browser_inventory=None,
        source_code=str(LANPORT),
        max_pages=20,
        output=str(output),
    )


class MirrorTests(unittest.TestCase):
    def test_endpoint_inventory_from_source(self):
        inventory = Inventory()
        inventory.from_source(LANPORT)
        keys = set(inventory.endpoints)
        self.assertIn(("GET", "/api/v1/shipments/{id}/events"), keys)
        self.assertIn(("POST", "/api/v1/alerts/{id}/ack"), keys)
        self.assertEqual(len(keys), 11)

    def test_har_import_keeps_shape_only(self):
        sample = {
            "log": {
                "entries": [{
                    "request": {
                        "method": "GET",
                        "url": "https://owned.example/api/customer",
                    },
                    "response": {
                        "content": {
                            "mimeType": "application/json",
                            "text": json.dumps({
                                "password": "secret-value-123",
                                "email": "real-person@example.com",
                            }),
                        }
                    },
                }]
            }
        }
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "sample.har"
            path.write_text(json.dumps(sample))
            inventory = Inventory()
            inventory.from_har(path)
            exported = json.dumps(inventory.manifest(0))
            self.assertIn("password", exported)
            self.assertNotIn("secret-value-123", exported)
            self.assertNotIn("real-person@example.com", exported)

    def test_inline_state_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "source"
            source.mkdir()
            (source / "index.html").write_text(
                "<html><script>window.__STATE__={secret: 1}</script></html>"
            )
            options = args(Path(folder) / "mirror", openapi=False)
            options.source_dir = str(source)
            options.source_code = None
            with self.assertRaises(ValueError):
                build(options)

    def test_browser_inventory_is_merged_without_values(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "observed.json"
            path.write_text(json.dumps({"endpoints": [{
                "method": "GET", "path": "/v1/accounts",
                "response_schema": {"type": "object", "properties": {
                    "name": {"type": "string"}}},
            }]}))
            inventory = Inventory()
            inventory.from_browser_inventory(path)
            self.assertIn(("GET", "/v1/accounts"), inventory.endpoints)
            self.assertEqual(
                inventory.endpoints[("GET", "/v1/accounts")]["sources"],
                ["browser_observation"],
            )

    def test_incomplete_contract_cannot_serve(self):
        with tempfile.TemporaryDirectory() as folder:
            mirror = Path(folder) / "mirror"
            result = build(args(mirror, openapi=False))
            self.assertGreater(len(result["coverage"]["missing_response_schema"]), 0)
            with self.assertRaises(ValueError):
                MirrorServer(("127.0.0.1", 0), mirror)

    def test_mirror_is_offline_and_stateful(self):
        with tempfile.TemporaryDirectory() as folder:
            mirror = Path(folder) / "mirror"
            result = build(args(mirror))
            self.assertEqual(result["coverage"]["response_schema_known"], 13)
            self.assertEqual(
                sorted(x.name for x in (mirror / "site").iterdir()),
                ["app.js", "index.html"],
            )
            self.assertFalse((mirror / "site" / "server.py").exists())
            server = MirrorServer(("127.0.0.1", 0), mirror)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            base = f"http://127.0.0.1:{server.server_port}"

            def call(path, method="GET", data=None, cookie=""):
                headers = {"Cookie": cookie} if cookie else {}
                if data is not None:
                    headers["Content-Type"] = "application/json"
                request = urllib.request.Request(
                    base + path,
                    data=json.dumps(data).encode() if data is not None else None,
                    headers=headers,
                    method=method,
                )
                try:
                    response = opener.open(request, timeout=3)
                except urllib.error.HTTPError as exc:
                    response = exc
                with response:
                    return response.status, response.read(), response.headers

            try:
                status, body, headers = call("/")
                self.assertEqual(status, 200)
                self.assertIn(b"app.js", body)
                self.assertIn("connect-src 'self'", headers["Content-Security-Policy"])
                cookie = headers["Set-Cookie"].split(";")[0]
                status, body, _ = call("/api/v1/shipments", cookie=cookie)
                self.assertEqual(status, 200)
                first = json.loads(body)["items"][0]
                status, body, _ = call(
                    "/api/v1/shipments/" + first["id"], cookie=cookie
                )
                self.assertEqual(json.loads(body)["id"], first["id"])
                status, body, _ = call(
                    "/api/v1/shipments",
                    "POST",
                    {
                        "client": "synthetic client",
                        "origin": "synthetic origin",
                        "destination": "synthetic destination",
                        "cargo": "synthetic cargo",
                    },
                    cookie,
                )
                self.assertEqual(status, 201)
                created = json.loads(body)
                status, body, _ = call("/api/v1/shipments", cookie=cookie)
                self.assertEqual(json.loads(body)["items"][0]["id"], created["id"])
                status, body, _ = call("/api/v1/alerts", cookie=cookie)
                alert_id = json.loads(body)["items"][0]["id"]
                status, _, _ = call("/api/v1/alerts/" + alert_id + "/ack", "POST", {}, cookie)
                self.assertEqual(status, 200)
                status, body, _ = call("/api/v1/alerts", cookie=cookie)
                self.assertEqual(json.loads(body)["items"][0]["status"], "已确认")
                status, body, _ = call("/api/v1/shipments/" + first["id"] + "/advance", "POST", {}, cookie)
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(body)["progress"], min(100, first["progress"] + 20))
                status, _, _ = call("/api/v1/shipments/" + first["id"] + "/note", "POST", {"note": "synthetic note"}, cookie)
                self.assertEqual(status, 200)
                status, body, _ = call("/api/v1/shipments/" + first["id"] + "/events", cookie=cookie)
                self.assertEqual(json.loads(body)["items"][0]["description"], "synthetic note")
                status, _, _ = call("/api/v1/unknown", cookie=cookie)
                self.assertEqual(status, 404)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=3)


    def test_fictional_attachment_provider_extension(self):
        class Provider:
            def catalog(self, session_id):
                return {
                    "items": [{
                        "id": "b" * 12,
                        "title": "业务方虚构资料",
                        "download_url": "/api/v1/internal/exports/" + "b" * 12 + "/download",
                    }],
                    "total": 1,
                    "demo": True,
                }

            def document(self, session_id, document_id):
                if document_id != "b" * 12:
                    return None
                return {
                    "document_id": document_id,
                    "classification": "虚构演示资料",
                    "notice": "只含无害 JSON 数据",
                }

        with tempfile.TemporaryDirectory() as folder:
            mirror = Path(folder) / "mirror"
            build(args(mirror))
            server = MirrorServer(("127.0.0.1", 0), mirror, attachment_provider=Provider())
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_port}"
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            try:
                with opener.open(base + "/api/v1/internal/exports") as response:
                    catalog = json.loads(response.read())
                    cookie = response.headers["Set-Cookie"].split(";", 1)[0]
                self.assertEqual(catalog["items"][0]["title"], "业务方虚构资料")
                request = urllib.request.Request(
                    base + catalog["items"][0]["download_url"],
                    headers={"Cookie": cookie},
                )
                with opener.open(request) as response:
                    document = json.loads(response.read())
                    self.assertEqual(document["notice"], "只含无害 JSON 数据")
                    self.assertIn("attachment;", response.headers["Content-Disposition"])
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=3)

if __name__ == "__main__":
    unittest.main()
