#!/usr/bin/env python3
"""
Antigravity Stop Hook for task-lifecycle plugin.
Closed-loop automation:
1. Safety net: if a conversation marked `done` receives a new turn, automatically
   cancels its 24h auto-archive countdown so active work is never archived.
2. Closed-loop enforcement: respects `stopHookMode` (`strict` | `passive` | `async_command`)
   and skips ignored/ephemeral conversations and trivial turns.
3. Non-blocking sweeper: periodically triggers background 24h auto-archive sweeps
   outside the file lock so active sessions never block on slow network/RPC calls.
"""

from __future__ import annotations

import json
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lifecycle as lc  # noqa: E402

TRIVIAL_INPUTS = lc.TRIVIAL_INPUTS
is_trivial_turn = lc.is_trivial_turn


def get_last_user_input_time(transcript_path: str) -> lc.datetime | None:
    if not transcript_path:
        return None
    p = Path(transcript_path)
    if not p.exists():
        return None
    try:
        # Read only tail (~64KB) for speed (<10ms)
        size = p.stat().st_size
        with open(p, "rb") as f:
            if size > 65536:
                f.seek(size - 65536)
            chunk = f.read().decode("utf-8", errors="ignore")
        last_ts = None
        for line in chunk.splitlines():
            if '"USER_INPUT"' not in line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if obj.get("type") == "USER_INPUT" and obj.get("created_at"):
                dt = lc.parse_iso(obj["created_at"])
                if dt:
                    last_ts = dt
        return last_ts
    except Exception:
        return None


def handle_stop(payload: dict) -> dict:
    cid = (payload.get("conversationId") or "").strip()
    termination_reason = payload.get("terminationReason") or ""
    continuation_active = bool(payload.get("continuationActive", False))
    execution_num = int(payload.get("executionNum", 0) or 0)
    last_user_input = payload.get("lastUserInput") or ""
    transcript_path = payload.get("transcriptPath") or ""

    if termination_reason in (
        "USER_CANCELED",
        "ERROR",
        "MAX_INVOCATIONS",
        "MAX_FORCED_INVOCATIONS",
        "MAX_TOKEN_BUDGET_EXCEEDED",
    ):
        return {"decision": "allow"}

    cfg = lc.load_config()
    now_dt = lc.now_utc()
    max_len = int(cfg.get("maxTitleLength", lc.DEFAULT_CONFIG["maxTitleLength"]))
    extra_trivial = cfg.get("trivialInputs")
    hook_mode = str(cfg.get("stopHookMode", lc.DEFAULT_CONFIG["stopHookMode"])).strip().lower()

    needs_sync_nudge = False
    resume_title_to_update: str | None = None
    should_sweep = False

    with lc.FileLock(lc.LOCK_FILE):
        data = lc.load_data()
        nodes = data.get("nodes", {})
        ignored = data.get("ignored", {})
        node = nodes.get(cid) if cid else None
        is_ignored = bool(cid and cid in ignored)
        node_changed = False
        sweep_ts_bumped = False

        if node:
            # If user resumed a conversation marked done earlier (> 2 min ago),
            # cancel its 24h auto-archive countdown automatically.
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

        # Closed-loop check: only nudge on normal completion, first stop, never twice
        if (
            cid
            and not is_ignored
            and termination_reason == "NO_TOOL_CALL"
            and not continuation_active
            and execution_num <= 1
        ):
            if not lc.is_trivial_turn(last_user_input, extra_trivial):
                if node is None:
                    needs_sync_nudge = True
                else:
                    node_upd = lc.parse_iso(node.get("updatedAt"))
                    turn_start = get_last_user_input_time(transcript_path)
                    if not node_upd or (turn_start and node_upd < turn_start):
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
    if resume_title_to_update and cid:
        lc.update_remote_conversation(cid, title=resume_title_to_update)

    if should_sweep:
        if cfg.get("asyncSweep", lc.DEFAULT_CONFIG["asyncSweep"]):
            lc.spawn_background_sweep(cfg)
        else:
            lc.sweep_archive(cfg, dry_run=False)

    if needs_sync_nudge:
        if hook_mode == "passive":
            return {"decision": "allow"}
        if hook_mode == "async_command":
            lc.spawn_async_hook_command(
                cfg,
                source="antigravity",
                conversation_id=cid,
                transcript_path=transcript_path,
                last_user_input=last_user_input,
            )
            return {"decision": "allow"}
        return {
            "decision": "continue",
            "reason": (
                "Task Lifecycle 自动闭环提醒：本轮对话尚未同步动态中文标题与演进树。"
                "请立即执行一次 `python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py sync "
                "--status <status> --title \"<最新具体进展的简洁中文标题>\" --branch \"<模块>\" "
                "--summary \"<做了什么/修好了什么>\" --implementation \"<实现方式>\"`（若仅为一次性闲聊或纯查询可附加 `--ephemeral`）后即可结束本轮（无需重复向用户长篇复述）。"
            ),
        }
    return {"decision": "allow"}


def main() -> int:
    try:
        raw = sys.stdin.read().strip()
        payload = json.loads(raw) if raw else {}
        result = handle_stop(payload) if isinstance(payload, dict) else {"decision": "allow"}
    except Exception:
        # Fail open: never block the agent loop on unexpected errors
        result = {"decision": "allow"}
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
