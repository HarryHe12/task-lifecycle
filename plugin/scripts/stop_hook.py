#!/usr/bin/env python3
"""
Antigravity Stop Hook for task-lifecycle plugin.
Closed-loop automation:
1. Safety net: if a conversation marked `done` receives a new turn, automatically
   cancels its 24h auto-archive countdown so active work is never archived.
2. Closed-loop enforcement: on normal turn completion (`NO_TOOL_CALL`, first stop
   attempt only: `not continuationActive` and `executionNum <= 1`), checks whether
   the agent synced the conversation title & Lifecycle Tree during this turn.
   If not (and the turn is substantive), asks the agent ONCE to run
   `lifecycle.py sync` before stopping.
3. Background sweeper: periodically (every 15m) auto-archives `done` conversations
   that have remained idle for >= 24 hours.
"""

from __future__ import annotations

import json
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lifecycle as lc  # noqa: E402

TRIVIAL_INPUTS = {
    "好", "好的", "行", "可以", "ok", "okay", "谢谢", "收到", "明白", "嗯", "嗯嗯", "继续", "thanks", "thx",
}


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


def is_trivial_turn(last_user_input: str) -> bool:
    clean = (last_user_input or "").strip().lower().rstrip("。！!~～,，.")
    return not clean or clean in TRIVIAL_INPUTS


def handle_stop(payload: dict) -> dict:
    cid = (payload.get("conversationId") or "").strip()
    termination_reason = payload.get("terminationReason") or ""
    continuation_active = bool(payload.get("continuationActive", False))
    execution_num = int(payload.get("executionNum", 0) or 0)
    last_user_input = payload.get("lastUserInput") or ""
    transcript_path = payload.get("transcriptPath") or ""

    if termination_reason in ("USER_CANCELED", "ERROR", "MAX_INVOCATIONS", "MAX_FORCED_INVOCATIONS", "MAX_TOKEN_BUDGET_EXCEEDED"):
        return {"decision": "allow"}

    cfg = lc.load_config()
    now_dt = lc.now_utc()
    needs_sync_nudge = False

    with lc.FileLock(lc.LOCK_FILE):
        data = lc.load_data()
        nodes = data.get("nodes", {})
        node = nodes.get(cid) if cid else None
        changed = False

        if node:
            # If user resumed a conversation marked done earlier (> 2 min ago),
            # cancel its 24h auto-archive countdown automatically.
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
                    lc.update_remote_conversation(cid, title=new_title)
                    changed = True

        # Closed-loop check: only nudge on normal completion, first stop, never twice
        if (
            cid
            and termination_reason == "NO_TOOL_CALL"
            and not continuation_active
            and execution_num <= 1
        ):
            if node is None:
                # Never synced yet -> enforce sync unless completely empty input
                if last_user_input.strip():
                    needs_sync_nudge = True
            elif not is_trivial_turn(last_user_input):
                node_upd = lc.parse_iso(node.get("updatedAt"))
                turn_start = get_last_user_input_time(transcript_path)
                if not node_upd:
                    needs_sync_nudge = True
                elif turn_start and node_upd < turn_start:
                    needs_sync_nudge = True

        if lc.should_run_throttled_sweep(data, cfg):
            lc.sweep_archive_locked(data, cfg, dry_run=False)
            changed = False

        if changed:
            lc.save_data(data)
            lc.regenerate_views(data, cfg)

    if needs_sync_nudge:
        return {
            "decision": "continue",
            "reason": (
                "Task Lifecycle 自动闭环提醒：本轮对话尚未同步动态中文标题与演进树。"
                "请立即执行一次 `python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py sync "
                "--status <status> --title \"<最新具体进展的简洁中文标题>\" --branch \"<模块>\" "
                "--summary \"<做了什么/修好了什么>\" --implementation \"<实现方式>\"` 后即可结束本轮（无需重复向用户长篇复述）。"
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
