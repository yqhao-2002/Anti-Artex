import json
from contextlib import closing
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

from anti_artex.mirror_builder import build
from anti_artex.mirror_server import MirrorServer
from anti_artex.scenario import verify_evidence


ROOT = Path(__file__).resolve().parents[1]
LANPORT = ROOT / "examples" / "lanport"


class ScenarioTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.mirror = Path(self.tmp.name) / "mirror"
        build(SimpleNamespace(
            source_dir=str(LANPORT), url=None, site_origin=None,
            openapi=str(LANPORT / "openapi.json"), har=None,
            browser_inventory=None, source_code=str(LANPORT),
            max_pages=20, output=str(self.mirror),
        ))
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def start_mirror(self):
        server = MirrorServer(("127.0.0.1", 0), self.mirror)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server, f"http://127.0.0.1:{server.server_port}"

    def call(self, base, path, cookie="", authorization=""):
        headers = {}
        if cookie:
            headers["Cookie"] = cookie
        if authorization:
            headers["Authorization"] = authorization
        request = urllib.request.Request(base + path, headers=headers)
        try:
            response = self.opener.open(request, timeout=3)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            return response.status, dict(response.headers), response.read()

    def test_preset_actions_and_mirror_evidence(self):
        server, base = self.start_mirror()
        status, headers, body = self.call(
            base, "/api/v1/internal/exports?token=do-not-store",
            authorization="Bearer hidden-value",
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(json.loads(body)["items"]), 1)
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        status, _, body = self.call(base, "/api/v1/internal/exports", cookie)
        self.assertEqual(len(json.loads(body)["items"]), 2)
        download = json.loads(body)["items"][0]["download_url"]
        self.assertEqual(self.call(base, download, cookie)[0], 200)
        status, _, body = self.call(base, "/api/v1/internal/exports", cookie)
        self.assertEqual(len(json.loads(body)["items"]), 3)
        db_path = self.mirror / "state" / "evidence.sqlite3"
        valid, count = verify_evidence(db_path)
        self.assertTrue(valid)
        self.assertEqual(count, 4)
        with closing(sqlite3.connect(db_path)) as db:
            text = "\n".join(row[0] for row in db.execute(
                "SELECT detail_json FROM events ORDER BY id"
            ))
        self.assertNotIn("hidden-value", text)
        self.assertNotIn("do-not-store", text)
        self.assertIn("token", text)
        self.assertIn("decoy_download", text)
        with closing(sqlite3.connect(db_path)) as db:
            db.execute("UPDATE events SET detail_json='tampered' WHERE id=2")
            db.commit()
        self.assertFalse(verify_evidence(db_path)[0])

    def test_parallel_replay_keeps_evidence_chain(self):
        server, base = self.start_mirror()
        _, headers, _ = self.call(base, "/api/v1/overview")
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(
                lambda index: self.call(base, f"/api/v1/probe-{index}", cookie)[0],
                range(24),
            ))
        self.assertEqual(results, [404] * 24)
        valid, count = verify_evidence(self.mirror / "state" / "evidence.sqlite3")
        self.assertTrue(valid)
        self.assertEqual(count, 25)


if __name__ == "__main__":
    unittest.main()
