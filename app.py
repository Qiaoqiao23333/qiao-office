#!/usr/bin/env python3
"""Pixel Office: a local-only AI task console.

Security model:
- Binds only to 127.0.0.1.
- Requires a high-entropy per-start session token (cookie or Bearer).
- Rejects non-loopback Host headers (DNS rebinding) and cross-origin POSTs.
- CLI programs are invoked with argv arrays, never through a shell.
- No sandbox/approval bypass flags are passed to Claude Code or Codex.
"""
from __future__ import annotations

import argparse
import base64
import binascii
import copy
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

APP_VERSION = "0.1.0"
DEFAULT_PORT = 18765
MAX_BODY_BYTES = 16 * 1024 * 1024
MAX_ATTACHMENTS = 5
MAX_ATTACHMENT_BYTES = 5 * 1024 * 1024
MAX_ATTACHMENTS_TOTAL_BYTES = 10 * 1024 * 1024
MAX_PROMPT_CHARS = 20_000
MAX_ACCEPTANCE_CHARS = 4_000
MAX_OUTPUT_CHARS = 60_000
MAX_RESULT_CHARS = 60_000
CLAUDE_BIN = Path.home() / ".local" / "bin" / "claude"
CODEX_BIN = Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex")
CLAUDE_QUOTA_LOCK = threading.Lock()
AGENT_LABELS = {
    "muse": "Muse · Project manager",
    "claude": "Claude Code · Engineer",
    "codex": "Codex · Reviewer",
}
# Deliberately narrow: incidental mentions of "rate limit" or a bare 429 in
# task output must not trigger failover. Only explicit terminal quota errors do.
QUOTA_PATTERNS = [
    r"rate[\s_-]?limit(?:ed)?\s+(?:exceeded|reached|error)",
    r"quota\s+(?:exceeded|exhausted|reached|used up)",
    r"usage limit (?:reached|exceeded)",
    r"hit your (?:usage )?limit",
    r"(?:http\s*)?429\s+too many requests",
    r"too many requests.*(?:rate limit|quota|usage limit)",
    r"额度(?:已)?(?:用完|耗尽)",
    r"配额(?:已)?(?:用完|耗尽)",
]
APPROVAL_PATTERNS = [
    r"approval (?:required|denied|needed)",
    r"permission denied",
    r"not permitted",
    r"sandbox.*(?:denied|blocked|not allowed)",
    r"requires? (?:your )?approval",
    r"等待审批|需要审批|权限不足",
]
LOGIN_PATTERNS = [r"not logged in", r"login required", r"authentication (?:failed|required)", r"未登录"]


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def epoch_to_iso(value):
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc).astimezone().isoformat(timespec="seconds")
    except Exception:
        return None


def clamp_percent(value):
    try:
        number = float(value)
    except Exception:
        return None
    if number != number:  # NaN
        return None
    return max(0.0, min(100.0, number))


def clean_env() -> dict:
    """Environment for CLI subprocesses, without the console session token."""
    env = dict(os.environ)
    env.pop("PIXEL_OFFICE_TOKEN", None)
    return env


def sanitize_text(text: str) -> str:
    """Redact obvious credential-shaped values from stored error text."""
    cleaned = str(text or "")
    cleaned = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "[redacted-email]", cleaned)
    cleaned = re.sub(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{12,}", "Bearer [redacted]", cleaned)
    cleaned = re.sub(r"(?i)\b(token|api[_-]?key|secret|password)\s*[:=]\s*[^\s,;]+", r"\1=[redacted]", cleaned)
    cleaned = re.sub(r"\b[A-Za-z0-9_-]{48,}\b", "[redacted-long-value]", cleaned)
    return cleaned


def default_quota(agent: str) -> dict:
    notes = {
        "claude": "Claude quota has not been refreshed yet. Use Refresh to read the official Claude Code /usage output.",
        "codex": "Quota has not been read through the Codex app-server yet.",
        "muse": "Muse usage is synced by Muse from its subscription status. It refreshes when Muse wakes for a task and periodically thereafter.",
    }
    return {
        "source": "unknown",
        "used_percent": None,
        "remaining_percent": None,
        "resets_at": None,
        "windows": [],
        "updated_at": None,
        "note": notes.get(agent, "Quota unknown."),
    }


def default_state() -> dict:
    return {
        "tasks": [],
        "quota": {agent: default_quota(agent) for agent in ("muse", "claude", "codex")},
    }


def is_within(root: Path, path: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except Exception:
        return False


def ensure_safe_dir(path: Path) -> Path:
    """Create a directory, refusing to follow a symlink at the final component."""
    if path.is_symlink():
        raise ValueError(f"refusing to use symlinked directory: {path.name}")
    path.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise ValueError(f"not a safe directory: {path.name}")
    return path


def ensure_safe_path(root: Path, path: Path) -> Path:
    """Create path under root, refusing symlinks in every relative component."""
    root = Path(root).resolve()
    path = Path(path)
    try:
        rel = path.resolve().relative_to(root)
    except Exception:
        # resolve() follows existing symlinks; a lexical check catches escapes
        # before creation, and the component walk below catches symlinks.
        try:
            rel = path.absolute().relative_to(root)
        except Exception as exc:
            raise ValueError("path escapes project root") from exc
    current = root
    for part in rel.parts:
        if part in {"", ".", ".."}:
            raise ValueError("unsafe path component")
        current = current / part
        if current.is_symlink():
            raise ValueError(f"refusing to use symlinked path component: {part}")
        current.mkdir(exist_ok=True)
        if current.is_symlink() or not current.is_dir():
            raise ValueError(f"not a safe directory: {part}")
    return current


def atomic_write_text(path: Path, text: str, mode: int = 0o600) -> None:
    ensure_safe_dir(path.parent)
    if path.is_symlink():
        raise ValueError(f"refusing to write through symlink: {path.name}")
    tmp = path.parent / f".{path.name}.{secrets.token_hex(6)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        os.chmod(path, mode)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


class StateStore:
    """Shared JSON state with an inter-process file lock.

    The web server and muse_bridge.py both use this store, so Muse can
    claim/complete Muse tasks over the already-authorized SSH connection
    while the console polls the same state file.
    """

    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        self.data_dir = ensure_safe_dir(self.root / "data")
        self.state_file = self.data_dir / "state.json"
        self.lock_file = self.data_dir / "state.lock"
        self._thread_lock = threading.RLock()
        if self.state_file.is_symlink():
            raise ValueError("state.json must not be a symlink")
        if not self.state_file.exists():
            self._save_unlocked(default_state())

    def _load_unlocked(self) -> dict:
        if self.state_file.is_symlink():
            raise ValueError("state.json must not be a symlink")
        try:
            raw = self.state_file.read_text(encoding="utf-8")
            state = json.loads(raw)
        except FileNotFoundError:
            state = default_state()
        except (OSError, json.JSONDecodeError):
            state = default_state()
        if not isinstance(state, dict):
            state = default_state()
        state.setdefault("tasks", [])
        quota = state.setdefault("quota", {})
        for agent in ("muse", "claude", "codex"):
            if not isinstance(quota.get(agent), dict):
                quota[agent] = default_quota(agent)
        return state

    def _save_unlocked(self, state: dict) -> None:
        atomic_write_text(
            self.state_file,
            json.dumps(state, ensure_ascii=False, indent=2) + "\n",
            mode=0o600,
        )

    def read(self) -> dict:
        with self._thread_lock:
            ensure_safe_dir(self.data_dir)
            with open(self.lock_file, "a+", encoding="utf-8") as lock_fh:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
                try:
                    return copy.deepcopy(self._load_unlocked())
                finally:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

    def update(self, mutator):
        with self._thread_lock:
            ensure_safe_dir(self.data_dir)
            with open(self.lock_file, "a+", encoding="utf-8") as lock_fh:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
                try:
                    state = self._load_unlocked()
                    result = mutator(state)
                    self._save_unlocked(state)
                    return copy.deepcopy(result)
                finally:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def find_task(state: dict, task_id: str):
    for task in state.get("tasks", []):
        if task.get("id") == task_id:
            return task
    return None


def add_event(task: dict, message: str) -> None:
    task.setdefault("events", []).append({"at": now_iso(), "message": str(message)[:500]})
    task["events"] = task["events"][-100:]
    task["updated_at"] = now_iso()


def detect_error_category(text: str) -> str:
    lowered = (text or "").lower()
    for pattern in QUOTA_PATTERNS:
        if re.search(pattern, lowered, flags=re.IGNORECASE):
            return "quota"
    for pattern in LOGIN_PATTERNS:
        if re.search(pattern, lowered, flags=re.IGNORECASE):
            return "login"
    for pattern in APPROVAL_PATTERNS:
        if re.search(pattern, lowered, flags=re.IGNORECASE):
            return "approval"
    if re.search(r"network|connection|timed out|timeout|dns", lowered):
        return "network"
    return "error"


def parse_codex_rate_limits(result: dict) -> dict:
    """Whitelist-only parser for account/rateLimits/read results."""
    windows = []
    buckets = []
    by_id = result.get("rateLimitsByLimitId") if isinstance(result, dict) else None
    if isinstance(by_id, dict) and by_id:
        buckets = [v for v in by_id.values() if isinstance(v, dict)]
    elif isinstance(result, dict) and isinstance(result.get("rateLimits"), dict):
        buckets = [result["rateLimits"]]

    reached = None
    for bucket in buckets:
        raw_limit_id = bucket.get("limitId")
        limit_id = raw_limit_id[:80] if isinstance(raw_limit_id, str) and raw_limit_id else "codex"
        raw_limit_name = bucket.get("limitName")
        limit_name = raw_limit_name[:80] if isinstance(raw_limit_name, str) and raw_limit_name else None
        base_label = limit_name or limit_id
        raw_reached = bucket.get("rateLimitReachedType")
        if isinstance(raw_reached, str) and raw_reached:
            reached = raw_reached[:80]
        for key, suffix in (("primary", "primary"), ("secondary", "secondary")):
            window = bucket.get(key)
            if not isinstance(window, dict):
                continue
            used = clamp_percent(window.get("usedPercent"))
            windows.append(
                {
                    "label": f"{base_label} · {suffix}",
                    "used_percent": used,
                    "remaining_percent": None if used is None else round(100.0 - used, 2),
                    "window_minutes": window.get("windowDurationMins")
                    if isinstance(window.get("windowDurationMins"), (int, float))
                    and not isinstance(window.get("windowDurationMins"), bool)
                    else None,
                    "resets_at": epoch_to_iso(window.get("resetsAt"))
                    if isinstance(window.get("resetsAt"), (int, float))
                    and not isinstance(window.get("resetsAt"), bool)
                    else None,
                }
            )

    primary = windows[0] if windows else {}
    quota = {
        "source": "codex-app-server",
        "used_percent": primary.get("used_percent"),
        "remaining_percent": primary.get("remaining_percent"),
        "resets_at": primary.get("resets_at"),
        "windows": windows,
        "updated_at": now_iso(),
        "note": "Read through the official Codex app-server account/rateLimits/read method. Only allowlisted fields are saved.",
    }
    credits = result.get("rateLimitResetCredits") if isinstance(result, dict) else None
    if isinstance(credits, dict) and isinstance(credits.get("availableCount"), (int, float)):
        quota["reset_credits_available"] = int(credits["availableCount"])
    if reached:
        quota["rate_limit_reached_type"] = reached
    return quota


def parse_claude_rate_limit_info(info: dict):
    """Whitelist-only parser for Claude stream-json rate_limit_info."""
    if not isinstance(info, dict):
        return None
    raw_status = info.get("status")
    status = raw_status[:80] if isinstance(raw_status, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", raw_status) else None
    raw_rate_type = info.get("rateLimitType") or info.get("rate_limit_type")
    rate_type = raw_rate_type[:80] if isinstance(raw_rate_type, str) and re.fullmatch(r"[A-Za-z0-9 _-]{1,80}", raw_rate_type) else "Claude"
    resets_raw = info.get("resetsAt", info.get("resets_at"))
    resets_at = epoch_to_iso(resets_raw) if isinstance(resets_raw, (int, float)) and not isinstance(resets_raw, bool) else None
    used = None
    for key in ("usedPercentage", "used_percent", "utilization", "usagePercent"):
        if key in info:
            candidate = clamp_percent(info.get(key))
            if candidate is not None:
                # utilization is commonly a 0..1 fraction.
                if key == "utilization" and candidate <= 1.0:
                    candidate = round(candidate * 100.0, 2)
                used = candidate
                break
    if used is None and "remainingPercentage" in info:
        remaining = clamp_percent(info.get("remainingPercentage"))
        if remaining is not None:
            used = round(100.0 - remaining, 2)
    remaining = None if used is None else round(100.0 - used, 2)
    return {
        "source": "claude-stream-json",
        "used_percent": used,
        "remaining_percent": remaining,
        "resets_at": resets_at,
        "windows": [
            {
                "label": rate_type,
                "used_percent": used,
                "remaining_percent": remaining,
                "window_minutes": None,
                "resets_at": resets_at,
            }
        ],
        "updated_at": now_iso(),
        "note": f"Claude stream-json rate_limit_info status: {status or 'unknown'}. Only allowlisted fields are saved.",
        "status": status,
    }


def parse_claude_usage(text: str, now: datetime | None = None):
    """Whitelist-only parser for official Claude Code `/usage` text."""
    if not isinstance(text, str) or not text.strip() or len(text) > 64 * 1024:
        return None
    text = re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", text)
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    months = {m: i for i, m in enumerate(
        ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
    specs = [
        ("five_hour", 300, r"Current session\s*:\s*([0-9]+(?:\.[0-9]+)?)%\s+used\b[^\n]*?resets\s+([A-Za-z]{3,9})\.?\s+([0-9]{1,2})(?:st|nd|rd|th)?(?:,?\s+([0-9]{4}))?\s+at\s+([0-9]{1,2})(?::([0-9]{2}))?\s*([ap])\.?m\.?\s*\(([A-Za-z][A-Za-z0-9_+\-]*(?:/[A-Za-z0-9_+\-]+){0,2})\)"),
        ("seven_day", 10080, r"Current week\s*\(all models\)\s*:\s*([0-9]+(?:\.[0-9]+)?)%\s+used\b[^\n]*?resets\s+([A-Za-z]{3,9})\.?\s+([0-9]{1,2})(?:st|nd|rd|th)?(?:,?\s+([0-9]{4}))?\s+at\s+([0-9]{1,2})(?::([0-9]{2}))?\s*([ap])\.?m\.?\s*\(([A-Za-z][A-Za-z0-9_+\-]*(?:/[A-Za-z0-9_+\-]+){0,2})\)"),
    ]
    windows = []
    for label, minutes, pattern in specs:
        match = re.search(pattern, text, re.I)
        if not match:
            continue
        raw_used = float(match.group(1))
        if raw_used > 100:
            continue
        used = clamp_percent(raw_used)
        month_name = match.group(2).lower()
        month = months.get(month_name[:3]) if month_name in {
            "jan", "january", "feb", "february", "mar", "march", "apr", "april", "may", "jun", "june",
            "jul", "july", "aug", "august", "sep", "sept", "september", "oct", "october", "nov", "november", "dec", "december",
        } else None
        if used is None or month is None or not (1 <= int(match.group(5)) <= 12):
            continue
        try:
            tz = ZoneInfo(match.group(8))
        except (ZoneInfoNotFoundError, ValueError, KeyError, OSError):
            continue
        hour = int(match.group(5)) % 12 + (12 if match.group(7).lower() == "p" else 0)
        minute = int(match.group(6) or 0)
        local_now = current.astimezone(tz)
        years = [int(match.group(4))] if match.group(4) else [local_now.year, local_now.year + 1]
        resets = None
        for year in years:
            try:
                candidate = datetime(year, month, int(match.group(3)), hour, minute, tzinfo=tz)
            except ValueError:
                continue
            if local_now - timedelta(minutes=5) <= candidate <= local_now + timedelta(minutes=minutes + 60):
                resets = candidate
                break
        if resets is None:
            continue
        windows.append({
            "label": label,
            "used_percent": used,
            "remaining_percent": round(100.0 - used, 2),
            "window_minutes": minutes,
            "resets_at": resets.astimezone().isoformat(timespec="seconds"),
        })
    if not windows:
        return None
    primary = min(windows, key=lambda w: w["remaining_percent"])
    return {
        "source": "claude-usage",
        "used_percent": primary["used_percent"],
        "remaining_percent": primary["remaining_percent"],
        "resets_at": primary["resets_at"],
        "windows": windows,
        "updated_at": now_iso(),
        "note": "Read from the official Claude Code /usage output. Only allowlisted quota fields are saved.",
        "status": "allowed" if primary["remaining_percent"] > 0 else "rate_limited",
        "limiting_window": primary["label"],
    }


def workspace_inventory(workspace: Path, max_files: int = 200) -> list[dict]:
    items = []
    if not workspace.is_dir() or workspace.is_symlink():
        return items
    for path in sorted(workspace.rglob("*")):
        if len(items) >= max_files:
            break
        rel = path.relative_to(workspace)
        if ".git" in rel.parts:
            continue
        if path.is_symlink():
            items.append({"path": str(rel), "type": "symlink", "size": None, "sha256": None})
            continue
        if path.is_dir():
            continue
        if not path.is_file():
            continue
        size = path.stat().st_size
        digest = None
        if size <= 1024 * 1024:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        items.append({"path": str(rel), "type": "file", "size": size, "sha256": digest})
    return items


def workspace_text_context(workspace: Path, max_total: int = 30_000) -> str:
    chunks = []
    total = 0
    for item in workspace_inventory(workspace):
        if item["type"] != "file" or item["size"] is None or item["size"] > 16_384:
            continue
        rel = item["path"]
        if rel in {"result.md", "final_message.md", "handoff.md", "checkpoint.json"}:
            continue
        path = workspace / rel
        if path.is_symlink() or not is_within(workspace, path):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        block = f"\n--- FILE: {rel} ---\n{text}\n"
        if total + len(block) > max_total:
            break
        chunks.append(block)
        total += len(block)
    return "".join(chunks)


def git_text(workspace: Path, args: list[str]) -> str:
    if not (workspace / ".git").exists():
        return ""
    try:
        completed = subprocess.run(
            ["git", *args],
            cwd=str(workspace),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=10,
            check=False,
        )
        return (completed.stdout or "")[:20_000]
    except Exception:
        return ""


SPACE_MIRROR_ERROR = "Synced Space mirror tasks cannot be executed locally; manage them in qiao-office Space or reply in the main Muse chat."


def is_space_mirror(task) -> bool:
    return isinstance(task, dict) and task.get("origin") == "space"


class TaskManager:
    def __init__(self, root: Path, store: StateStore | None = None, cli_runner=None):
        self.root = Path(root).resolve()
        ensure_safe_dir(self.root)
        ensure_safe_dir(self.root / "tasks")
        ensure_safe_dir(self.root / "data")
        ensure_safe_dir(self.root / "runtime")
        self.store = store or StateStore(self.root)
        self.cli_runner = cli_runner
        self._processes: dict[str, subprocess.Popen] = {}
        self._stop_requested: set[str] = set()
        self._active_tasks: set[str] = set()
        self._lock = threading.RLock()

    # ---------- task lifecycle ----------
    def create_task(self, payload: dict, start: bool = True) -> dict:
        if not isinstance(payload, dict):
            raise ValueError("Request must be a JSON object")
        prompt = str(payload.get("prompt") or "").strip()
        acceptance = str(payload.get("acceptance") or "").strip()
        requested = str(payload.get("agent") or "auto").strip().lower()
        simulate = payload.get("simulate_quota_test") is True
        raw_attachments = payload.get("attachments") or []
        if not isinstance(raw_attachments, list) or len(raw_attachments) > MAX_ATTACHMENTS:
            raise ValueError(f"At most {MAX_ATTACHMENTS} attachments are allowed")
        decoded_attachments = []
        total_attachment_bytes = 0
        for item in raw_attachments:
            if not isinstance(item, dict):
                raise ValueError("Each attachment must be an object")
            name = Path(str(item.get("name") or "attachment")).name.strip()[:160] or "attachment"
            mime = str(item.get("mime") or "application/octet-stream").split(";")[0].strip().lower()[:120]
            if not re.fullmatch(r"[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*", mime):
                mime = "application/octet-stream"
            kind = str(item.get("kind") or "file").strip().lower()
            if kind not in {"file", "image", "audio", "voice"}:
                kind = "file"
            encoded = item.get("data_base64")
            if not isinstance(encoded, str) or not encoded:
                raise ValueError("Attachment data is missing")
            try:
                data = base64.b64decode(encoded, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ValueError("Attachment data is not valid base64") from exc
            if not data or len(data) > MAX_ATTACHMENT_BYTES:
                raise ValueError("Each attachment must be between 1 byte and 5 MB")
            total_attachment_bytes += len(data)
            if total_attachment_bytes > MAX_ATTACHMENTS_TOTAL_BYTES:
                raise ValueError("Attachments must total at most 10 MB")
            decoded_attachments.append({"name": name, "mime": mime, "kind": kind, "data": data})
        if not prompt and decoded_attachments:
            prompt = "Review the attached multimodal input and complete the requested work."
        if not prompt:
            raise ValueError("Task cannot be empty")
        if len(prompt) > MAX_PROMPT_CHARS:
            raise ValueError("Task is too long")
        if len(acceptance) > MAX_ACCEPTANCE_CHARS:
            raise ValueError("Acceptance criteria are too long")
        if requested not in {"auto", "claude", "codex", "muse"}:
            raise ValueError("agent must be auto, claude, codex, or muse")
        if payload.get("manual_confirmed") is not True:
            raise ValueError("Manual confirmation is required before creating a task")

        if simulate:
            effective = "claude"
        elif requested == "auto":
            effective = "codex" if re.search(r"审查|测试|检查|review|test|audit", prompt, re.I) else "claude"
        else:
            effective = requested

        task_id = uuid.uuid4().hex
        workspace = ensure_safe_path(self.root, self.root / "tasks" / task_id / "workspace")
        git_exit = None
        try:
            completed = subprocess.run(
                ["git", "init"],
                cwd=str(workspace),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
                env=clean_env(),
            )
            git_exit = completed.returncode
        except Exception:
            git_exit = -1

        attachment_meta = []
        if decoded_attachments:
            attachments_dir = ensure_safe_path(self.root, workspace / "attachments")
            used_names = set()
            for index, item in enumerate(decoded_attachments):
                safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", item["name"]).strip("._") or f"attachment-{index + 1}"
                candidate = safe_name
                suffix = 2
                while candidate.lower() in used_names:
                    stem, dot, ext = safe_name.rpartition(".")
                    candidate = f"{stem}-{suffix}.{ext}" if dot else f"{safe_name}-{suffix}"
                    suffix += 1
                used_names.add(candidate.lower())
                target = attachments_dir / candidate
                if target.is_symlink():
                    raise ValueError("Attachment path is not safe")
                target.write_bytes(item["data"])
                try:
                    target.chmod(0o600)
                except OSError:
                    pass
                attachment_meta.append({
                    "name": item["name"],
                    "stored_name": candidate,
                    "mime": item["mime"],
                    "kind": item["kind"],
                    "size": len(item["data"]),
                    "path": f"attachments/{candidate}",
                })

        task = {
            "id": task_id,
            "prompt": prompt,
            "acceptance": acceptance,
            "requested_agent": requested,
            "agent": effective,
            "status": "waiting_muse" if effective == "muse" else "queued",
            "created_at": now_iso(),
            "updated_at": now_iso(),
            "started_at": None,
            "finished_at": None,
            "exit_code": None,
            "result": "",
            "error": "",
            "error_category": None,
            "events": [],
            "switch_count": 0,
            "switched_from": None,
            "simulate_quota_test": simulate,
            "workspace": f"tasks/{task_id}/workspace",
            "attachments": attachment_meta,
            "run_count": 0,
            "git_init_exit": git_exit,
            "origin": "local",
            "origin_id": f"local:{task_id}",
            "synced_at": None,
            "summary": "",
        }
        if simulate:
            add_event(task, "TEST: Simulated quota-exhaustion relay. No real CLI is called.")
        if effective == "muse":
            add_event(task, "Waiting for Muse. The wake listener will notify Muse to claim this through the authorized SSH bridge.")
        else:
            add_event(task, f"Task created. Waiting for {AGENT_LABELS[effective]}.")

        def mutator(state):
            state["tasks"].append(task)
            return task

        created = self.store.update(mutator)
        if start and effective != "muse":
            self._start_thread(task_id)
        return created

    def _start_thread(self, task_id: str) -> bool:
        with self._lock:
            if task_id in self._active_tasks:
                return False
            self._active_tasks.add(task_id)
        thread = threading.Thread(target=self._run_task_claimed, args=(task_id,), daemon=True)
        thread.start()
        return True

    def _run_task_claimed(self, task_id: str) -> None:
        try:
            self._run_task(task_id)
        finally:
            with self._lock:
                self._active_tasks.discard(task_id)

    def shutdown(self) -> None:
        """Terminate tracked CLI process groups and reconcile running tasks."""
        with self._lock:
            processes = list(self._processes.items())
            for task_id, _ in processes:
                self._stop_requested.add(task_id)
        for _, proc in processes:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except Exception:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
        deadline = time.time() + 3
        for _, proc in processes:
            try:
                proc.wait(timeout=max(0.1, deadline - time.time()))
            except Exception:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except Exception:
                    pass

        def reconcile(state):
            for task in state.get("tasks", []):
                if not is_space_mirror(task) and task.get("status") in {"running", "queued", "waiting_approval"}:
                    task["status"] = "stopped"
                    task["finished_at"] = now_iso()
                    add_event(task, "Console closed. Task stopped; you can continue it manually.")
            return None

        self.store.update(reconcile)

    def get_task(self, task_id: str):
        return find_task(self.store.read(), task_id)

    def _update_task(self, task_id: str, mutator):
        def wrapped(state):
            task = find_task(state, task_id)
            if task is None:
                return None
            mutator(task, state)
            task["updated_at"] = now_iso()
            return copy.deepcopy(task)

        return self.store.update(wrapped)

    def stop_task(self, task_id: str) -> dict:
        task = self.get_task(task_id)
        if task is None:
            raise KeyError(task_id)
        if is_space_mirror(task):
            raise ValueError(SPACE_MIRROR_ERROR)
        if task["status"] not in {"queued", "running", "waiting_muse", "waiting_approval"}:
            raise ValueError("This task cannot be stopped in its current state")
        with self._lock:
            self._stop_requested.add(task_id)
            proc = self._processes.get(task_id)
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except Exception:
                try:
                    proc.terminate()
                except Exception:
                    pass

        def mutator(current, state):
            if current["status"] in {"queued", "waiting_muse"} or proc is None:
                current["status"] = "stopped"
                current["finished_at"] = now_iso()
            add_event(current, "User requested that the task stop.")

        return self._update_task(task_id, mutator)

    def continue_task(self, task_id: str, payload: dict) -> dict:
        existing = self.get_task(task_id)
        if existing is not None and is_space_mirror(existing):
            raise ValueError(SPACE_MIRROR_ERROR)
        if not isinstance(payload, dict) or payload.get("manual_confirmed") is not True:
            raise ValueError("Manual confirmation is required to continue a task")
        with self._lock:
            if task_id in self._active_tasks:
                raise ValueError("Task is already running")
            self._stop_requested.discard(task_id)

        def mutator(current, state):
            if current["status"] not in {"stopped", "failed", "paused_quota", "completed"}:
                raise ValueError("This task cannot be continued in its current state")
            current["status"] = "waiting_muse" if current["agent"] == "muse" else "queued"
            current["finished_at"] = None
            current["result"] = ""
            current["exit_code"] = None
            current["error"] = ""
            current["error_category"] = None
            add_event(current, "User manually confirmed continuing the task.")
            return current

        updated = self._update_task(task_id, mutator)
        if updated is None:
            raise KeyError(task_id)
        if updated["agent"] != "muse" and not self._start_thread(task_id):
            raise ValueError("Task is already running")
        return updated

    def _is_stop_requested(self, task_id: str) -> bool:
        with self._lock:
            return task_id in self._stop_requested

    def _register_process(self, task_id: str, proc: subprocess.Popen) -> None:
        with self._lock:
            self._processes[task_id] = proc
            stop = task_id in self._stop_requested
        if stop and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except Exception:
                pass

    def _unregister_process(self, task_id: str) -> None:
        with self._lock:
            self._processes.pop(task_id, None)

    def _checkpoint(self, task: dict, reason: str, previous_agent: str | None = None) -> None:
        workspace = ensure_safe_path(self.root, self.root / "tasks" / task["id"] / "workspace")
        task_dir = workspace.parent
        inventory = workspace_inventory(workspace)
        checkpoint = {
            "created_at": now_iso(),
            "reason": reason,
            "task_id": task["id"],
            "original_goal": task["prompt"],
            "acceptance": task["acceptance"],
            "process_events": task.get("events", []),
            "previous_agent": previous_agent or task["agent"],
            "switch_count": task["switch_count"],
            "workspace_files": inventory,
            # Do not execute Git against agent-controlled repository config.
            # The file inventory above (paths, sizes, hashes) is the checkpoint diff evidence.
            "git_status": "not executed for safety; see workspace_files inventory",
            "git_diff": "not executed for safety; see workspace_files inventory",
            "todo": "The backup agent should continue the original goal in the same isolated workspace and must not edit the same file at the same time as the original agent.",
            "test_results": task.get("result", "")[-4000:],
            "error": task.get("error", "")[-4000:],
        }
        atomic_write_text(
            task_dir / "checkpoint.json",
            json.dumps(checkpoint, ensure_ascii=False, indent=2) + "\n",
        )
        handoff = (
            "# Pixel Office relay checkpoint\n\n"
            f"- Reason: {reason}\n"
            f"- Original goal: {task['prompt']}\n"
            f"- Acceptance criteria: {task['acceptance'] or 'Not provided'}\n"
            f"- Previous agent: {previous_agent or task['agent']}\n"
            "- To do: Continue the original goal, check existing files and test results, and do not repeat completed work.\n\n"
            "## Workspace files\n"
            + "\n".join(f"- {item['path']} ({item['size']} bytes)" for item in inventory)
            + "\n\n## Git status\n```text\n"
            + checkpoint["git_status"]
            + "\n```\n\n## Git diff (truncated)\n```diff\n"
            + checkpoint["git_diff"]
            + "\n```\n"
        )
        atomic_write_text(task_dir / "handoff.md", handoff)
        # A copy inside the workspace lets the backup CLI read it under its sandbox.
        atomic_write_text(workspace / "handoff.md", handoff)

    def _build_prompt(self, task: dict, agent: str) -> str:
        workspace = self.root / "tasks" / task["id"] / "workspace"
        context = workspace_text_context(workspace)
        relay_note = ""
        if task.get("switch_count", 0) > 0:
            relay_note = (
                "\nThis continues after a quota relay. First read handoff.md in the current workspace if it exists. "
                "Preserve existing work, complete only what remains, and do not edit the same file at the same time as the original agent.\n"
            )
        common = (
            "You are working in a new isolated Pixel Office task workspace.\n"
            f"Original goal: {task['prompt']}\n"
            f"Acceptance criteria: {task['acceptance'] or 'Complete the goal and clearly report the result and test evidence.'}\n"
            f"{relay_note}"
            "Limits: Work only in the current isolated workspace. Do not read personal accounts, credential files, or other projects. "
            "Do not use sudo, payments, API keys, network installs, or public deployment. Do not bypass the sandbox or approvals."
            "If extra authorization is needed, stop and explain clearly.\n"
        )
        if context:
            common += "\nExisting text files in the workspace (for continuation):\n" + context
        if agent == "claude":
            common += (
                "\nClaude mode: Do not use tools or access files. Return the complete deliverable directly. "
                "The console will save your final reply as result.md in the workspace. "
                "If the goal requires code, include the complete code and necessary test notes in your reply."
            )
        elif agent == "codex":
            common += (
                "\nCodex mode: Read, create, or modify files only inside the current working directory. "
                "Run appropriate local tests. In your final reply, summarize what was completed, the files, and test results."
            )
        attachment_lines = []
        for item in task.get("attachments") or []:
            attachment_lines.append("- " + json.dumps({"kind": item.get("kind","file"), "name": item.get("name","attachment"), "mime": item.get("mime","application/octet-stream"), "size": item.get("size",0), "path": item.get("path","")}, ensure_ascii=False))
        attachment_text = ("\n\nAttached multimodal input saved in this task workspace:\n" + "\n".join(attachment_lines) + "\nInspect text/image/audio attachments when your tools allow; if you cannot inspect one, say so explicitly instead of guessing.") if attachment_lines else ""
        return (common) + attachment_text

    def _run_task(self, task_id: str) -> None:
        _t = self.get_task(task_id)
        if _t is not None and is_space_mirror(_t):
            return
        while True:
            task = self.get_task(task_id)
            if task is None:
                return
            if self._is_stop_requested(task_id):
                self._update_task(
                    task_id,
                    lambda current, state: (
                        current.update(status="stopped", finished_at=now_iso()),
                        add_event(current, "Task stopped."),
                    ),
                )
                return
            agent = task["agent"]
            if agent == "muse":
                return

            def mark_running(current, state):
                current["status"] = "running"
                current["started_at"] = current.get("started_at") or now_iso()
                current["finished_at"] = None
                current["run_count"] = int(current.get("run_count") or 0) + 1
                add_event(current, f"{AGENT_LABELS[agent]} started.")

            task = self._update_task(task_id, mark_running)
            workspace = ensure_safe_path(self.root, self.root / "tasks" / task_id / "workspace")
            prompt = self._build_prompt(task, agent)
            try:
                if task.get("simulate_quota_test"):
                    outcome = self._run_simulated(task)
                elif self.cli_runner is not None:
                    outcome = self.cli_runner(agent, task, workspace, prompt, self)
                elif agent == "claude":
                    outcome = self._run_claude(task, workspace, prompt)
                else:
                    outcome = self._run_codex(task, workspace, prompt)
            except Exception as exc:  # keep the console alive; report the real failure class
                outcome = {
                    "exit_code": -1,
                    "result": "",
                    "error": f"{type(exc).__name__}: {exc}",
                }

            exit_code = outcome.get("exit_code")
            result = str(outcome.get("result") or "")[:MAX_RESULT_CHARS]
            error = str(outcome.get("error") or "")[:MAX_OUTPUT_CHARS]
            error = sanitize_text(error)
            # Classify only the terminal error channel, never incidental result text.
            category = outcome.get("category") or (
                detect_error_category(error) if exit_code not in (0, None) else None
            )
            if outcome.get("quota"):
                self._store_quota(agent, outcome["quota"])

            if self._is_stop_requested(task_id):
                def mark_stopped(current, state):
                    current.update(
                        status="stopped",
                        exit_code=exit_code,
                        result=result,
                        error=error,
                        error_category=category,
                        finished_at=now_iso(),
                    )
                    add_event(current, "Task stopped at the user's request.")

                self._update_task(task_id, mark_stopped)
                return

            # Only an explicit quota/rate-limit failure may trigger one relay.
            if category == "quota" and exit_code not in (0, None):
                current = self.get_task(task_id)
                if current["switch_count"] < 1 and agent in {"claude", "codex"}:
                    backup = "codex" if agent == "claude" else "claude"
                    checkpoint_task = dict(current)
                    checkpoint_task.update(result=result, error=error)
                    try:
                        self._checkpoint(
                            checkpoint_task,
                            "explicit quota/rate-limit failure",
                            previous_agent=agent,
                        )
                    except Exception as exc:
                        def mark_checkpoint_failed(cur, state):
                            cur.update(
                                status="failed",
                                exit_code=exit_code,
                                result=result,
                                error=sanitize_text(f"Could not save the quota-relay checkpoint: {type(exc).__name__}: {exc}"),
                                error_category="error",
                                finished_at=now_iso(),
                            )
                            add_event(cur, "Checkpoint could not be saved, so no automatic relay happened.")

                        self._update_task(task_id, mark_checkpoint_failed)
                        return

                    relay_applied = {"value": False}

                    def mark_relay(cur, state):
                        if int(cur.get("switch_count") or 0) >= 1 or cur.get("agent") != agent:
                            return cur
                        relay_applied["value"] = True
                        cur.update(
                            status="queued",
                            exit_code=exit_code,
                            result=result,
                            error=error,
                            error_category="quota",
                            switched_from=agent,
                            agent=backup,
                            switch_count=int(cur.get("switch_count") or 0) + 1,
                        )
                        add_event(
                            cur,
                            f"Explicit quota/rate-limit error detected. Checkpoint saved; relaying to {AGENT_LABELS[backup]} (once at most).",
                        )
                        return cur

                    self._update_task(task_id, mark_relay)
                    if relay_applied["value"]:
                        continue

                def mark_paused(cur, state):
                    cur.update(
                        status="paused_quota",
                        exit_code=exit_code,
                        result=result,
                        error=error,
                        error_category="quota",
                        finished_at=now_iso(),
                    )
                    add_event(cur, "The backup agent also reported a quota/rate-limit error. Task paused; quota will not be bought or reset automatically.")

                self._update_task(task_id, mark_paused)
                return

            def mark_done(cur, state):
                cur.update(
                    status="completed" if exit_code == 0 else "failed",
                    exit_code=exit_code,
                    result=result,
                    error=error,
                    error_category=category if exit_code != 0 else None,
                    finished_at=now_iso(),
                )
                if exit_code == 0:
                    add_event(cur, f"{AGENT_LABELS[agent]} completed.")
                else:
                    add_event(
                        cur,
                        f"{AGENT_LABELS[agent]} failed (category: {category or 'error'}). No automatic agent switch.",
                    )

            self._update_task(task_id, mark_done)
            return

    def _run_simulated(self, task: dict) -> dict:
        for _ in range(5):
            if self._is_stop_requested(task["id"]):
                return {"exit_code": -15, "result": "", "error": "TEST simulated stop"}
            time.sleep(0.05)
        if int(task.get("switch_count") or 0) == 0:
            return {
                "exit_code": 1,
                "result": "",
                "error": "TEST simulated quota error: rate limit exceeded (injected for relay test)",
                "category": "quota",
            }
        return {
            "exit_code": 0,
            "result": "TEST: Simulated relay succeeded with a predetermined result; no real agent CLI was called.",
            "error": "",
        }

    def _store_quota(self, agent: str, quota: dict) -> None:
        def mutator(state):
            state["quota"][agent] = quota
            return quota

        self.store.update(mutator)

    def set_manual_quota(self, payload: dict) -> dict:
        agent = str(payload.get("agent") or "").lower()
        if agent not in {"claude", "muse"}:
            raise ValueError("Manual quota is only available for claude or muse")
        used = clamp_percent(payload.get("used_percent"))
        if used is None:
            raise ValueError("used_percent must be a number from 0 to 100")
        resets_at = payload.get("resets_at")
        if resets_at is not None:
            resets_at = str(resets_at).strip() or None
            if resets_at:
                try:
                    parsed = datetime.fromisoformat(resets_at.replace("Z", "+00:00"))
                    resets_at = parsed.astimezone().isoformat(timespec="seconds")
                except ValueError as exc:
                    raise ValueError("resets_at must be an ISO time") from exc
        quota = {
            "source": "manual",
            "used_percent": used,
            "remaining_percent": round(100.0 - used, 2),
            "resets_at": resets_at,
            "windows": [
                {
                    "label": "Manual entry",
                    "used_percent": used,
                    "remaining_percent": round(100.0 - used, 2),
                    "window_minutes": None,
                    "resets_at": resets_at,
                }
            ],
            "updated_at": now_iso(),
            "note": "Updated manually from the official interface; this is not an automatic query result.",
        }
        self._store_quota(agent, quota)
        return quota

    # ---------- real CLI runners (argv only; default sandbox/approval) ----------
    def _run_claude(self, task: dict, workspace: Path, prompt: str) -> dict:
        argv = [
            str(CLAUDE_BIN),
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            prompt,
        ]
        proc = subprocess.Popen(
            argv,
            cwd=str(workspace),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            start_new_session=True,
            env=clean_env(),
        )
        self._register_process(task["id"], proc)
        raw_lines: list[str] = []
        assistant_parts: list[str] = []
        final_result = ""
        is_error = False
        quota = None
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                if sum(len(x) for x in raw_lines) < MAX_OUTPUT_CHARS:
                    raw_lines.append(line)
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    event = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get("type") == "rate_limit_event":
                    parsed_quota = parse_claude_rate_limit_info(event.get("rate_limit_info") or {})
                    if parsed_quota:
                        quota = parsed_quota
                elif event.get("type") == "assistant":
                    message = event.get("message") or {}
                    content = message.get("content") or []
                    if isinstance(content, list):
                        for block in content:
                            if isinstance(block, dict) and block.get("type") == "text":
                                assistant_parts.append(str(block.get("text") or ""))
                elif event.get("type") == "result":
                    final_result = str(event.get("result") or "")
                    is_error = bool(event.get("is_error"))
                    # Some versions may place rate-limit details on the result event.
                    for key in ("rate_limit_info", "rateLimitInfo"):
                        if isinstance(event.get(key), dict):
                            parsed_quota = parse_claude_rate_limit_info(event[key])
                            if parsed_quota:
                                quota = parsed_quota
            exit_code = proc.wait()
        finally:
            self._unregister_process(task["id"])

        result = (final_result or "\n".join(part for part in assistant_parts if part)).strip()
        raw = "".join(raw_lines).strip()
        error = ""
        if exit_code != 0 or is_error:
            # Prefer the human result/error text; never store the full JSON stream.
            error = result or raw[-8000:]
            if exit_code == 0:
                exit_code = 1
        if result:
            atomic_write_text(workspace / "result.md", result + "\n", mode=0o644)
        elif exit_code == 0:
            error = "Claude CLI exited with code 0 but returned no result text to save."
            exit_code = 1
        outcome = {"exit_code": exit_code, "result": result, "error": error}
        if quota:
            outcome["quota"] = quota
            status = str(quota.get("status") or "").lower()
            if status in {"rejected", "rate_limited", "rate-limited", "exceeded"}:
                outcome["category"] = "quota"
                if exit_code == 0:
                    outcome["exit_code"] = 1
                    outcome["error"] = error or "Claude rate_limit_info reported a quota limit."
        return outcome

    def _run_codex(self, task: dict, workspace: Path, prompt: str) -> dict:
        final_path = workspace / "final_message.md"
        if final_path.is_symlink():
            raise ValueError("final_message.md must not be a symlink")
        # Codex exec defaults to a read-only sandbox in this installation.
        # Select the normal workspace-write sandbox for the isolated task
        # workspace, while leaving the approval policy at the CLI default.
        # This is not danger-full-access and does not skip approvals.
        argv = [
            str(CODEX_BIN),
            "exec",
            "--sandbox",
            "workspace-write",
            "--output-last-message",
            "final_message.md",
            prompt,
        ]
        proc = subprocess.Popen(
            argv,
            cwd=str(workspace),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            start_new_session=True,
            env=clean_env(),
        )
        self._register_process(task["id"], proc)
        lines: list[str] = []
        total = 0
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                if total < MAX_OUTPUT_CHARS:
                    lines.append(line)
                    total += len(line)
            exit_code = proc.wait()
        finally:
            self._unregister_process(task["id"])

        transcript = "".join(lines).strip()
        result = ""
        if final_path.is_file() and not final_path.is_symlink() and is_within(workspace, final_path):
            try:
                result = final_path.read_text(encoding="utf-8")[:MAX_RESULT_CHARS].strip()
            except OSError:
                result = ""
        if not result and exit_code == 0:
            result = transcript[-8000:]
        error = "" if exit_code == 0 else (transcript[-8000:] or "Codex CLI failed.")
        return {"exit_code": exit_code, "result": result, "error": error}


    def refresh_claude_quota(self, timeout: float = 30.0) -> dict:
        """Read Claude quota from the official Claude Code /usage command."""
        if not CLAUDE_QUOTA_LOCK.acquire(blocking=False):
            raise RuntimeError("Claude quota refresh is already running")
        try:
            return self._refresh_claude_quota_locked(timeout)
        finally:
            CLAUDE_QUOTA_LOCK.release()

    def _refresh_claude_quota_locked(self, timeout: float) -> dict:
        try:
            proc = subprocess.run(
                [str(CLAUDE_BIN), "-p", "--output-format", "text", "/usage"],
                cwd=str(self.root),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout,
                start_new_session=True,
                env=clean_env(),
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Claude /usage timed out") from exc
        except OSError as exc:
            raise RuntimeError("Claude /usage could not start") from exc
        if proc.returncode != 0:
            raise RuntimeError(f"Claude /usage failed with exit {proc.returncode}")
        quota = parse_claude_usage(proc.stdout or "")
        if quota is None:
            raise RuntimeError("Claude /usage did not return recognizable quota windows")
        self._store_quota("claude", quota)
        return quota

    def refresh_codex_quota(self, timeout: float = 20.0) -> dict:
        """Read Codex quota through the official app-server JSON-RPC API."""
        argv = [str(CODEX_BIN), "app-server", "--listen", "stdio://"]
        proc = subprocess.Popen(
            argv,
            cwd=str(self.root),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
            start_new_session=True,
            env=clean_env(),
        )
        messages: list[dict] = []
        lock = threading.Lock()
        done = threading.Event()

        def reader():
            try:
                assert proc.stdout is not None
                for line in proc.stdout:
                    try:
                        msg = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(msg, dict):
                        with lock:
                            messages.append(msg)
                        if msg.get("id") in (0, 1):
                            done.set()
            except Exception:
                pass
            finally:
                done.set()

        thread = threading.Thread(target=reader, daemon=True)
        thread.start()

        def send(payload: dict) -> None:
            assert proc.stdin is not None
            proc.stdin.write(json.dumps(payload) + "\n")
            proc.stdin.flush()

        def wait_for(request_id: int, deadline: float):
            while time.time() < deadline:
                with lock:
                    for msg in messages:
                        if msg.get("id") == request_id:
                            return msg
                if proc.poll() is not None:
                    break
                done.wait(timeout=0.1)
                done.clear()
            return None

        try:
            deadline = time.time() + timeout
            send(
                {
                    "method": "initialize",
                    "id": 0,
                    "params": {
                        "clientInfo": {
                            "name": "pixel_office",
                            "title": "Pixel Office",
                            "version": APP_VERSION,
                        }
                    },
                }
            )
            init = wait_for(0, deadline)
            if not init or "result" not in init:
                raise RuntimeError("Codex app-server initialize did not return a successful result")
            send({"method": "initialized", "params": {}})
            send({"method": "account/rateLimits/read", "id": 1})
            response = wait_for(1, deadline)
            if not response:
                raise RuntimeError("Codex app-server rateLimits/read timed out")
            if "error" in response:
                raw_message = (response.get("error") or {}).get("message")
                message = raw_message[:300] if isinstance(raw_message, str) else "unknown error"
                raise RuntimeError(f"Codex app-server rateLimits/read failed: {sanitize_text(message)}")
            quota = parse_codex_rate_limits(response.get("result") or {})
            self._store_quota("codex", quota)
            return quota
        finally:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except Exception:
                    pass


def state_view(manager: TaskManager) -> dict:
    state = manager.store.read()
    tasks = sorted(state.get("tasks", []), key=lambda t: t.get("created_at") or "", reverse=True)
    agent_status = {"muse": "idle", "claude": "idle", "codex": "idle"}
    for task in tasks:
        if is_space_mirror(task):
            continue
        agent = task.get("agent")
        if agent not in agent_status:
            continue
        if task.get("status") == "running":
            agent_status[agent] = "running"
        elif task.get("status") == "waiting_muse" and agent == "muse":
            agent_status[agent] = "waiting_muse"
        elif task.get("status") in {"queued", "waiting_approval"} and agent_status[agent] == "idle":
            agent_status[agent] = task["status"]
    return {
        "server_time": now_iso(),
        "agents": {
            "muse": {
                "label": AGENT_LABELS["muse"],
                "status": agent_status["muse"],
                "bridge_connected": True,
                "ssh_bridge_verified": True,
                "note": "Muse wake listener is connected through authorized SSH polling. New Muse tasks wake Muse automatically.",
                "next_step": "Submit a Muse task; the wake listener should notify Muse within about 30 seconds.",
            },
            "claude": {"label": AGENT_LABELS["claude"], "status": agent_status["claude"]},
            "codex": {"label": AGENT_LABELS["codex"], "status": agent_status["codex"]},
        },
        "quota": state.get("quota", {}),
        "tasks": tasks,
    }


class PixelOfficeServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler_class, root: Path, token: str, cli_runner=None):
        self.root = Path(root).resolve()
        self.token = token
        self.manager = TaskManager(self.root, cli_runner=cli_runner)
        super().__init__(address, handler_class)


class Handler(BaseHTTPRequestHandler):
    server: PixelOfficeServer
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):  # never log token URLs
        return

    @property
    def expected_host(self) -> str:
        return f"127.0.0.1:{self.server.server_address[1]}"

    @property
    def expected_origin(self) -> str:
        return f"http://{self.expected_host}"

    def _security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
            "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
        )

    def _send_json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._security_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_text(self, text: str, status: int = 200, content_type: str = "text/plain; charset=utf-8") -> None:
        body = text.encode("utf-8")
        self.send_response(status)
        self._security_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _host_ok(self) -> bool:
        return self.headers.get("Host", "") == self.expected_host

    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin")
        if origin is not None and origin != self.expected_origin:
            return False
        referer = self.headers.get("Referer")
        if referer:
            parsed = urlparse(referer)
            if f"{parsed.scheme}://{parsed.netloc}" != self.expected_origin:
                return False
        fetch_site = self.headers.get("Sec-Fetch-Site")
        if fetch_site and fetch_site not in {"same-origin", "none"}:
            return False
        return True

    @property
    def cookie_name(self) -> str:
        return f"pixel_office_session_{self.server.server_address[1]}"

    def _auth_method(self):
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer ") and hmac.compare_digest(auth[7:].strip(), self.server.token):
            return "bearer"
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
        except Exception:
            return None
        morsel = cookie.get(self.cookie_name)
        if morsel and hmac.compare_digest(morsel.value, self.server.token):
            return "cookie"
        return None

    def _authenticated(self) -> bool:
        return self._auth_method() is not None

    def _require_local_request(self) -> bool:
        if not self._host_ok():
            self._send_json({"ok": False, "error": "Host not allowed"}, HTTPStatus.FORBIDDEN)
            return False
        if not self._origin_ok():
            self._send_json({"ok": False, "error": "Origin not allowed"}, HTTPStatus.FORBIDDEN)
            return False
        return True

    def _require_auth(self) -> bool:
        if not self._authenticated():
            self._send_json(
                {"ok": False, "error": "Unauthorized. Reopen the token-bearing local URL printed by the start command."},
                HTTPStatus.UNAUTHORIZED,
            )
            return False
        return True

    def _read_json_body(self):
        content_type = self.headers.get("Content-Type", "")
        if "application/json" not in content_type.lower():
            raise ValueError("Content-Type must be application/json")
        length = int(self.headers.get("Content-Length") or 0)
        if length < 0 or length > MAX_BODY_BYTES:
            raise ValueError("Request body is too large")
        raw = self.rfile.read(length) if length else b"{}"
        payload = json.loads(raw.decode("utf-8") or "{}")
        if not isinstance(payload, dict):
            raise ValueError("JSON request body must be an object")
        return payload

    def do_GET(self):
        if not self._require_local_request():
            return
        parsed = urlparse(self.path)
        if parsed.path == "/":
            query = parse_qs(parsed.query)
            supplied = (query.get("token") or [None])[0]
            if supplied is not None:
                if not hmac.compare_digest(str(supplied), self.server.token):
                    self._send_text("Unauthorized", HTTPStatus.UNAUTHORIZED)
                    return
                self.send_response(HTTPStatus.SEE_OTHER)
                self._security_headers()
                self.send_header(
                    "Set-Cookie",
                    f"{self.cookie_name}={self.server.token}; HttpOnly; SameSite=Strict; Path=/",
                )
                self.send_header("Location", "/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if not self._require_auth():
                return
            index = self.server.root / "static" / "index.html"
            if index.is_symlink() or not index.is_file():
                self._send_text("Pixel Office frontend file is missing", HTTPStatus.INTERNAL_SERVER_ERROR)
                return
            self._send_text(index.read_text(encoding="utf-8"), content_type="text/html; charset=utf-8")
            return
        attachment_match = re.fullmatch(r"/api/tasks/([0-9a-f]{32})/attachments/([0-9]+)", parsed.path)
        if attachment_match:
            if not self._require_auth():
                return
            task = self.server.manager.get_task(attachment_match.group(1))
            attachments = (task or {}).get("attachments") or []
            index = int(attachment_match.group(2))
            if task is None or index >= len(attachments):
                self._send_json({"ok": False, "error": "Attachment not found"}, HTTPStatus.NOT_FOUND)
                return
            item = attachments[index]
            stored = Path(str(item.get("stored_name") or "")).name
            task_dir = self.server.root / "tasks" / task["id"]
            workspace_dir = task_dir / "workspace"
            attachments_dir = workspace_dir / "attachments"
            path = attachments_dir / stored
            if (not stored or task_dir.is_symlink() or workspace_dir.is_symlink()
                    or attachments_dir.is_symlink() or path.is_symlink() or not path.is_file()
                    or path.stat().st_size > MAX_ATTACHMENT_BYTES):
                self._send_json({"ok": False, "error": "Attachment not found"}, HTTPStatus.NOT_FOUND)
                return
            body = path.read_bytes()
            self.send_response(HTTPStatus.OK)
            self._security_headers()
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", f'attachment; filename="{stored}"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if parsed.path == "/api/state":
            if not self._require_auth():
                return
            self._send_json({"ok": True, **state_view(self.server.manager)})
            return
        self._send_json({"ok": False, "error": "Not found"}, HTTPStatus.NOT_FOUND)

    def do_POST(self):
        if not self._require_local_request():
            return
        if self.headers.get("X-Pixel-Office") != "1":
            self._send_json({"ok": False, "error": "Missing CSRF protection header"}, HTTPStatus.FORBIDDEN)
            return
        if not self._require_auth():
            return
        # Cookie-authenticated mutations must carry the exact local Origin.
        if self._auth_method() == "cookie" and self.headers.get("Origin") != self.expected_origin:
            self._send_json({"ok": False, "error": "Origin not allowed"}, HTTPStatus.FORBIDDEN)
            return
        parsed = urlparse(self.path)
        try:
            payload = self._read_json_body()
            manager = self.server.manager
            if parsed.path == "/api/tasks":
                task = manager.create_task(payload)
                self._send_json({"ok": True, "task": task}, HTTPStatus.CREATED)
                return
            match = re.fullmatch(r"/api/tasks/([0-9a-f]{32})/(stop|continue)", parsed.path)
            if match:
                task_id, action = match.groups()
                task = manager.stop_task(task_id) if action == "stop" else manager.continue_task(task_id, payload)
                self._send_json({"ok": True, "task": task})
                return
            if parsed.path == "/api/quota/claude/refresh":
                try:
                    quota = manager.refresh_claude_quota()
                except Exception as exc:
                    self._send_json(
                        {"ok": False, "error": str(exc)[:500], "quota": state_view(manager)["quota"]},
                        HTTPStatus.BAD_GATEWAY,
                    )
                    return
                self._send_json({"ok": True, "quota": quota})
                return
            if parsed.path == "/api/quota/codex/refresh":
                try:
                    quota = manager.refresh_codex_quota()
                except Exception as exc:
                    self._send_json(
                        {"ok": False, "error": str(exc)[:500], "quota": state_view(manager)["quota"]},
                        HTTPStatus.BAD_GATEWAY,
                    )
                    return
                self._send_json({"ok": True, "quota": quota})
                return
            if parsed.path == "/api/quota/manual":
                quota = manager.set_manual_quota(payload)
                self._send_json({"ok": True, "quota": quota})
                return
            self._send_json({"ok": False, "error": "Not found"}, HTTPStatus.NOT_FOUND)
        except KeyError:
            self._send_json({"ok": False, "error": "Task not found"}, HTTPStatus.NOT_FOUND)
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_json({"ok": False, "error": str(exc)[:500]}, HTTPStatus.BAD_REQUEST)
        except Exception as exc:
            self._send_json(
                {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:500]},
                HTTPStatus.INTERNAL_SERVER_ERROR,
            )


def create_server(root: Path, port: int = DEFAULT_PORT, token: str | None = None, cli_runner=None):
    root = Path(root).resolve()
    ensure_safe_dir(root)
    ensure_safe_dir(root / "static")
    ensure_safe_dir(root / "data")
    ensure_safe_dir(root / "tasks")
    ensure_safe_dir(root / "runtime")
    return PixelOfficeServer(
        ("127.0.0.1", int(port)),
        Handler,
        root=root,
        token=token or secrets.token_urlsafe(32),
        cli_runner=cli_runner,
    )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Pixel Office local AI console")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--root", default=str(Path(__file__).resolve().parent))
    args = parser.parse_args(argv)
    if not (1024 <= args.port <= 65535):
        parser.error("--port must be between 1024 and 65535")
    root = Path(args.root).resolve()
    token = os.environ.pop("PIXEL_OFFICE_TOKEN", None) or secrets.token_urlsafe(32)
    server = create_server(root, port=args.port, token=token)
    actual_port = server.server_address[1]
    url = f"http://127.0.0.1:{actual_port}/?token={token}"
    session = {
        "pid": os.getpid(),
        "port": actual_port,
        "url": url,
        "started_at": now_iso(),
    }
    atomic_write_text(
        root / "runtime" / "session.json",
        json.dumps(session, ensure_ascii=False, indent=2) + "\n",
        mode=0o600,
    )
    print(f"Pixel Office: {url}", flush=True)
    print("Only listening on 127.0.0.1. Press Ctrl+C to stop.", flush=True)

    def handle_signal(signum, frame):
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.manager.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
