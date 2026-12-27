#!/usr/bin/env python3
"""Manual user-entry acceptance test for a running Pixel Office server.

Default run checks auth/CSRF, simulated relay, Muse bridge, stop/continue,
and Codex quota refresh. Pass --real to also run one tiny Claude task and
one tiny Codex task through the console API.
"""
import argparse
import http.client
import json
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlparse, parse_qs

ROOT = Path(__file__).resolve().parents[1]
session = json.loads((ROOT / "runtime" / "session.json").read_text(encoding="utf-8"))
parsed = urlparse(session["url"])
PORT = parsed.port
TOKEN = parse_qs(parsed.query)["token"][0]
ORIGIN = f"http://127.0.0.1:{PORT}"


def request(method, path, body=None, headers=None, host=None):
    conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=30)
    payload = json.dumps(body).encode() if body is not None else None
    all_headers = dict(headers or {})
    if payload is not None:
        all_headers.setdefault("Content-Type", "application/json")
        all_headers.setdefault("Content-Length", str(len(payload)))
    conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
    conn.putheader("Host", host or f"127.0.0.1:{PORT}")
    for key, value in all_headers.items():
        conn.putheader(key, value)
    conn.endheaders(payload)
    response = conn.getresponse()
    data = response.read()
    response_headers = dict(response.getheaders())
    conn.close()
    return response.status, response_headers, data


def api(method, path, body=None, auth=True, origin=ORIGIN, csrf=True):
    headers = {}
    if auth:
        headers["Authorization"] = f"Bearer {TOKEN}"
    if csrf and method == "POST":
        headers["X-Pixel-Office"] = "1"
    if origin:
        headers["Origin"] = origin
    status, _, data = request(method, path, body=body, headers=headers)
    try:
        payload = json.loads(data.decode("utf-8"))
    except Exception:
        payload = {"raw": data.decode("utf-8", "replace")[:500]}
    return status, payload


def wait_task(task_id, timeout=180):
    deadline = time.time() + timeout
    while time.time() < deadline:
        status, payload = api("GET", "/api/state")
        assert status == 200, payload
        for task in payload["tasks"]:
            if task["id"] == task_id and task["status"] in {
                "completed", "failed", "stopped", "paused_quota", "waiting_muse"
            }:
                return task, payload
        time.sleep(1)
    raise AssertionError(f"task {task_id} timed out")


def create_task(prompt, agent, simulate=False, acceptance=""):
    status, payload = api(
        "POST",
        "/api/tasks",
        {
            "prompt": prompt,
            "acceptance": acceptance,
            "agent": agent,
            "manual_confirmed": True,
            "simulate_quota_test": simulate,
        },
    )
    assert status == 201, payload
    return payload["task"]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--real", action="store_true", help="run one tiny Claude and one tiny Codex task")
    args = parser.parse_args()
    results = {}

    status, _ = api("GET", "/api/state", auth=False)
    results["unauthenticated_state_status"] = status
    assert status == 401

    status, headers, _ = request("GET", f"/?token={TOKEN}")
    results["token_bootstrap_status"] = status
    assert status == 303
    cookie = headers.get("Set-Cookie", "").split(";")[0]
    assert cookie
    status, _, body = request("GET", "/", headers={"Cookie": cookie})
    results["home_status"] = status
    results["home_has_pixel_office"] = b"Pixel Office" in body
    assert status == 200 and results["home_has_pixel_office"]

    status, _ = api(
        "POST", "/api/tasks",
        {"prompt": "x", "agent": "claude", "manual_confirmed": True},
        origin="http://evil.example",
    )
    results["cross_origin_status"] = status
    assert status == 403

    status, _ = api(
        "POST", "/api/tasks",
        {"prompt": "x", "agent": "claude", "manual_confirmed": True},
        csrf=False,
    )
    results["missing_csrf_status"] = status
    assert status == 403

    simulated = create_task("TEST simulated quota relay", "auto", simulate=True)
    done, _ = wait_task(simulated["id"], timeout=30)
    results["simulated_relay"] = {
        "status": done["status"], "switch_count": done["switch_count"],
        "switched_from": done["switched_from"], "agent": done["agent"],
        "exit_code": done["exit_code"], "result": done["result"],
    }
    assert done["status"] == "completed" and done["switch_count"] == 1

    status, payload = api("POST", f"/api/tasks/{simulated['id']}/continue", {"manual_confirmed": True})
    assert status == 200, payload
    continued, _ = wait_task(simulated["id"], timeout=30)
    results["simulated_continue"] = {
        "status": continued["status"], "run_count": continued["run_count"],
        "switch_count": continued["switch_count"],
    }
    assert continued["status"] == "completed"

    muse_task = create_task("Bridge test: confirm a Muse task can be claimed and completed", "muse")
    waiting, _ = wait_task(muse_task["id"], timeout=10)
    assert waiting["status"] == "waiting_muse"
    for bridge_args in (
        ["claim", muse_task["id"]],
        ["complete", muse_task["id"], "--result", "Muse bridge test completed through the shared state file."],
    ):
        completed = subprocess.run(
            [sys.executable, str(ROOT / "muse_bridge.py"), *bridge_args],
            cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, timeout=15, check=False,
        )
        assert completed.returncode == 0, completed.stderr
    muse_done, _ = wait_task(muse_task["id"], timeout=10)
    results["muse_bridge"] = {"status": muse_done["status"], "result": muse_done["result"]}
    assert muse_done["status"] == "completed"

    stop_task = create_task("Bridge stop test", "muse")
    status, payload = api("POST", f"/api/tasks/{stop_task['id']}/stop", {})
    assert status == 200, payload
    results["muse_stop_status"] = payload["task"]["status"]
    assert payload["task"]["status"] == "stopped"

    status, payload = api("POST", "/api/quota/codex/refresh", {})
    results["codex_quota_refresh_status"] = status
    if status == 200:
        quota = payload["quota"]
        results["codex_quota"] = {
            "source": quota.get("source"),
            "used_percent": quota.get("used_percent"),
            "remaining_percent": quota.get("remaining_percent"),
            "resets_at": quota.get("resets_at"),
            "windows": quota.get("windows"),
            "reset_credits_available": quota.get("reset_credits_available"),
        }
    else:
        results["codex_quota_error"] = payload.get("error")

    if args.real:
        claude_task = create_task(
            "Reply with PIXEL_CLAUDE_OK and one sentence confirming you completed this small real task.",
            "claude",
            acceptance="Result contains PIXEL_CLAUDE_OK",
        )
        claude_done, state = wait_task(claude_task["id"], timeout=180)
        results["real_claude"] = {
            "status": claude_done["status"], "exit_code": claude_done["exit_code"],
            "result": claude_done["result"][:500], "error": claude_done["error"][:500],
            "workspace": claude_done["workspace"],
            "claude_quota": state["quota"].get("claude"),
        }

        codex_task = create_task(
            "Create codex_ok.txt in the current isolated workspace with content PIXEL_CODEX_OK, run a simple local check, and include PIXEL_CODEX_OK in your final reply.",
            "codex",
            acceptance="codex_ok.txt contains PIXEL_CODEX_OK and the final reply contains PIXEL_CODEX_OK",
        )
        codex_done, _ = wait_task(codex_task["id"], timeout=180)
        workspace = ROOT / codex_done["workspace"]
        codex_file = workspace / "codex_ok.txt"
        results["real_codex"] = {
            "status": codex_done["status"], "exit_code": codex_done["exit_code"],
            "result": codex_done["result"][:800], "error": codex_done["error"][:800],
            "workspace": codex_done["workspace"],
            "codex_ok_exists": codex_file.is_file(),
            "codex_ok_content": codex_file.read_text(encoding="utf-8")[:200] if codex_file.is_file() else None,
            "files": sorted(p.name for p in workspace.iterdir() if p.name != ".git"),
        }

    print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
