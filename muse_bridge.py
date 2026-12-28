#!/usr/bin/env python3
"""Safe Muse bridge CLI for Pixel Office shared task state.

This does not activate Muse from inside the console. It is the interface
Muse uses over the already-authorized SSH connection to read/write the
shared task state, claim Muse tasks, and report real results.
"""
from __future__ import annotations

import argparse
import copy
import json
import uuid
from datetime import datetime, timezone
import os
import sys
from pathlib import Path

from app import TaskManager, add_event, clamp_percent, find_task, now_iso, state_view


def project_root() -> Path:
    return Path(os.environ.get("PIXEL_OFFICE_ROOT") or Path(__file__).resolve().parent).resolve()


def print_json(payload) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


# --- Space <-> local board sync (option C) ---
SPACE_STATUS_MAP = {"pending": "queued", "running": "running",
                    "waiting_approval": "waiting_approval", "completed": "completed",
                    "failed": "failed", "cancelled": "stopped"}
LOCAL_ACTIVE = {"queued", "running", "waiting_muse", "waiting_approval", "paused_quota"}
TERMINAL = {"completed", "failed", "stopped"}
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _parse_iso(v):
    if not v:
        return None
    try:
        dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def _merge_events(existing, incoming):
    merged = list(existing or [])
    seen = {(e.get("at"), e.get("message")) for e in merged if isinstance(e, dict)}
    added = 0
    for ev in incoming or []:
        if not isinstance(ev, dict):
            continue
        msg = str(ev.get("message") or "")
        at = ev.get("at") or ev.get("createdAt") or ev.get("created_at")
        if not msg or (at, msg) in seen:
            continue
        seen.add((at, msg)); merged.append({"at": at, "message": msg}); added += 1
    if added:
        merged.sort(key=lambda e: _parse_iso(e.get("at")) or _EPOCH)
    return merged, added


def sync_export(manager, recent=20):
    state = manager.store.read()
    tasks = state.get("tasks", [])
    local = [t for t in tasks if t.get("origin") != "space"]
    key = lambda t: _parse_iso(t.get("updated_at")) or _EPOCH
    active = sorted([t for t in local if t.get("status") in LOCAL_ACTIVE], key=key, reverse=True)
    rest = sorted([t for t in local if t.get("status") not in LOCAL_ACTIVE], key=key, reverse=True)
    exported = active + rest[:max(0, int(recent))]
    def view(t):
        return {"origin": "local", "origin_id": t.get("origin_id") or f"local:{t['id']}", "id": t["id"],
                "prompt": t.get("prompt", ""), "acceptance": t.get("acceptance", ""),
                "agent": t.get("agent"), "requested_agent": t.get("requested_agent"),
                "status": t.get("status"), "created_at": t.get("created_at"),
                "updated_at": t.get("updated_at"), "started_at": t.get("started_at"),
                "finished_at": t.get("finished_at"), "result": (t.get("result") or "")[:60000],
                "error": (t.get("error") or "")[:60000], "exit_code": t.get("exit_code"),
                "switch_count": t.get("switch_count", 0), "switched_from": t.get("switched_from"),
                "simulate_quota_test": bool(t.get("simulate_quota_test")),
                "summary": t.get("summary", ""), "events": t.get("events", [])}
    mirrors = [{"origin_id": t.get("origin_id"), "status": t.get("status"),
                "updated_at": t.get("updated_at"), "space_updated_at": t.get("space_updated_at"),
                "result": (t.get("result") or "")[:60000], "summary": t.get("summary", ""),
                "events": t.get("events", [])} for t in tasks if t.get("origin") == "space"]
    return {"exported_at": now_iso(), "cap": "active + recent %d" % int(recent),
            "tasks": [view(t) for t in exported], "space_mirrors": mirrors,
            "counts": {"active": len(active), "recent": len(exported) - len(active),
                       "space_mirrors": len(mirrors), "local_total": len(local)}}


def sync_import(manager, payload):
    items = payload if isinstance(payload, list) else (payload.get("tasks") or [])
    counts = {"received": len(items), "created": 0, "updated": 0, "unchanged": 0, "skipped": 0}
    def mutate(state):
        now = now_iso()
        index = {t.get("origin_id"): t for t in state.get("tasks", []) if t.get("origin") == "space"}
        for item in items:
            if not isinstance(item, dict) or item.get("id") is None:
                counts["skipped"] += 1; continue
            if item.get("origin") == "local" or str(item.get("originId") or item.get("origin_id") or "").startswith("local:"):
                counts["skipped"] += 1; continue
            origin_id = item.get("originId") or item.get("origin_id") or f"space:{item['id']}"
            status = SPACE_STATUS_MAP.get(str(item.get("status") or "pending"), "waiting_approval")
            incoming_dt = _parse_iso(item.get("updatedAt") or item.get("updated_at"))
            events_in = item.get("events") or []
            existing = index.get(origin_id)
            if existing is None:
                task = {"id": uuid.uuid4().hex, "prompt": str(item.get("prompt") or item.get("title") or ""),
                        "acceptance": item.get("acceptance") or "", "requested_agent": "muse",
                        "agent": "muse", "status": status,
                        "created_at": item.get("createdAt") or now, "updated_at": item.get("updatedAt") or now,
                        "started_at": None, "finished_at": item.get("finishedAt"),
                        "exit_code": 0 if status == "completed" else None,
                        "result": str(item.get("result") or "")[:60000], "error": "",
                        "error_category": None, "events": [], "switch_count": 0, "switched_from": None,
                        "simulate_quota_test": False, "workspace": "space-mirror", "attachments": [],
                        "run_count": 0, "git_init_exit": None, "origin": "space",
                        "origin_id": origin_id, "synced_at": now,
                        "space_updated_at": item.get("updatedAt") or item.get("updated_at"), "summary": str(item.get("summary") or "")}
                add_event(task, "Synced from qiao-office Space (mirror only, not executed locally).")
                task["events"], _ = _merge_events(task["events"], events_in)
                state["tasks"].append(task); index[origin_id] = task; counts["created"] += 1
                continue
            changed = False
            merged, added = _merge_events(existing.get("events"), events_in)
            if added:
                existing["events"] = merged; changed = True
            current_dt = _parse_iso(existing.get("space_updated_at") or existing.get("updated_at"))
            if incoming_dt and (current_dt is None or incoming_dt > current_dt):
                existing["status"] = status
                existing["result"] = str(item.get("result") or "")[:60000]
                existing["summary"] = str(item.get("summary") or "")
                existing["prompt"] = str(item.get("prompt") or existing.get("prompt") or "")
                existing["acceptance"] = item.get("acceptance") or ""
                existing["exit_code"] = 0 if status == "completed" else (1 if status == "failed" else None)
                existing["finished_at"] = item.get("finishedAt")
                existing["space_updated_at"] = item.get("updatedAt") or item.get("updated_at")
                existing["updated_at"] = item.get("updatedAt") or item.get("updated_at") or now
                changed = True
            if existing.get("status") == "waiting_muse":
                existing["status"] = "waiting_approval"; changed = True
            if changed:
                existing["synced_at"] = now; counts["updated"] += 1
            else:
                counts["unchanged"] += 1
        counts["total_space_mirrors"] = len(index)
    manager.store.update(mutate)
    return counts


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Pixel Office Muse bridge")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list", help="List tasks and quota state")
    se = sub.add_parser("sync-export", help="Export local tasks for Space sync")
    se.add_argument("--recent", type=int, default=20)
    sub.add_parser("sync-import", help="Import Space tasks JSON from stdin as mirrors")
    show = sub.add_parser("show", help="Show one task")
    show.add_argument("task_id")

    submit = sub.add_parser("submit", help="Submit a Muse task to the waiting queue")
    submit.add_argument("prompt")
    submit.add_argument("--acceptance", default="")

    claim = sub.add_parser("claim", help="Claim a waiting Muse task")
    claim.add_argument("task_id")

    complete = sub.add_parser("complete", help="Complete a claimed Muse task")
    complete.add_argument("task_id")
    complete.add_argument("--result", required=True)

    fail = sub.add_parser("fail", help="Fail a claimed Muse task")
    fail.add_argument("task_id")
    fail.add_argument("--error", required=True)

    quota = sub.add_parser("quota", help="Record Muse subscription usage read by Muse")
    quota.add_argument("--used", type=float, required=True)
    quota.add_argument("--resets-at", required=True)
    quota.add_argument("--extra-used", type=float)
    quota.add_argument("--extra-note", default="")

    args = parser.parse_args(argv)
    manager = TaskManager(project_root())

    if args.command == "quota":
        used = clamp_percent(args.used)
        extra_used = clamp_percent(args.extra_used) if args.extra_used is not None else None
        if used is None or (args.extra_used is not None and extra_used is None):
            print("used percent must be from 0 to 100", file=sys.stderr)
            return 1
        windows = [{
            "label": "weekly",
            "used_percent": used,
            "remaining_percent": round(100.0 - used, 2),
            "window_minutes": 10080,
            "resets_at": args.resets_at,
        }]
        if extra_used is not None:
            windows.append({
                "label": "extra_tokens",
                "used_percent": extra_used,
                "remaining_percent": round(100.0 - extra_used, 2),
                "window_minutes": None,
                "resets_at": None,
            })
        payload = {
            "source": "muse-subscription",
            "used_percent": used,
            "remaining_percent": round(100.0 - used, 2),
            "resets_at": args.resets_at,
            "windows": windows,
            "updated_at": now_iso(),
            "note": ("Muse subscription usage read by Muse. " + str(args.extra_note)[:300]).strip(),
            "status": "allowed" if used < 100 else "rate_limited",
        }
        def set_quota(state):
            state["quota"]["muse"] = payload
            return payload
        print_json(manager.store.update(set_quota))
        return 0

    if args.command == "sync-export":
        print_json(sync_export(manager, recent=args.recent))
        return 0
    if args.command == "sync-import":
        raw = sys.stdin.read()
        try:
            payload = json.loads(raw) if raw.strip() else {"tasks": []}
        except json.JSONDecodeError as exc:
            print(f"invalid JSON on stdin: {exc}", file=sys.stderr)
            return 2
        print_json({"ok": True, **sync_import(manager, payload)})
        return 0
    if args.command == "list":
        print_json(state_view(manager))
        return 0
    if args.command == "show":
        task = manager.get_task(args.task_id)
        if task is None:
            print("task not found", file=sys.stderr)
            return 1
        print_json(task)
        return 0
    if args.command == "submit":
        task = manager.create_task(
            {
                "prompt": args.prompt,
                "acceptance": args.acceptance,
                "agent": "muse",
                "manual_confirmed": True,
                "simulate_quota_test": False,
            },
            start=False,
        )
        print_json(task)
        return 0

    def transition(state):
        task = find_task(state, args.task_id)
        if task is None:
            return None
        if task.get("origin") == "space":
            raise ValueError("Synced Space mirror tasks cannot be executed locally")
        if args.command == "claim":
            if task.get("origin") == "space":
                raise ValueError("Synced Space mirror tasks cannot be executed locally")
            if task["agent"] != "muse" or task["status"] != "waiting_muse":
                raise ValueError("only a waiting_muse Muse task can be claimed")
            task["status"] = "running"
            task["started_at"] = task.get("started_at") or now_iso()
            task["run_count"] = int(task.get("run_count") or 0) + 1
            add_event(task, "Muse claimed the task through the local bridge CLI (expected to be called by Muse over authorized SSH).")
        elif args.command == "complete":
            if task["agent"] != "muse" or task["status"] != "running":
                raise ValueError("only a running Muse task can be completed")
            task["status"] = "completed"
            task["result"] = str(args.result)[:60_000]
            task["error"] = ""
            task["error_category"] = None
            task["exit_code"] = 0
            task["finished_at"] = now_iso()
            add_event(task, "Muse submitted a real result through the local bridge CLI (expected to be called by Muse over authorized SSH).")
        elif args.command == "fail":
            if task["agent"] != "muse" or task["status"] != "running":
                raise ValueError("only a running Muse task can be failed")
            task["status"] = "failed"
            task["error"] = str(args.error)[:60_000]
            task["exit_code"] = 1
            task["finished_at"] = now_iso()
            add_event(task, "Muse reported failure through the local bridge CLI (expected to be called by Muse over authorized SSH).")
        task["updated_at"] = now_iso()
        return task

    try:
        task = manager.store.update(transition)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if task is None:
        print("task not found", file=sys.stderr)
        return 1
    print_json(task)
    return 0


if __name__ == "__main__":
    sys.exit(main())
