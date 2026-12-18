#!/usr/bin/env python3
"""
Codex Stop Hook for task-lifecycle (shared cross-tool Lifecycle Tree).
Closed-loop automation:
1. Ignores subagent / guardian threads cleanly.
2. Safety net: if a Codex thread marked `done` receives a new turn (>2 min later),
   automatically cancels its 24h auto-archive countdown and restores `🔵` title.
3. Closed-loop enforcement: on first stop (`stop_hook_active` is false), checks
   whether this thread was synced during this turn. If not, returns
   `{"decision": "block", "reason": "..."}` ONCE to prompt the Codex agent to run
   `lifecycle.py sync --source codex --conversation-id <tid> ...`.
4. Background sweeper: periodically (every 15m) auto-archives `done` threads
   (both Antigravity and Codex) idle for >= 24 hours.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import timedelta
from pathlib import Path

# Support running either from ~/.gemini/config/plugins/task-lifecycle/scripts
# or from ~/.codex/scripts (with fallback to installed plugin scripts dir)
_CANDIDATE_DIRS = [
    Path(__file__).resolve().parent,
    Path.home() / ".gemini" / "config" / "plugins" / "task-lifecycle" / "scripts",
]
for _d in _CANDIDATE_DIRS:
    if (_d / "lifecycle.py").exists() and str(_d) not in sys.path:
        sys.path.insert(0, str(_d))
        break

import lifecycle as lc  # noqa: E402

LIFECYCLE_SCRIPT = str(Path(lc.__file__).resolve())


def get_last_user_message_time(transcript_path: str) -> lc.datetime | None:
    if not transcript_path:
        return None
    p = Path(transcript_path)
    if not p.exists():
        return None
    try:
        size = p.stat().st_size
        with open(p, "rb") as f:
            if size > 65536:
                f.seek(size - 65536)
            chunk = f.read().decode("utf-8", errors="ignore")
        last_ts = None
        for line in chunk.splitlines():
            if '"user"' not in line and '"user_message"' not in line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            ts = obj.get("timestamp") or obj.get("created_at")
            if not ts:
                continue
            # Match rollout user message entries
            payload_obj = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
            is_user = (
                obj.get("role") == "user"
                or payload_obj.get("role") == "user"
                or payload_obj.get("type") == "user_message"
            )
            if is_user:
                dt = lc.parse_iso(ts)
                if dt:
                    last_ts = dt
        return last_ts
    except Exception:
        return None


def handle_codex_stop(payload: dict) -> dict:
    event = (
        payload.get("hook_event_name")
        or payload.get("hookEventName")
        or payload.get("type")
        or ""
    )
    if event and event not in ("Stop", "agent-turn-complete"):
        return {}

    agent_id = (payload.get("agent_id") or "").strip()
    thread_id = (
        payload.get("thread_id")
        or payload.get("thread-id")
        or payload.get("session_id")
        or ""
    ).strip()
    stop_hook_active = bool(payload.get("stop_hook_active", False))
    transcript_path = (payload.get("transcript_path") or "").strip()

    # Never act on subagent / guardian threads
    if agent_id or (thread_id and lc.is_codex_subagent_thread(thread_id)):
        return {}

    cfg = lc.load_config()
    now_dt = lc.now_utc()
    needs_sync_nudge = False

    with lc.FileLock(lc.LOCK_FILE):
        data = lc.load_data()
        nodes = data.get("nodes", {})
        node = nodes.get(thread_id) if thread_id else None
        changed = False

        if node:
            # Cancel 24h auto-archive countdown if user resumed a `done` thread (>2 min ago)
            if node.get("status") == "done" and node.get("completedAt"):
                comp_dt = lc.parse_iso(node["completedAt"])
                if comp_dt and (now_dt - comp_dt) > timedelta(minutes=2):
                    node["status"] = "in_progress"
                    node["completedAt"] = None
                    node["updatedAt"] = lc.iso_now()
                    new_title = lc.format_conversation_title(
                        "in_progress",
                        node.get("title", ""),
                        int(cfg.get("maxTitleLength", 0)),
                    )
                    node["formattedTitle"] = new_title
                    lc.update_remote_by_source("codex", thread_id, title=new_title)
                    changed = True

        # Closed-loop check: nudge ONCE when stop_hook_active is False
        if thread_id and not stop_hook_active:
            if node is None:
                needs_sync_nudge = True
            else:
                node_upd = lc.parse_iso(node.get("updatedAt"))
                turn_start = get_last_user_message_time(transcript_path)
                if not node_upd:
                    needs_sync_nudge = True
                elif turn_start and node_upd < turn_start:
                    needs_sync_nudge = True
                elif not turn_start and (now_dt - node_upd) > timedelta(seconds=90):
                    needs_sync_nudge = True

        if lc.should_run_throttled_sweep(data, cfg):
            lc.sweep_archive_locked(data, cfg, dry_run=False)
            changed = False

        if changed:
            lc.save_data(data)
            lc.regenerate_views(data, cfg)

    if needs_sync_nudge:
        return {
            "decision": "block",
            "reason": (
                "Task Lifecycle 自动闭环提醒：本轮对话尚未同步动态中文标题与跨端演进树。"
                f"请立即执行一次 `python3 {LIFECYCLE_SCRIPT} sync --source codex "
                f"--conversation-id \"{thread_id}\" --status <todo|in_progress|waiting_user|waiting_external|done> "
                "--title \"<前12~16字体现核心模块与最新具体进展的中文标题>\" --branch \"<模块>\" "
                "--summary \"<做了什么/修好了什么>\" --implementation \"<实现方式>\"` 后即可结束本轮（无需重复向用户长篇复述）。"
            ),
        }
    return {}


def main() -> int:
    try:
        raw = sys.stdin.read().strip()
        payload = json.loads(raw) if raw else {}
        result = handle_codex_stop(payload) if isinstance(payload, dict) else {}
    except Exception:
        # Fail open: never block the Codex agent loop
        result = {}
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
