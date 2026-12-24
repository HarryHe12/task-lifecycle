#!/usr/bin/env python3
"""
Codex Stop Hook for task-lifecycle (shared cross-tool Lifecycle Tree).
Closed-loop automation:
1. Ignores subagent / guardian threads cleanly.
2. Safety net: if a Codex thread marked `done` receives a new turn (>2 min later),
   automatically cancels its 24h auto-archive countdown and restores `🔵` title.
3. Closed-loop enforcement: respects `stopHookMode` (`strict` | `passive` | `async_command`),
   skips ignored/ephemeral threads and explicitly trivial turns (while preserving nudges
   when user prompt text is unavailable).
4. Non-blocking sweeper: periodically triggers background 24h auto-archive sweeps
   outside the file lock.
"""

from __future__ import annotations

import json
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any, Optional, Tuple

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


def _extract_codex_user_text(obj: dict, payload_obj: dict) -> str:
    for container in (payload_obj, obj):
        for key in ("message", "content", "text", "prompt", "last_user_message"):
            val = container.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
            if isinstance(val, list):
                parts = []
                for item in val:
                    if isinstance(item, dict) and isinstance(item.get("text"), str):
                        parts.append(item["text"])
                    elif isinstance(item, str):
                        parts.append(item)
                joined = " ".join(parts).strip()
                if joined:
                    return joined
    return ""


def get_last_user_message_info(transcript_path: str) -> Tuple[Optional[lc.datetime], str]:
    if not transcript_path:
        return None, ""
    p = Path(transcript_path)
    if not p.exists():
        return None, ""
    try:
        size = p.stat().st_size
        with open(p, "rb") as f:
            if size > 65536:
                f.seek(size - 65536)
            chunk = f.read().decode("utf-8", errors="ignore")
        last_ts: Optional[lc.datetime] = None
        last_text = ""
        for line in chunk.splitlines():
            if '"user"' not in line and '"user_message"' not in line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            ts = obj.get("timestamp") or obj.get("created_at")
            payload_obj = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
            is_user = (
                obj.get("role") == "user"
                or payload_obj.get("role") == "user"
                or payload_obj.get("type") == "user_message"
            )
            if is_user:
                dt = lc.parse_iso(ts) if ts else None
                if dt:
                    last_ts = dt
                text = _extract_codex_user_text(obj, payload_obj)
                if text:
                    last_text = text
        return last_ts, last_text
    except Exception:
        return None, ""


def get_last_user_message_time(transcript_path: str) -> Optional[lc.datetime]:
    ts, _ = get_last_user_message_info(transcript_path)
    return ts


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
    payload_user_text = (
        payload.get("last_user_message")
        or payload.get("lastUserInput")
        or payload.get("prompt")
        or ""
    )
    if not isinstance(payload_user_text, str):
        payload_user_text = ""

    # Never act on subagent / guardian threads
    if agent_id or (thread_id and lc.is_codex_subagent_thread(thread_id)):
        return {}

    cfg = lc.load_config()
    now_dt = lc.now_utc()
    max_len = int(cfg.get("maxTitleLength", lc.DEFAULT_CONFIG["maxTitleLength"]))
    extra_trivial = cfg.get("trivialInputs")
    hook_mode = str(cfg.get("stopHookMode", lc.DEFAULT_CONFIG["stopHookMode"])).strip().lower()

    turn_start, transcript_user_text = get_last_user_message_info(transcript_path)
    user_text = (payload_user_text or transcript_user_text).strip()

    needs_sync_nudge = False
    resume_title_to_update: Optional[str] = None
    should_sweep = False

    with lc.FileLock(lc.LOCK_FILE):
        data = lc.load_data()
        nodes = data.get("nodes", {})
        ignored = data.get("ignored", {})
        node = nodes.get(thread_id) if thread_id else None
        is_ignored = bool(thread_id and thread_id in ignored)
        node_changed = False
        sweep_ts_bumped = False

        if node:
            # Cancel 24h auto-archive countdown if user resumed a `done` thread (>2 min ago)
            if node.get("status") == "done" and node.get("completedAt"):
                comp_dt = lc.parse_iso(node["completedAt"])
                if comp_dt and (now_dt - comp_dt) > timedelta(minutes=2):
                    node["status"] = "in_progress"
                    node["completedAt"] = None
                    node["updatedAt"] = lc.iso_now()
                    new_title = lc.format_conversation_title("in_progress", node.get("title", ""), max_len)
                    node["formattedTitle"] = new_title
                    resume_title_to_update = new_title
                    node_changed = True

        # Closed-loop check: nudge ONCE when stop_hook_active is False
        # Only apply trivial-turn filter when non-empty user text was observed.
        is_explicit_trivial = bool(user_text) and lc.is_trivial_turn(user_text, extra_trivial)
        if thread_id and not is_ignored and not stop_hook_active and not is_explicit_trivial:
            if node is None:
                needs_sync_nudge = True
            else:
                node_upd = lc.parse_iso(node.get("updatedAt"))
                if not node_upd:
                    needs_sync_nudge = True
                elif turn_start and node_upd < turn_start:
                    needs_sync_nudge = True
                elif not turn_start and (now_dt - node_upd) > timedelta(seconds=90):
                    needs_sync_nudge = True

        if lc.should_run_throttled_sweep(data, cfg):
            if lc.has_pending_archive_candidates(data, cfg):
                should_sweep = True
            else:
                data["lastSweepAt"] = lc.iso_now()
                sweep_ts_bumped = True

        if node_changed or sweep_ts_bumped:
            lc.save_data(data)
            if node_changed:
                lc.regenerate_views(data, cfg)

    # Perform remote update and sweep outside FileLock
    if resume_title_to_update and thread_id:
        lc.update_remote_by_source("codex", thread_id, title=resume_title_to_update)

    if should_sweep:
        if cfg.get("asyncSweep", lc.DEFAULT_CONFIG["asyncSweep"]):
            lc.spawn_background_sweep(cfg)
        else:
            lc.sweep_archive(cfg, dry_run=False)

    if needs_sync_nudge:
        if hook_mode == "passive":
            return {}
        if hook_mode == "async_command":
            lc.spawn_async_hook_command(
                cfg,
                source="codex",
                conversation_id=thread_id,
                transcript_path=transcript_path,
                last_user_input=user_text,
            )
            return {}
        return {
            "decision": "block",
            "reason": (
                "Task Lifecycle 自动闭环提醒：本轮对话尚未同步动态中文标题与跨端演进树。"
                f"请立即执行一次 `python3 {LIFECYCLE_SCRIPT} sync --source codex "
                f"--conversation-id \"{thread_id}\" --status <todo|in_progress|waiting_user|waiting_external|done> "
                "--title \"<前12~16字体现核心模块与最新具体进展的中文标题>\" --branch \"<模块>\" "
                "--summary \"<做了什么/修好了什么>\" --implementation \"<实现方式>\"`（若仅为一次性闲聊或纯查询可附加 `--ephemeral`）后即可结束本轮（无需重复向用户长篇复述）。"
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
