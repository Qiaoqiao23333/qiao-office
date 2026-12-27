#!/usr/bin/env python3
"""Safe Muse bridge CLI for Pixel Office shared task state.

This does not activate Muse from inside the console. It is the interface
Muse uses over the already-authorized SSH connection to read/write the
shared task state, claim Muse tasks, and report real results.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from app import TaskManager, add_event, find_task, now_iso, state_view


def project_root() -> Path:
    return Path(os.environ.get("PIXEL_OFFICE_ROOT") or Path(__file__).resolve().parent).resolve()


def print_json(payload) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Pixel Office Muse bridge")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list", help="List tasks and quota state")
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

    args = parser.parse_args(argv)
    manager = TaskManager(project_root())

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
        if args.command == "claim":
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
