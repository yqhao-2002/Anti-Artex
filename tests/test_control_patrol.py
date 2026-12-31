import json
from contextlib import closing
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from anti_artex.control import ControlStore
from anti_artex.mirror_server import MirrorServer
from anti_artex.patrol_agent import PatrolAgent
from anti_artex.scenario import verify_evidence
from anti_artex.site_bundle import build_bundle, validate_bundle

ROOT = Path(__file__).resolve().parents[1]
FAKE_HEALTH = {
    "service": "虚构服务", "status": "模拟巡检",
    "mode": "虚构模式", "time": "虚构时间",
}


class FakeModel:
    def __init__(self):
        self.prompt = ""

    def json(self, prompt, **_kwargs):
        self.prompt = prompt
        return {"scope": "session", "ops": [{
            "type": "api.response.set", "path": "/api/v1/health",
            "body": FAKE_HEALTH,
        }]}


class ControlPatrolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bundle = self.root / "bundle"
        self.control_dir = self.root / "control"
        self.state_dir = self.root / "state"
        build_bundle(ROOT / "examples/lanport/site.json", self.bundle)
        self.meta = validate_bundle(self.bundle)
        self.server = MirrorServer(("127.0.0.1", 0), self.bundle,
                                   state_dir=self.state_dir, require_bundle=True,
                                   control_dir=self.control_dir)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def call(self, path, cookie="", authorization=""):
        headers = {"Cookie": cookie} if cookie else {}
        if authorization:
            headers["Authorization"] = authorization
        request = urllib.request.Request(self.base + path, headers=headers)
        try:
            response = self.opener.open(request, timeout=3)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            return response.status, response.headers, response.read()

    def change(self, ops, revision=0, scope="site", sid=None):
        result = {
            "format_version": 1, "bundle_id": self.meta["build_id"],
            "base_revision": revision, "scope": scope, "ops": ops,
        }
        if sid:
            result["session_id"] = sid
        return result

    def test_patrol_publishes_session_change_without_raw_request_data(self):
        _, headers, _ = self.call(
            "/api/v1/internal/exports?token=private-query",
            authorization="Bearer hidden-token",
        )
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        sid = cookie.split("=", 1)[1]
        model = FakeModel()
        patrol = PatrolAgent(
            self.bundle, self.state_dir / "evidence.sqlite3",
            self.control_dir, model,
        )
        result = patrol.run_once()
        self.assertEqual(result["status"], "published")
        self.assertEqual(result["session_id"], sid)
        self.assertNotIn("private-query", model.prompt)
        self.assertNotIn("hidden-token", model.prompt)
        self.assertEqual(json.loads(self.call("/api/v1/health", cookie)[2]),
                         FAKE_HEALTH)
        self.assertNotEqual(json.loads(self.call("/api/v1/health")[2]),
                            FAKE_HEALTH)
        self.assertEqual(patrol.run_once()["status"], "no_trigger")
        self.assertEqual(self.call("/control/v1/changesets")[0], 404)
        with closing(sqlite3.connect(self.state_dir / "evidence.sqlite3")) as db:
            events = [json.loads(row[0])["detail"] for row in db.execute(
                "SELECT detail_json FROM events ORDER BY id"
            )]
        self.assertEqual(events[1]["control_revision"], 1)
        self.assertTrue(verify_evidence(self.state_dir / "evidence.sqlite3")[0])

    def test_patrol_revises_rejected_model_operation(self):
        _, headers, _ = self.call("/api/v1/internal/exports")
        cookie = headers["Set-Cookie"].split(";", 1)[0]

        class RevisingModel:
            def __init__(self):
                self.calls = 0

            def json(self, prompt, **_kwargs):
                self.calls += 1
                path = ("/api/v1/internal/exports" if self.calls == 1
                        else "/api/v1/health")
                return {"scope": "session", "ops": [{
                    "type": "api.response.set", "path": path,
                    "body": FAKE_HEALTH,
                }]}

        model = RevisingModel()
        patrol = PatrolAgent(self.bundle,
                             self.state_dir / "evidence.sqlite3",
                             self.control_dir, model)
        self.assertEqual(patrol.run_once()["status"], "published")
        self.assertEqual(model.calls, 2)
        self.assertEqual(json.loads(self.call("/api/v1/health", cookie)[2]),
                         FAKE_HEALTH)

    def test_changeset_validation_and_page_publication(self):
        store = ControlStore(self.bundle, self.control_dir)
        with self.assertRaisesRegex(ValueError, "not editable"):
            store.apply(self.change([{
                "type": "api.response.set", "path": "/api/v1/unknown",
                "body": FAKE_HEALTH,
            }]))
        with self.assertRaisesRegex(ValueError, "external URL"):
            store.apply(self.change([{
                "type": "page.set", "path": "index.html",
                "content": '<a href="https://example.com">outside</a>',
            }]))
        self.assertFalse((self.control_dir / "current.json").exists())
        published = store.apply(self.change([{
            "type": "page.set", "path": "index.html",
            "content": "<!doctype html><title>虚构巡检页</title>",
        }]))
        self.assertEqual(published["revision"], 1)
        self.assertIn("虚构巡检页", self.call("/")[2].decode())
        with self.assertRaisesRegex(ValueError, "Stale"):
            store.apply(self.change([{
                "type": "page.reset", "path": "index.html",
            }]))
        store.apply(self.change([{
            "type": "page.reset", "path": "index.html",
        }], revision=1))
        self.assertNotIn("虚构巡检页", self.call("/")[2].decode())


if __name__ == "__main__":
    unittest.main()
