import json
from contextlib import closing
import sqlite3
import tempfile
import threading
import time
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


class BlockingModel:
    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()

    def choose(self, context):
        self.started.set()
        self.release.wait(timeout=5)
        return "catalog_audit"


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

    def start_mirror(self, model=None):
        server = MirrorServer(("127.0.0.1", 0), self.mirror, model_client=model)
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

    def test_slow_model_never_blocks_requests(self):
        model = BlockingModel()
        server, base = self.start_mirror(model)
        try:
            _, headers, body = self.call(base, "/api/v1/internal/exports")
            cookie = headers["Set-Cookie"].split(";", 1)[0]
            self.assertEqual(len(json.loads(body)["items"]), 1)
            self.assertTrue(model.started.wait(timeout=2))
            started = time.monotonic()
            _, _, body = self.call(base, "/api/v1/internal/exports", cookie)
            elapsed = time.monotonic() - started
            self.assertEqual(len(json.loads(body)["items"]), 2)
            self.assertLess(elapsed, 1.0)
        finally:
            model.release.set()
        deadline = time.monotonic() + 3
        while server.scenario.snapshot(cookie.split("=", 1)[1]).action != "catalog_audit":
            if time.monotonic() > deadline:
                self.fail("background model did not update future action")
            time.sleep(0.02)
        _, _, body = self.call(base, "/api/v1/internal/exports", cookie)
        self.assertEqual(len(json.loads(body)["items"]), 3)
        valid, count = verify_evidence(self.mirror / "state" / "evidence.sqlite3")
        self.assertTrue(valid)
        self.assertGreaterEqual(count, 4)

    def test_stale_model_choice_cannot_override_newer_preset(self):
        class DelayedModel:
            def __init__(self):
                self.started = threading.Event()
                self.release = threading.Event()

            def choose(self, context):
                if context.trigger == "canary_catalog":
                    self.started.set()
                    self.release.wait(timeout=5)
                    return "catalog_more"
                return "catalog_audit"

        model = DelayedModel()
        server, base = self.start_mirror(model)
        _, headers, body = self.call(base, "/api/v1/internal/exports")
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        sid = cookie.split("=", 1)[1]
        self.assertTrue(model.started.wait(timeout=2))
        download = json.loads(body)["items"][0]["download_url"]
        self.assertEqual(self.call(base, download, cookie)[0], 200)
        model.release.set()
        deadline = time.monotonic() + 3
        while server.scenario.jobs.unfinished_tasks:
            if time.monotonic() > deadline:
                self.fail("model worker did not finish")
            time.sleep(0.02)
        self.assertEqual(server.scenario.snapshot(sid).action, "catalog_audit")
        with closing(sqlite3.connect(self.mirror / "state" / "evidence.sqlite3")) as db:
            decisions = [json.loads(row[0])["detail"] for row in db.execute(
                "SELECT detail_json FROM events WHERE kind='model_decision' ORDER BY id"
            )]
        self.assertEqual(decisions[0]["result"], "stale")
        self.assertTrue(verify_evidence(self.mirror / "state" / "evidence.sqlite3")[0])

    def test_strategy_interface_receives_labels_only(self):
        class CapturingAdvisor:
            def __init__(self):
                self.context = None
                self.called = threading.Event()

            def choose(self, context):
                self.context = context
                self.called.set()
                return context.current_action

        advisor = CapturingAdvisor()
        server, base = self.start_mirror(advisor)
        _, headers, _ = self.call(base, "/api/v1/overview")
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        self.call(
            base, "/api/v1/unknown?token=private-query", cookie,
            authorization="Bearer private-token",
        )
        self.assertTrue(advisor.called.wait(timeout=2))
        context = advisor.context
        self.assertEqual(context.schema_version, 1)
        self.assertEqual(context.trigger, "api_probe")
        self.assertEqual(context.recent_signals, ("routine", "api_probe"))
        self.assertEqual(context.current_action, "catalog_more")
        self.assertEqual(context.allowed_actions, ("catalog_more", "catalog_audit"))
        self.assertNotIn("private-query", repr(context))
        self.assertNotIn("private-token", repr(context))

    def test_model_cannot_regress_or_invent_actions(self):
        class RegressiveModel:
            def choose(self, context):
                return "catalog_basic"

        server, base = self.start_mirror(RegressiveModel())
        _, headers, _ = self.call(base, "/api/v1/internal/exports")
        sid = headers["Set-Cookie"].split(";", 1)[0].split("=", 1)[1]
        deadline = time.monotonic() + 3
        while server.scenario.jobs.unfinished_tasks:
            if time.monotonic() > deadline:
                self.fail("model worker did not finish")
            time.sleep(0.02)
        self.assertEqual(server.scenario.snapshot(sid).action, "catalog_more")
        valid, count = verify_evidence(self.mirror / "state" / "evidence.sqlite3")
        self.assertTrue(valid)
        self.assertEqual(count, 2)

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
