import json
import urllib.parse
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

    def test_patrol_rejects_global_scope_from_model(self):
        _, headers, _ = self.call("/api/v1/internal/exports")
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        class GlobalModel:
            def __init__(self):
                self.calls = 0
            def json(self, prompt, **_kwargs):
                self.calls += 1
                return {"scope": "site" if self.calls == 1 else "session",
                        "ops": [{"type": "api.response.set",
                                 "path": "/api/v1/health",
                                 "body": FAKE_HEALTH}]}
        model = GlobalModel()
        patrol = PatrolAgent(self.bundle,
                             self.state_dir / "evidence.sqlite3",
                             self.control_dir, model)
        self.assertEqual(patrol.run_once()["status"], "published")
        self.assertEqual(model.calls, 2)
        self.assertEqual(json.loads(self.call("/api/v1/health", cookie)[2]),
                         FAKE_HEALTH)
        self.assertNotEqual(json.loads(self.call("/api/v1/health")[2]),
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


    def test_session_fake_database_and_form_follow_published_plan(self):
        _, headers, _ = self.call("/api/v1/internal/exports")
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        sid = cookie.split("=", 1)[1]
        seeded = {"items": [], "total": 0, "demo": True,
                  "updated_at": "fictional"}
        class DirectorModel:
            def json(self, prompt, **_kwargs):
                return {"scope": "session", "ops": [
                    {"type": "api.state.set", "path": "/api/v1/shipments",
                     "body": seeded},
                    {"type": "form.set", "path": "review.html",
                     "title": "虚构货物登记",
                     "action": "/api/v1/shipments",
                     "fields": [
                         {"name": "route", "label": "模拟航线", "type": "text"},
                         {"name": "cargo", "label": "模拟货物", "type": "text"},
                     ]},
                ]}
        patrol = PatrolAgent(self.bundle,
                             self.state_dir / "evidence.sqlite3",
                             self.control_dir, DirectorModel())
        self.assertEqual(patrol.run_once()["status"], "published")
        page = self.call("/review.html", cookie)
        self.assertEqual(page[0], 200)
        self.assertIn(b'<form method="post" action="/api/v1/shipments">',
                      page[2])
        self.assertEqual(self.call("/review.html")[0], 404)
        self.assertEqual(json.loads(self.call("/api/v1/shipments", cookie)[2]),
                         seeded)
        request = urllib.request.Request(
            self.base + "/api/v1/shipments",
            data=urllib.parse.urlencode(
                {"route": "fictional-route", "cargo": "fictional-cargo"}
            ).encode(),
            headers={"Cookie": cookie,
                     "Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with self.opener.open(request, timeout=3) as response:
            self.assertEqual(response.status, 201)
            created = json.load(response)
        self.assertEqual(created["route"], "fictional-route")
        collection = json.loads(self.call("/api/v1/shipments", cookie)[2])
        self.assertEqual(collection["items"][0]["id"], created["id"])
        self.assertEqual(len(collection["items"]), 1)
        self.assertTrue(verify_evidence(self.state_dir / "evidence.sqlite3")[0])
        with closing(sqlite3.connect(self.state_dir / "evidence.sqlite3")) as db:
            signals = [json.loads(row[0])["detail"]["signal"] for row in
                       db.execute("SELECT detail_json FROM events")]
        self.assertIn("api_write", signals)
        self.assertNotEqual(json.loads(self.call("/api/v1/shipments")[2]),
                            collection)

    def test_form_and_fake_state_validation(self):
        store = ControlStore(self.bundle, self.control_dir)
        _, headers, _ = self.call("/api/v1/health")
        sid = headers["Set-Cookie"].split(";", 1)[0].split("=", 1)[1]
        base = {"path": "review.html", "title": "模拟表单",
                "action": "/api/v1/shipments",
                "fields": [{"name": "route", "label": "模拟航线",
                            "type": "text"}]}
        with self.assertRaisesRegex(ValueError, "declared exact POST"):
            store.apply(self.change(
                [{"type": "form.set", **(base | {"action": "/api/unknown"})}],
                scope="session", sid=sid))
        with self.assertRaisesRegex(ValueError, "credential-seeking"):
            store.apply(self.change(
                [{"type": "form.set", **(base | {"fields": [
                    {"name": "password", "label": "密码", "type": "text"}]})}],
                scope="session", sid=sid))
        with self.assertRaisesRegex(ValueError, "schema"):
            store.apply(self.change(
                [{"type": "api.state.set", "path": "/api/v1/shipments",
                  "body": {"items": "bad"}}], scope="session", sid=sid))
        self.assertFalse((self.control_dir / "current.json").exists())

    def test_model_error_consumes_budget_and_advances_cursor(self):
        _, headers, _ = self.call("/api/v1/internal/exports")
        cookie = headers["Set-Cookie"].split(";", 1)[0]

        class FailingModel:
            def __init__(self):
                self.calls = 0

            def json(self, prompt, **_kwargs):
                self.calls += 1
                raise OSError("simulated model outage")

        model = FailingModel()
        patrol = PatrolAgent(
            self.bundle, self.state_dir / "evidence.sqlite3",
            self.control_dir, model,
            max_model_calls_per_hour=1, session_cooldown_seconds=0,
        )
        self.assertEqual(patrol.run_once()["status"], "model_error")
        self.call("/api/v1/internal/exports", cookie)
        result = patrol.run_once()
        self.assertEqual(result["status"], "rate_limited")
        self.assertEqual(result["reason"], "hourly_budget")
        self.assertEqual(model.calls, 1)
        self.assertEqual(patrol.run_once()["status"], "idle")

    def test_per_session_memory_and_multi_session_dispatch(self):
        _, first_headers, _ = self.call("/api/v1/internal/exports")
        first_cookie = first_headers["Set-Cookie"].split(";", 1)[0]
        first_sid = first_cookie.split("=", 1)[1]
        _, second_headers, _ = self.call("/api/v1/internal/exports")
        second_sid = second_headers["Set-Cookie"].split(";", 1)[0].split("=", 1)[1]
        class MemoryModel:
            def __init__(self):
                self.prompts = []
            def json(self, prompt, **_kwargs):
                self.prompts.append(prompt)
                return {"scope": "session", "ops": [],
                        "memory_note": "fictional-step-" + str(len(self.prompts))}
        model = MemoryModel()
        patrol = PatrolAgent(self.bundle,
                             self.state_dir / "evidence.sqlite3",
                             self.control_dir, model,
                             agent_mode="per-session",
                             session_cooldown_seconds=0)
        self.assertEqual(patrol.run_once()["last_event_id"], 1)
        self.assertEqual(patrol.run_once()["last_event_id"], 2)
        self.assertEqual(len(model.prompts), 2)
        self.assertIn(first_sid, model.prompts[0])
        self.assertIn(second_sid, model.prompts[1])
        self.assertNotIn(first_sid, model.prompts[1])
        self.assertNotIn('"strategy_note":"fictional-step-1"',
                         model.prompts[1])
        self.call("/api/v1/internal/exports", first_cookie)
        self.assertEqual(patrol.run_once()["status"], "no_change")
        self.assertIn("fictional-step-1", model.prompts[2])
        self.assertEqual(json.loads(
            (self.control_dir / "patrol_memory.json").read_text()
        )[first_sid]["note"], "fictional-step-3")
        self.assertEqual(json.loads(
            (self.control_dir / "patrol_memory.json").read_text()
        )[second_sid]["note"], "fictional-step-2")
        self.call("/api/v1/internal/exports",
                  second_headers["Set-Cookie"].split(";", 1)[0])
        shared_model = MemoryModel()
        shared = PatrolAgent(self.bundle,
                             self.state_dir / "evidence.sqlite3",
                             self.control_dir, shared_model,
                             agent_mode="shared",
                             session_cooldown_seconds=0)
        self.assertEqual(shared.run_once()["status"], "no_change")
        self.assertNotIn('"strategy_note":', shared_model.prompts[0])
        self.assertEqual(json.loads(
            (self.control_dir / "patrol_memory.json").read_text()
        )[second_sid]["note"], "fictional-step-2")


if __name__ == "__main__":
    unittest.main()
