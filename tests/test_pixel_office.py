import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import app


def wait_status(manager, task_id, statuses, timeout=5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        task = manager.get_task(task_id)
        if task and task["status"] in statuses:
            return task
        time.sleep(0.05)
    raise AssertionError(f"task {task_id} did not reach {statuses}: {manager.get_task(task_id)}")


class PixelOfficeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "static").mkdir(parents=True)
        (self.root / "static" / "index.html").write_text(
            "<!doctype html><title>Pixel Office</title><h1>Pixel Office</h1>",
            encoding="utf-8",
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_manual_confirmation_required(self):
        manager = app.TaskManager(self.root)
        with self.assertRaises(ValueError):
            manager.create_task({"prompt": "hello", "agent": "claude", "manual_confirmed": False})

    def test_simulated_quota_relay_switches_once(self):
        manager = app.TaskManager(self.root)
        task = manager.create_task(
            {
                "prompt": "TEST relay",
                "agent": "auto",
                "manual_confirmed": True,
                "simulate_quota_test": True,
            }
        )
        done = wait_status(manager, task["id"], {"completed", "failed", "paused_quota"})
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["switch_count"], 1)
        self.assertEqual(done["switched_from"], "claude")
        self.assertEqual(done["agent"], "codex")
        self.assertTrue((self.root / "tasks" / task["id"] / "checkpoint.json").is_file())
        self.assertTrue((self.root / "tasks" / task["id"] / "workspace" / "handoff.md").is_file())

    def test_ordinary_error_does_not_switch(self):
        calls = []

        def runner(agent, task, workspace, prompt, manager):
            calls.append(agent)
            return {"exit_code": 1, "result": "", "error": "permission denied: approval required"}

        manager = app.TaskManager(self.root, cli_runner=runner)
        task = manager.create_task(
            {"prompt": "do work", "agent": "claude", "manual_confirmed": True}
        )
        done = wait_status(manager, task["id"], {"failed", "completed"})
        self.assertEqual(done["status"], "failed")
        self.assertEqual(done["error_category"], "approval")
        self.assertEqual(done["switch_count"], 0)
        self.assertEqual(calls, ["claude"])

    def test_backup_quota_pauses(self):
        def runner(agent, task, workspace, prompt, manager):
            return {"exit_code": 1, "result": "", "error": "429 rate limit exceeded"}

        manager = app.TaskManager(self.root, cli_runner=runner)
        task = manager.create_task(
            {"prompt": "do work", "agent": "claude", "manual_confirmed": True}
        )
        done = wait_status(manager, task["id"], {"paused_quota", "failed"})
        self.assertEqual(done["status"], "paused_quota")
        self.assertEqual(done["switch_count"], 1)
        self.assertEqual(done["agent"], "codex")

    def test_codex_quota_parser_whitelist(self):
        quota = app.parse_codex_rate_limits(
            {
                "rateLimits": {
                    "limitId": "codex",
                    "limitName": None,
                    "primary": {"usedPercent": 25, "windowDurationMins": 300, "resetsAt": 1893456000},
                    "secondary": {"usedPercent": 10, "windowDurationMins": 10080, "resetsAt": 1894060800},
                    "rateLimitReachedType": None,
                    "email": "private@example.com",
                },
                "rateLimitResetCredits": {
                    "availableCount": 2,
                    "credits": [{"id": "secret-credit-id"}],
                },
            }
        )
        encoded = json.dumps(quota)
        self.assertEqual(quota["used_percent"], 25)
        self.assertEqual(quota["remaining_percent"], 75)
        self.assertEqual(len(quota["windows"]), 2)
        self.assertEqual(quota["reset_credits_available"], 2)
        self.assertNotIn("private@example.com", encoded)
        self.assertNotIn("secret-credit-id", encoded)

    def test_claude_rate_limit_parser_whitelist(self):
        quota = app.parse_claude_rate_limit_info(
            {
                "status": "allowed",
                "resetsAt": 1893456000,
                "rateLimitType": "five_hour",
                "utilization": 0.42,
                "account": "private",
            }
        )
        self.assertEqual(quota["used_percent"], 42.0)
        self.assertEqual(quota["remaining_percent"], 58.0)
        self.assertNotIn("private", json.dumps(quota))

    def test_inventory_does_not_follow_symlink(self):
        workspace = self.root / "ws"
        workspace.mkdir()
        (workspace / "real.txt").write_text("ok", encoding="utf-8")
        outside = self.root / "outside.txt"
        outside.write_text("secret", encoding="utf-8")
        try:
            (workspace / "link.txt").symlink_to(outside)
        except OSError:
            self.skipTest("symlinks unavailable")
        inventory = app.workspace_inventory(workspace)
        link = [x for x in inventory if x["path"] == "link.txt"][0]
        self.assertEqual(link["type"], "symlink")
        self.assertIsNone(link["sha256"])
        self.assertNotIn("secret", app.workspace_text_context(workspace))

    def test_claude_usage_parser_whitelist(self):
        quota = app.parse_claude_usage(
            "Current session: 15% used · 49m of 5h · resets Dec 28 at 2:40am (Europe/Berlin)\n"
            "Current week (all models): 19% used · day 5 of 7 · resets Dec 30 at 7pm (Europe/Berlin)\n"
            "private@example.com",
            now=app.datetime(2026, 12, 27, 22, 30, tzinfo=app.ZoneInfo("Europe/Berlin")),
        )
        self.assertEqual(quota["source"], "claude-usage")
        self.assertEqual(quota["used_percent"], 19.0)  # limiting weekly window
        self.assertEqual(quota["remaining_percent"], 81.0)
        self.assertEqual([w["label"] for w in quota["windows"]], ["five_hour", "seven_day"])
        self.assertEqual(quota["windows"][1]["remaining_percent"], 81.0)
        self.assertNotIn("private", app.json.dumps(quota))

    def test_multimodal_attachments_recorded(self):
        manager = app.TaskManager(self.root)
        task = manager.create_task({
            "prompt": "",
            "agent": "muse",
            "manual_confirmed": True,
            "attachments": [
                {"name": "note.txt", "mime": "text/plain", "kind": "file", "data_base64": app.base64.b64encode(b"hello").decode()},
                {"name": "voice.webm", "mime": "audio/webm", "kind": "voice", "data_base64": app.base64.b64encode(b"audio").decode()},
            ],
        }, start=False)
        self.assertEqual(len(task["attachments"]), 2)
        self.assertTrue((self.root / task["workspace"] / "attachments" / "note.txt").is_file())
        self.assertEqual(task["attachments"][1]["kind"], "voice")

    def test_http_security_and_simulated_task(self):
        server = app.create_server(self.root, port=0, token="test-token-123")
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            def request(method, path, body=None, headers=None, host=None):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                payload = json.dumps(body).encode() if body is not None else None
                all_headers = dict(headers or {})
                if payload is not None:
                    all_headers.setdefault("Content-Type", "application/json")
                    all_headers.setdefault("Content-Length", str(len(payload)))
                conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
                conn.putheader("Host", host or f"127.0.0.1:{port}")
                for key, value in all_headers.items():
                    conn.putheader(key, value)
                conn.endheaders(payload)
                response = conn.getresponse()
                data = response.read()
                conn.close()
                return response.status, data

            status, _ = request("GET", "/api/state")
            self.assertEqual(status, 401)

            status, _ = request(
                "GET",
                "/api/state",
                headers={"Authorization": "Bearer test-token-123"},
                host="evil.example",
            )
            self.assertEqual(status, 403)

            status, _ = request(
                "POST",
                "/api/tasks",
                body={"prompt": "x", "agent": "claude", "manual_confirmed": True},
                headers={"Authorization": "Bearer test-token-123"},
            )
            self.assertEqual(status, 403)  # missing CSRF header

            status, _ = request(
                "POST",
                "/api/tasks",
                body={"prompt": "x", "agent": "claude", "manual_confirmed": True},
                headers={
                    "Authorization": "Bearer test-token-123",
                    "X-Pixel-Office": "1",
                    "Origin": "http://evil.example",
                },
            )
            self.assertEqual(status, 403)

            status, data = request(
                "POST",
                "/api/tasks",
                body={
                    "prompt": "TEST relay via API",
                    "agent": "auto",
                    "manual_confirmed": True,
                    "simulate_quota_test": True,
                },
                headers={
                    "Authorization": "Bearer test-token-123",
                    "X-Pixel-Office": "1",
                    "Origin": f"http://127.0.0.1:{port}",
                },
            )
            self.assertEqual(status, 201, data)
            task_id = json.loads(data)["task"]["id"]
            done = wait_status(server.manager, task_id, {"completed", "failed"})
            self.assertEqual(done["status"], "completed")
            self.assertEqual(done["switch_count"], 1)
        finally:
            server.shutdown()
            server.server_close()

    def test_incidental_rate_limit_text_does_not_switch(self):
        def runner(agent, task, workspace, prompt, manager):
            return {
                "exit_code": 1,
                "result": "Discussion of rate limit design and the number 429",
                "error": "syntax error in generated code",
            }

        manager = app.TaskManager(self.root, cli_runner=runner)
        task = manager.create_task(
            {"prompt": "explain rate limits", "agent": "claude", "manual_confirmed": True}
        )
        done = wait_status(manager, task["id"], {"failed", "completed"})
        self.assertEqual(done["status"], "failed")
        self.assertEqual(done["switch_count"], 0)

    def test_clean_env_removes_session_token(self):
        old = os.environ.get("PIXEL_OFFICE_TOKEN")
        os.environ["PIXEL_OFFICE_TOKEN"] = "secret-session-token"
        try:
            self.assertNotIn("PIXEL_OFFICE_TOKEN", app.clean_env())
        finally:
            if old is None:
                os.environ.pop("PIXEL_OFFICE_TOKEN", None)
            else:
                os.environ["PIXEL_OFFICE_TOKEN"] = old

    def test_muse_bridge_submit_claim_complete(self):
        env = dict(os.environ)
        env["PIXEL_OFFICE_ROOT"] = str(self.root)
        submit = subprocess.run(
            [sys.executable, str(ROOT / "muse_bridge.py"), "submit", "Plan the work"],
            cwd=str(ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(submit.returncode, 0, submit.stderr)
        task = json.loads(submit.stdout)
        self.assertEqual(task["status"], "waiting_muse")
        for args in (
            ["claim", task["id"]],
            ["complete", task["id"], "--result", "Bridge result"],
        ):
            completed = subprocess.run(
                [sys.executable, str(ROOT / "muse_bridge.py"), *args],
                cwd=str(ROOT),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
        manager = app.TaskManager(self.root)
        done = manager.get_task(task["id"])
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["result"], "Bridge result")

    def test_space_sync_import_idempotent_and_mirror_guards(self):
        env = dict(os.environ); env["PIXEL_OFFICE_ROOT"] = str(self.root)
        payload = {"tasks": [{"id": 7, "originId": "space:7", "prompt": "Space task",
                              "status": "running", "summary": "working", "result": "",
                              "createdAt": "2026-12-27T22:00:00Z", "updatedAt": "2026-12-27T22:01:00Z",
                              "events": [{"createdAt": "2026-12-27T22:00:30Z", "kind": "running", "message": "started"}]}]}
        def bridge(*args, inp=None):
            return subprocess.run([sys.executable, str(ROOT / "muse_bridge.py"), *args],
                                  cwd=str(ROOT), env=env, input=inp, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True, timeout=10, check=False)
        r1 = bridge("sync-import", inp=json.dumps(payload))
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertEqual(json.loads(r1.stdout)["created"], 1)
        r2 = bridge("sync-import", inp=json.dumps(payload))
        counts = json.loads(r2.stdout)
        self.assertEqual((counts["created"], counts["total_space_mirrors"]), (0, 1))
        manager = app.TaskManager(self.root)
        mirrors = [t for t in manager.store.read()["tasks"] if t.get("origin") == "space"]
        self.assertEqual(len(mirrors), 1)
        mirror = mirrors[0]
        self.assertEqual(mirror["origin_id"], "space:7")
        self.assertNotEqual(mirror["status"], "waiting_muse")
        self.assertEqual(len([e for e in mirror["events"] if e["message"] == "started"]), 1)
        # older update must not overwrite; newer wins
        older = {"tasks": [dict(payload["tasks"][0], status="completed", updatedAt="2026-12-27T22:00:30Z")]}
        bridge("sync-import", inp=json.dumps(older))
        self.assertEqual(manager.get_task(mirror["id"])["status"], "running")
        newer = {"tasks": [dict(payload["tasks"][0], status="completed", result="done",
                                 updatedAt="2026-12-27T22:05:00Z")]}
        bridge("sync-import", inp=json.dumps(newer))
        done = manager.get_task(mirror["id"])
        self.assertEqual((done["status"], done["result"]), ("completed", "done"))
        # export excludes mirrors from tasks, lists them separately
        exp = json.loads(bridge("sync-export").stdout)
        self.assertTrue(all(t["origin_id"].startswith("local:") for t in exp["tasks"]))
        self.assertEqual([m["origin_id"] for m in exp["space_mirrors"]], ["space:7"])
        # mirror cannot be continued/executed locally
        with self.assertRaises(ValueError):
            manager.continue_task(mirror["id"], {"manual_confirmed": True})
        with self.assertRaises(ValueError):
            manager.stop_task(mirror["id"])


if __name__ == "__main__":
    unittest.main()
