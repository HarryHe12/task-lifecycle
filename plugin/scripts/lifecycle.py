#!/usr/bin/env python3
"""
Task Lifecycle Engine for Antigravity
- Dynamically updates conversation titles via ConversationService ([状态] 最新待办/结论)
- Maintains a centralized, cross-project Lifecycle Tree (JSON + Markdown + Interactive HTML)
- Automatically archives [已完成] conversations after a 24-hour inactivity buffer
"""

from __future__ import annotations

import argparse
import fcntl
import html
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DATA_DIR = Path(os.environ.get("TASK_LIFECYCLE_DATA_DIR", Path.home() / ".gemini" / "antigravity" / "lifecycle"))
DATA_FILE = DATA_DIR / "data.json"
CONFIG_FILE = DATA_DIR / "config.json"
MARKDOWN_FILE = DATA_DIR / "LIFECYCLE.md"
HTML_FILE = DATA_DIR / "viewer.html"
LOCK_FILE = DATA_DIR / ".lifecycle.lock"

CODEX_HOME = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
CODEX_STATE_DB = CODEX_HOME / "state_5.sqlite"
DEFAULT_CODEX_BIN = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"

SOURCE_META: Dict[str, Dict[str, str]] = {
    "antigravity": {"label": "Antigravity", "short": "AGY"},
    "codex": {"label": "Codex", "short": "Codex"},
}

TEST_THREAD_TITLES = {
    "reply with only ok",
    "reply ok",
    "ok",
    "ping",
    "test",
    "hello",
    "hi",
}

DEFAULT_CONFIG: Dict[str, Any] = {
    "bufferHours": 24,
    "sweepIntervalMinutes": 15,
    "resumeGraceMinutes": 5,
    "maxTitleLength": 0,
}

STATUS_META: Dict[str, Dict[str, str]] = {
    "todo": {"prefix": "⚪", "label": "待处理", "color": "#64748b"},
    "in_progress": {"prefix": "🔵", "label": "进行中", "color": "#2563eb"},
    "waiting_user": {"prefix": "🟠", "label": "待我确认", "color": "#d97706"},
    "waiting_external": {"prefix": "🟣", "label": "等待外部", "color": "#7c3aed"},
    "done": {"prefix": "✅", "label": "已完成(缓冲中)", "color": "#059669"},
    "archived": {"prefix": "📦", "label": "已归档", "color": "#475569"},
}

LEGACY_PREFIXES = ("[待处理]", "[进行中]", "[待我确认]", "[等待外部]", "[已完成]", "[已归档]")


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso_now() -> str:
    return now_utc().isoformat().replace("+00:00", "Z")


def parse_iso(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    try:
        cleaned = ts.strip()
        if cleaned.endswith("Z"):
            cleaned = cleaned[:-1] + "+00:00"
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def fmt_local(ts: Optional[str]) -> str:
    dt = parse_iso(ts)
    if not dt:
        return "-"
    local_dt = dt.astimezone()
    return local_dt.strftime("%Y-%m-%d %H:%M")


def fmt_time_range(start_ts: Optional[str], end_ts: Optional[str], status: str) -> str:
    start_str = fmt_local(start_ts)
    if status in ("done", "archived") and end_ts:
        start_dt = parse_iso(start_ts)
        end_dt = parse_iso(end_ts)
        if start_dt and end_dt and start_dt.astimezone().date() == end_dt.astimezone().date():
            return f"{start_str} ~ {end_dt.astimezone().strftime('%H:%M')}"
        return f"{start_str} ~ {fmt_local(end_ts)}"
    return f"{start_str} ~ 进行中"


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)


def load_config() -> Dict[str, Any]:
    ensure_dirs()
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_FILE.exists():
        try:
            loaded = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cfg.update(loaded)
        except Exception:
            pass
    else:
        CONFIG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return cfg


def load_data() -> Dict[str, Any]:
    ensure_dirs()
    if not DATA_FILE.exists():
        return {"version": 1, "lastSweepAt": None, "nodes": {}}
    try:
        data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {"version": 1, "lastSweepAt": None, "nodes": {}}
        data.setdefault("version", 1)
        data.setdefault("lastSweepAt", None)
        data.setdefault("nodes", {})
        return data
    except Exception:
        return {"version": 1, "lastSweepAt": None, "nodes": {}}


def save_data(data: Dict[str, Any]) -> None:
    ensure_dirs()
    tmp_path = DATA_FILE.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, DATA_FILE)


class FileLock:
    def __init__(self, path: Path):
        self.path = path
        self.fp = None

    def __enter__(self):
        ensure_dirs()
        self.fp = open(self.path, "a+", encoding="utf-8")
        fcntl.flock(self.fp.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.fp:
            try:
                fcntl.flock(self.fp.fileno(), fcntl.LOCK_UN)
            finally:
                self.fp.close()


def format_conversation_title(status: str, title: str, max_len: int = 0) -> str:
    meta = STATUS_META.get(status, STATUS_META["in_progress"])
    prefix = meta["prefix"]
    clean = title.strip()
    # Strip any existing icon or legacy bracket status prefix
    all_prefixes = [m["prefix"] for m in STATUS_META.values()] + list(LEGACY_PREFIXES)
    changed = True
    while changed:
        changed = False
        for p in all_prefixes:
            if clean.startswith(p):
                clean = clean[len(p):].strip()
                changed = True
    if max_len and max_len > 0 and len(clean) > max_len:
        clean = clean[: max_len - 1].rstrip() + "…"
    return f"{prefix} {clean}" if clean else prefix


def infer_project_name(workspace_path: Optional[str], project_id: Optional[str]) -> str:
    if workspace_path:
        p = Path(workspace_path.rstrip("/"))
        if p.name:
            return p.name
    if project_id:
        return f"Project-{project_id[:8]}"
    return "未分组项目"


def call_conversation_service(method: str, payload: Dict[str, Any], timeout: int = 5) -> Tuple[bool, Dict[str, Any]]:
    ls_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not ls_addr or not csrf:
        return False, {"error": "ANTIGRAVITY_LS_ADDRESS or ANTIGRAVITY_CSRF_TOKEN not set"}

    url = f"http://{ls_addr}/product.v1.ConversationService/{method}"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
            return True, json.loads(body) if body else {}
    except urllib.error.HTTPError as e:
        try:
            err_body = e.read().decode("utf-8")
        except Exception:
            err_body = str(e)
        return False, {"error": f"HTTP {e.code}: {err_body}"}
    except Exception as e:
        return False, {"error": str(e)}


def update_remote_conversation(
    conversation_id: str,
    title: Optional[str] = None,
    archived: Optional[bool] = None,
) -> Tuple[bool, Dict[str, Any]]:
    annotations: Dict[str, Any] = {}
    if title is not None:
        annotations["title"] = title
    if archived is not None:
        annotations["archived"] = archived
    if not annotations:
        return True, {}
    return call_conversation_service(
        "UpdateConversation",
        {"conversationId": conversation_id, "annotations": annotations},
    )


def get_remote_conversation(conversation_id: str) -> Tuple[bool, Dict[str, Any]]:
    return call_conversation_service("GetConversation", {"conversationId": conversation_id})


# --- Codex Backend Adapter ---

def find_codex_bin() -> Optional[str]:
    env_bin = os.environ.get("CODEX_CLI_PATH", "").strip()
    if env_bin and os.path.isfile(env_bin) and os.access(env_bin, os.X_OK):
        return env_bin
    which_bin = shutil.which("codex")
    if which_bin:
        return which_bin
    if os.path.isfile(DEFAULT_CODEX_BIN) and os.access(DEFAULT_CODEX_BIN, os.X_OK):
        return DEFAULT_CODEX_BIN
    return None


def _open_codex_db_ro(db_path: Optional[Path] = None) -> Optional[sqlite3.Connection]:
    p = db_path or CODEX_STATE_DB
    if not p.exists():
        return None
    try:
        return sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=1.0)
    except Exception:
        return None


def is_codex_subagent_thread(thread_id: str, db_path: Optional[Path] = None) -> bool:
    if not thread_id:
        return False
    conn = _open_codex_db_ro(db_path)
    if not conn:
        return False
    try:
        cur = conn.cursor()
        row = cur.execute(
            "SELECT COALESCE(source, ''), COALESCE(agent_path, ''), COALESCE(attached_thread_parent_id, '') "
            "FROM threads WHERE id = ? LIMIT 1",
            (thread_id,),
        ).fetchone()
        if row:
            source, agent_path, parent_id = row
            if "subagent" in source.lower() or agent_path.strip() != "" or parent_id.strip() != "":
                return True
        if cur.execute("SELECT 1 FROM thread_spawn_edges WHERE child_thread_id = ? LIMIT 1", (thread_id,)).fetchone():
            return True
    except Exception:
        return False
    finally:
        conn.close()
    return False


def get_codex_thread(thread_id: str, db_path: Optional[Path] = None) -> Tuple[bool, Dict[str, Any]]:
    if not thread_id:
        return False, {"error": "Missing thread_id"}
    conn = _open_codex_db_ro(db_path)
    if not conn:
        return False, {"error": f"Codex state DB not found: {db_path or CODEX_STATE_DB}"}
    try:
        cur = conn.cursor()
        row = cur.execute(
            """
            SELECT t.id, t.name, t.title, t.cwd, t.created_at, t.updated_at,
                   t.archived, t.archived_at, t.is_pinned, t.project_id,
                   COALESCE(p.name, ''), COALESCE(ts.name, '')
            FROM threads t
            LEFT JOIN projects p ON t.project_id = p.id
            LEFT JOIN thread_sections ts ON t.thread_section_id = ts.id
            WHERE t.id = ?
            LIMIT 1
            """,
            (thread_id,),
        ).fetchone()
        if not row:
            return False, {"error": f"Codex thread not found: {thread_id}"}
        (
            tid, name, title, cwd, created_at, updated_at,
            archived, archived_at, is_pinned, project_id, project_name, section_name,
        ) = row
        def _ts_to_iso(ts: Optional[int]) -> Optional[str]:
            if not ts:
                return None
            return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        return True, {
            "id": tid,
            "name": name or "",
            "title": title or "",
            "cwd": cwd or "",
            "createdAt": _ts_to_iso(created_at),
            "updatedAt": _ts_to_iso(updated_at),
            "archived": bool(archived),
            "archivedAt": _ts_to_iso(archived_at),
            "isPinned": bool(is_pinned) or (section_name.lower() == "pinned"),
            "projectId": project_id or "",
            "projectName": project_name or "",
        }
    except Exception as e:
        return False, {"error": str(e)}
    finally:
        conn.close()


def infer_codex_thread_id(cwd: Optional[str] = None, db_path: Optional[Path] = None) -> str:
    env_tid = (
        os.environ.get("CODEX_THREAD_ID", "").strip()
        or os.environ.get("CODEX_SESSION_ID", "").strip()
    )
    if env_tid:
        return env_tid
    conn = _open_codex_db_ro(db_path)
    if not conn:
        return ""
    try:
        cur = conn.cursor()
        target_cwd = os.path.realpath(cwd) if cwd else ""
        rows = cur.execute(
            """
            SELECT id, cwd, updated_at
            FROM threads
            WHERE archived = 0
              AND COALESCE(agent_path, '') = ''
              AND COALESCE(attached_thread_parent_id, '') = ''
              AND lower(COALESCE(source, '')) NOT LIKE '%subagent%'
            ORDER BY updated_at DESC
            LIMIT 40
            """
        ).fetchall()
        if target_cwd:
            for tid, r_cwd, _ in rows:
                if r_cwd and os.path.realpath(r_cwd) == target_cwd:
                    return tid
        return rows[0][0] if rows else ""
    except Exception:
        return ""
    finally:
        conn.close()


def codex_set_thread_name(thread_id: str, name: str, timeout: int = 10) -> Tuple[bool, Dict[str, Any]]:
    codex_bin = find_codex_bin()
    if not codex_bin:
        return False, {"error": "codex CLI binary not found"}
    proc = None
    try:
        proc = subprocess.Popen(
            [codex_bin, "app-server", "--stdio"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert proc.stdin and proc.stdout

        def _rpc(req_id: int, method: str, params: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            msg = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
            proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
            proc.stdin.flush()
            while True:
                line = proc.stdout.readline()
                if not line:
                    return None
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if obj.get("id") == req_id:
                    return obj

        init_resp = _rpc(
            1,
            "initialize",
            {"clientInfo": {"name": "task-lifecycle", "version": "1.0.0"}, "capabilities": {}},
        )
        if not init_resp or "error" in init_resp:
            return False, {"error": f"app-server initialize failed: {init_resp}"}

        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "initialized", "params": {}}) + "\n")
        proc.stdin.flush()

        set_resp = _rpc(2, "thread/name/set", {"threadId": thread_id, "name": name})
        if not set_resp:
            return False, {"error": "No response from thread/name/set"}
        if "error" in set_resp:
            return False, {"error": str(set_resp["error"])}
        return True, set_resp.get("result") or {}
    except Exception as e:
        return False, {"error": str(e)}
    finally:
        if proc:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


def codex_archive_thread(thread_id: str, timeout: int = 15) -> Tuple[bool, Dict[str, Any]]:
    codex_bin = find_codex_bin()
    if not codex_bin:
        return False, {"error": "codex CLI binary not found"}
    try:
        res = subprocess.run(
            [codex_bin, "archive", thread_id],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if res.returncode == 0:
            return True, {"stdout": res.stdout.strip()}
        return False, {"error": (res.stderr or res.stdout or f"exit {res.returncode}").strip()}
    except Exception as e:
        return False, {"error": str(e)}


def codex_set_thread_names_batch(items: List[Tuple[str, str]]) -> Tuple[List[str], List[Dict[str, str]]]:
    """Batch-update Codex thread sidebar names over a single app-server stdio session."""
    if not items:
        return [], []
    codex_bin = find_codex_bin()
    if not codex_bin:
        return [], [{"id": tid, "error": "codex CLI binary not found"} for tid, _ in items]

    updated: List[str] = []
    errors: List[Dict[str, str]] = []
    proc = None
    try:
        proc = subprocess.Popen(
            [codex_bin, "app-server", "--stdio"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert proc.stdin and proc.stdout

        def _rpc(req_id: int, method: str, params: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            msg = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
            proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
            proc.stdin.flush()
            while True:
                line = proc.stdout.readline()
                if not line:
                    return None
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if obj.get("id") == req_id:
                    return obj

        init_resp = _rpc(
            1,
            "initialize",
            {"clientInfo": {"name": "task-lifecycle-batch-rename", "version": "1.0.0"}, "capabilities": {}},
        )
        if not init_resp or "error" in init_resp:
            return [], [{"id": tid, "error": f"app-server init failed: {init_resp}"} for tid, _ in items]

        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "initialized", "params": {}}) + "\n")
        proc.stdin.flush()

        for idx, (tid, new_name) in enumerate(items, start=2):
            resp = _rpc(idx, "thread/name/set", {"threadId": tid, "name": new_name})
            if resp and "error" not in resp:
                updated.append(tid)
            else:
                errors.append({"id": tid, "error": str((resp or {}).get("error") or "unknown")})
    except Exception as e:
        done_set = set(updated) | {x["id"] for x in errors}
        for tid, _ in items:
            if tid not in done_set:
                errors.append({"id": tid, "error": str(e)})
    finally:
        if proc:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
    return updated, errors


def codex_archive_threads_batch(thread_ids: List[str]) -> Tuple[List[str], List[Dict[str, str]]]:
    """Archive many Codex threads over a single app-server stdio session (fast + official RPC)."""
    if not thread_ids:
        return [], []
    codex_bin = find_codex_bin()
    if not codex_bin:
        return [], [{"id": tid, "error": "codex CLI binary not found"} for tid in thread_ids]

    archived: List[str] = []
    errors: List[Dict[str, str]] = []
    proc = None
    try:
        proc = subprocess.Popen(
            [codex_bin, "app-server", "--stdio"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert proc.stdin and proc.stdout

        def _rpc(req_id: int, method: str, params: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            msg = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
            proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
            proc.stdin.flush()
            while True:
                line = proc.stdout.readline()
                if not line:
                    return None
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if obj.get("id") == req_id:
                    return obj

        init_resp = _rpc(
            1,
            "initialize",
            {"clientInfo": {"name": "task-lifecycle-cleanup", "version": "1.0.0"}, "capabilities": {}},
        )
        if not init_resp or "error" in init_resp:
            return [], [{"id": tid, "error": f"app-server init failed: {init_resp}"} for tid in thread_ids]

        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "initialized", "params": {}}) + "\n")
        proc.stdin.flush()

        for idx, tid in enumerate(thread_ids, start=2):
            resp = _rpc(idx, "thread/archive", {"threadId": tid})
            if resp and "error" not in resp:
                archived.append(tid)
            else:
                # Fallback to CLI archive for this thread
                ok_cli, cli_resp = codex_archive_thread(tid)
                if ok_cli:
                    archived.append(tid)
                else:
                    err_msg = str((resp or {}).get("error") or cli_resp.get("error") or "unknown")
                    errors.append({"id": tid, "error": err_msg})
    except Exception as e:
        done_set = set(archived) | {x["id"] for x in errors}
        for tid in thread_ids:
            if tid not in done_set:
                errors.append({"id": tid, "error": str(e)})
    finally:
        if proc:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
    return archived, errors


def update_codex_thread(
    thread_id: str,
    title: Optional[str] = None,
    archived: Optional[bool] = None,
) -> Tuple[bool, Dict[str, Any]]:
    if title is not None:
        ok_name, resp_name = codex_set_thread_name(thread_id, title)
        if not ok_name:
            return False, resp_name
    if archived is True:
        ok_arch, resp_arch = codex_archive_thread(thread_id)
        if not ok_arch:
            return False, resp_arch
    return True, {}


def update_remote_by_source(
    source: str,
    conversation_id: str,
    title: Optional[str] = None,
    archived: Optional[bool] = None,
) -> Tuple[bool, Dict[str, Any]]:
    if source == "codex":
        return update_codex_thread(conversation_id, title=title, archived=archived)
    return update_remote_conversation(conversation_id, title=title, archived=archived)


def resolve_source(source_arg: str) -> str:
    s = (source_arg or "auto").strip().lower()
    if s in SOURCE_META:
        return s
    if os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip():
        return "antigravity"
    if os.environ.get("CODEX_THREAD_ID", "").strip() or os.environ.get("CODEX_HOME", "").strip():
        return "codex"
    return "antigravity"


def render_markdown(data: Dict[str, Any], cfg: Dict[str, Any]) -> str:
    nodes: Dict[str, Dict[str, Any]] = data.get("nodes", {})
    buffer_hours = cfg.get("bufferHours", 24)
    now_dt = now_utc()

    # Group by projectName -> branch -> root nodes (with nested children)
    projects: Dict[str, List[Dict[str, Any]]] = {}
    for node in nodes.values():
        proj = node.get("projectName") or "未分组项目"
        projects.setdefault(proj, []).append(node)

    total = len(nodes)
    active_count = sum(1 for n in nodes.values() if n.get("status") not in ("done", "archived"))
    buffered_count = sum(1 for n in nodes.values() if n.get("status") == "done")
    archived_count = sum(1 for n in nodes.values() if n.get("status") == "archived")
    agy_count = sum(1 for n in nodes.values() if (n.get("source") or "antigravity") == "antigravity")
    codex_count = sum(1 for n in nodes.values() if n.get("source") == "codex")

    lines: List[str] = [
        "# Task Lifecycle Tree（全生命周期演进树）",
        "",
        f"> 更新时间：`{fmt_local(iso_now())}` ｜ 总任务：`{total}`（AGY `{agy_count}` / Codex `{codex_count}`）｜ 活跃：`{active_count}` ｜ 完成缓冲中（{buffer_hours}h后自动归档）：`{buffered_count}` ｜ 已归档：`{archived_count}`",
        "",
    ]

    if not projects:
        lines.append("_暂无记录。任意项目对话结束后将自动同步至此。_")
        return "\n".join(lines) + "\n"

    def render_node(node: Dict[str, Any], children_map: Dict[str, List[Dict[str, Any]]], depth: int = 0) -> None:
        indent = "  " * depth
        status = node.get("status", "in_progress")
        prefix = STATUS_META.get(status, STATUS_META["in_progress"])["prefix"]
        title = node.get("title", "未命名任务")
        cid = node.get("conversationId", "")
        end_ts = node.get("archivedAt") or node.get("completedAt")
        time_range = fmt_time_range(node.get("startedAt"), end_ts, status)

        countdown = ""
        if status == "done" and node.get("completedAt"):
            comp_dt = parse_iso(node["completedAt"])
            if comp_dt:
                rem = (comp_dt + timedelta(hours=buffer_hours)) - now_dt
                rem_hours = max(0.0, rem.total_seconds() / 3600.0)
                countdown = f" · ⏳ 约 {rem_hours:.1f}h 后自动归档"

        src = node.get("source") or "antigravity"
        if src == "codex":
            ref_str = f"`[Codex]` `{cid[:8]}`"
        else:
            ref_str = f"`[AGY]` · [原会话](conversation://{cid})"

        lines.append(f"{indent}- **{prefix} {title}** (`{time_range}`{countdown}) · {ref_str}")
        if node.get("summary"):
            lines.append(f"{indent}  - **做了什么 / 修好了什么**：{node['summary']}")
        if node.get("implementation"):
            lines.append(f"{indent}  - **实现方式**：{node['implementation']}")
        direction_changes = node.get("directionChanges") or []
        if direction_changes:
            lines.append(f"{indent}  - **方向变化**：")
            for dc in direction_changes:
                lines.append(f"{indent}    - `{fmt_local(dc.get('at'))}` {dc.get('note', '')}")

        for child in sorted(children_map.get(cid, []), key=lambda x: x.get("startedAt") or ""):
            render_node(child, children_map, depth + 1)

    for proj_name in sorted(projects.keys()):
        proj_nodes = projects[proj_name]
        lines.append(f"## 📁 {proj_name}")
        lines.append("")
        branches: Dict[str, List[Dict[str, Any]]] = {}
        for n in proj_nodes:
            br = n.get("branch") or "主线任务"
            branches.setdefault(br, []).append(n)

        for br_name in sorted(branches.keys()):
            br_nodes = branches[br_name]
            br_ids = {n["conversationId"] for n in br_nodes}
            children_map: Dict[str, List[Dict[str, Any]]] = {}
            roots: List[Dict[str, Any]] = []
            for n in br_nodes:
                pid = n.get("parentId")
                if pid and pid in br_ids and pid != n["conversationId"]:
                    children_map.setdefault(pid, []).append(n)
                else:
                    roots.append(n)
            roots.sort(key=lambda x: x.get("updatedAt") or x.get("startedAt") or "", reverse=True)

            lines.append(f"### 🌿 {br_name}")
            lines.append("")
            for root in roots:
                render_node(root, children_map, 0)
            lines.append("")

    return "\n".join(lines) + "\n"


def render_html(data: Dict[str, Any], cfg: Dict[str, Any]) -> str:
    template_path = Path(__file__).resolve().parent / "viewer_template.html"
    payload = {
        "generatedAt": iso_now(),
        "bufferHours": cfg.get("bufferHours", 24),
        "nodes": list(data.get("nodes", {}).values()),
    }
    safe_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    if template_path.exists():
        tpl = template_path.read_text(encoding="utf-8")
        return tpl.replace("__LIFECYCLE_DATA_JSON__", safe_json)
    # Fallback minimal viewer if template is missing
    return (
        "<!doctype html><meta charset='utf-8'><title>Task Lifecycle</title>"
        f"<pre>{html.escape(json.dumps(payload, ensure_ascii=False, indent=2))}</pre>"
    )


def regenerate_views(data: Dict[str, Any], cfg: Dict[str, Any]) -> None:
    ensure_dirs()
    md = render_markdown(data, cfg)
    MARKDOWN_FILE.write_text(md, encoding="utf-8")
    html_doc = render_html(data, cfg)
    HTML_FILE.write_text(html_doc, encoding="utf-8")


def sweep_archive_locked(
    data: Dict[str, Any],
    cfg: Dict[str, Any],
    dry_run: bool = False,
    force: bool = False,
    buffer_hours_override: Optional[float] = None,
) -> Dict[str, Any]:
    buffer_hours = float(buffer_hours_override if buffer_hours_override is not None else cfg.get("bufferHours", 24))
    grace_minutes = float(cfg.get("resumeGraceMinutes", 5))
    max_len = int(cfg.get("maxTitleLength", 42))
    now_dt = now_utc()
    nodes = data.get("nodes", {})

    archived_ids: List[str] = []
    resumed_ids: List[str] = []
    skipped_ids: List[str] = []
    errors: List[Dict[str, str]] = []

    for cid, node in nodes.items():
        if node.get("status") != "done" or node.get("archived"):
            continue
        comp_dt = parse_iso(node.get("completedAt"))
        if not comp_dt:
            continue
        elapsed = (now_dt - comp_dt).total_seconds() / 3600.0
        if not force and elapsed < buffer_hours:
            continue

        src = node.get("source") or "antigravity"

        # Verify against live backend (Antigravity ConversationService or Codex SQLite)
        if src == "codex":
            ok_get, cthread = get_codex_thread(cid)
            if ok_get and isinstance(cthread, dict):
                if cthread.get("archived"):
                    if not dry_run:
                        node["status"] = "archived"
                        node["archived"] = True
                        node["archivedAt"] = node.get("archivedAt") or cthread.get("archivedAt") or iso_now()
                        node["updatedAt"] = iso_now()
                    archived_ids.append(cid)
                    continue
                if cthread.get("isPinned"):
                    skipped_ids.append(cid)
                    continue
                remote_update_dt = parse_iso(cthread.get("updatedAt"))
                if remote_update_dt and (remote_update_dt - comp_dt) > timedelta(minutes=grace_minutes):
                    if not dry_run:
                        node["status"] = "in_progress"
                        node["completedAt"] = None
                        node["updatedAt"] = iso_now()
                        new_title = format_conversation_title("in_progress", node.get("title", ""), max_len)
                        node["formattedTitle"] = new_title
                        update_remote_by_source("codex", cid, title=new_title)
                    resumed_ids.append(cid)
                    continue
        else:
            ok_get, remote = get_remote_conversation(cid)
            if ok_get and isinstance(remote, dict):
                state = remote.get("state") or {}
                annotations = remote.get("annotations") or {}
                if annotations.get("archived"):
                    # Already manually archived by user
                    if not dry_run:
                        node["status"] = "archived"
                        node["archived"] = True
                        node["archivedAt"] = node.get("archivedAt") or iso_now()
                        node["updatedAt"] = iso_now()
                    archived_ids.append(cid)
                    continue
                if state.get("runState") == "RUN_STATE_RUNNING":
                    skipped_ids.append(cid)
                    continue
                remote_update_dt = parse_iso(state.get("updateTime"))
                # If conversation had new activity after completedAt + grace period, cancel auto-archive
                if remote_update_dt and (remote_update_dt - comp_dt) > timedelta(minutes=grace_minutes):
                    if not dry_run:
                        node["status"] = "in_progress"
                        node["completedAt"] = None
                        node["updatedAt"] = iso_now()
                        new_title = format_conversation_title("in_progress", node.get("title", ""), max_len)
                        node["formattedTitle"] = new_title
                        update_remote_conversation(cid, title=new_title)
                    resumed_ids.append(cid)
                    continue

        # Ready to archive!
        if dry_run:
            archived_ids.append(cid)
            continue

        final_title = format_conversation_title("archived", node.get("title", ""), max_len)
        ok_upd, resp = update_remote_by_source(src, cid, title=final_title, archived=True)
        if ok_upd:
            node["status"] = "archived"
            node["archived"] = True
            node["archivedAt"] = iso_now()
            node["updatedAt"] = iso_now()
            node["formattedTitle"] = final_title
            node.setdefault("timeline", []).append(
                {
                    "at": iso_now(),
                    "status": "archived",
                    "summary": f"超过 {buffer_hours:g} 小时缓冲期无新交互，已自动归档封存。",
                }
            )
            archived_ids.append(cid)
        else:
            errors.append({"conversationId": cid, "error": str(resp.get("error", "unknown"))})

    if not dry_run:
        data["lastSweepAt"] = iso_now()
        save_data(data)
        regenerate_views(data, cfg)

    return {
        "dryRun": dry_run,
        "bufferHours": buffer_hours,
        "archived": archived_ids,
        "resumed": resumed_ids,
        "skipped": skipped_ids,
        "errors": errors,
    }


def should_run_throttled_sweep(data: Dict[str, Any], cfg: Dict[str, Any]) -> bool:
    last_dt = parse_iso(data.get("lastSweepAt"))
    if not last_dt:
        return True
    interval_min = float(cfg.get("sweepIntervalMinutes", 15))
    return (now_utc() - last_dt) >= timedelta(minutes=interval_min)


def cmd_sync(args: argparse.Namespace) -> int:
    source = resolve_source(getattr(args, "source", "auto"))
    workspace_path = args.workspace or os.getcwd()

    if source == "codex":
        cid = args.conversation_id or infer_codex_thread_id(workspace_path)
    else:
        cid = args.conversation_id or os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()

    if not cid:
        print(json.dumps({"ok": False, "error": "Missing conversation_id", "source": source}, ensure_ascii=False))
        return 1

    codex_thread: Optional[Dict[str, Any]] = None
    if source == "codex":
        ok_ct, ct_info = get_codex_thread(cid)
        if ok_ct:
            codex_thread = ct_info
            if not args.workspace and ct_info.get("cwd"):
                workspace_path = ct_info["cwd"]

    project_id = args.project_id or (
        (codex_thread or {}).get("projectId", "")
        if source == "codex"
        else os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()
    )
    project_name = (
        args.project_name
        or (codex_thread or {}).get("projectName", "")
        or infer_project_name(workspace_path, project_id)
    )
    status = args.status
    if status not in STATUS_META:
        print(json.dumps({"ok": False, "error": f"Invalid status: {status}"}, ensure_ascii=False))
        return 1

    cfg = load_config()
    now_str = iso_now()

    with FileLock(LOCK_FILE):
        data = load_data()
        nodes = data["nodes"]
        existing = nodes.get(cid)

        # Try fetching createTime from live backend if new node
        started_at = existing.get("startedAt") if existing else None
        if not started_at:
            if source == "codex":
                started_at = (codex_thread or {}).get("createdAt") or now_str
            else:
                ok_get, remote = get_remote_conversation(cid)
                if ok_get and isinstance(remote, dict):
                    started_at = (remote.get("metadata") or {}).get("createTime") or now_str
                else:
                    started_at = now_str

        node: Dict[str, Any] = existing if existing else {
            "conversationId": cid,
            "source": source,
            "projectId": project_id,
            "projectName": project_name,
            "workspacePath": workspace_path,
            "branch": args.branch or "主线任务",
            "parentId": args.parent_id or None,
            "title": args.title,
            "status": status,
            "startedAt": started_at,
            "updatedAt": now_str,
            "completedAt": None,
            "archivedAt": None,
            "archived": False,
            "summary": "",
            "implementation": "",
            "directionChanges": [],
            "timeline": [],
        }

        node["source"] = source
        node["projectId"] = project_id or node.get("projectId", "")
        node["projectName"] = project_name or node.get("projectName", "未分组项目")
        node["workspacePath"] = workspace_path or node.get("workspacePath", "")
        if args.branch:
            node["branch"] = args.branch
        if args.parent_id is not None:
            node["parentId"] = args.parent_id or None
        if args.title:
            node["title"] = args.title.strip()
        if args.summary:
            node["summary"] = args.summary.strip()
        if args.implementation:
            node["implementation"] = args.implementation.strip()

        if args.direction_change:
            dc_text = args.direction_change.strip()
            existing_dcs = node.setdefault("directionChanges", [])
            if not existing_dcs or existing_dcs[-1].get("note") != dc_text:
                existing_dcs.append({"at": now_str, "note": dc_text})

        prev_status = node.get("status")
        node["status"] = status
        node["updatedAt"] = now_str

        if status == "done":
            if prev_status != "done" or not node.get("completedAt"):
                node["completedAt"] = now_str
            node["archived"] = False
        elif status == "archived":
            node["completedAt"] = node.get("completedAt") or now_str
            node["archivedAt"] = now_str
            node["archived"] = True
        else:
            # Active again -> clear archive timer
            node["completedAt"] = None
            node["archived"] = False

        # Append timeline snapshot if meaningful change occurred
        tl = node.setdefault("timeline", [])
        snapshot = {
            "at": now_str,
            "status": status,
            "title": node["title"],
            "summary": args.summary.strip() if args.summary else "",
            "implementation": args.implementation.strip() if args.implementation else "",
            "directionChange": args.direction_change.strip() if args.direction_change else "",
        }
        if not tl or (
            tl[-1].get("status") != snapshot["status"]
            or tl[-1].get("title") != snapshot["title"]
            or (snapshot["summary"] and tl[-1].get("summary") != snapshot["summary"])
            or snapshot["directionChange"]
        ):
            tl.append(snapshot)

        formatted_title = format_conversation_title(status, node["title"], int(cfg.get("maxTitleLength", 42)))
        node["formattedTitle"] = formatted_title
        nodes[cid] = node

        title_updated = False
        title_error = None
        if not args.no_remote:
            ok_upd, resp = update_remote_by_source(
                source,
                cid,
                title=formatted_title,
                archived=True if status == "archived" else None,
            )
            title_updated = ok_upd
            if not ok_upd:
                title_error = resp.get("error")

        save_data(data)

        sweep_result = None
        if not args.no_sweep and should_run_throttled_sweep(data, cfg):
            sweep_result = sweep_archive_locked(data, cfg, dry_run=False)
        else:
            regenerate_views(data, cfg)

    out = {
        "ok": True,
        "source": source,
        "conversationId": cid,
        "formattedTitle": formatted_title,
        "titleUpdated": title_updated,
        "status": status,
        "markdownPath": str(MARKDOWN_FILE),
        "viewerPath": str(HTML_FILE),
    }
    if title_error:
        out["titleError"] = title_error
    if sweep_result:
        out["sweep"] = sweep_result
    print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_sweep(args: argparse.Namespace) -> int:
    cfg = load_config()
    with FileLock(LOCK_FILE):
        data = load_data()
        result = sweep_archive_locked(
            data,
            cfg,
            dry_run=args.dry_run,
            force=args.force,
            buffer_hours_override=args.buffer_hours,
        )
    print(json.dumps({"ok": True, **result}, ensure_ascii=False, indent=2))
    return 0


def cmd_render(_args: argparse.Namespace) -> int:
    cfg = load_config()
    with FileLock(LOCK_FILE):
        data = load_data()
        regenerate_views(data, cfg)
    print(
        json.dumps(
            {"ok": True, "markdownPath": str(MARKDOWN_FILE), "viewerPath": str(HTML_FILE)},
            ensure_ascii=False,
        )
    )
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    data = load_data()
    nodes = list(data.get("nodes", {}).values())
    if args.project:
        nodes = [n for n in nodes if args.project.lower() in (n.get("projectName") or "").lower()]
    if args.status:
        nodes = [n for n in nodes if n.get("status") == args.status]
    if getattr(args, "source", ""):
        target_src = args.source.lower()
        nodes = [n for n in nodes if (n.get("source") or "antigravity").lower() == target_src]
    nodes.sort(key=lambda x: x.get("updatedAt") or "", reverse=True)
    if args.json:
        print(json.dumps(nodes, ensure_ascii=False, indent=2))
        return 0
    if not nodes:
        print("暂无匹配的 Lifecycle 记录。")
        return 0
    for n in nodes:
        prefix = STATUS_META.get(n.get("status", ""), {}).get("prefix", "[?]")
        src_short = SOURCE_META.get(n.get("source") or "antigravity", {}).get("short", "AGY")
        print(f"{prefix} [{src_short}] [{n.get('projectName')}/{n.get('branch')}] {n.get('title')} ({n.get('conversationId')[:8]})")
    return 0


def cmd_codex_cleanup(args: argparse.Namespace) -> int:
    """Safely archive stale or test Codex top-level threads (fully reversible via `codex unarchive`)."""
    conn = _open_codex_db_ro()
    if not conn:
        print(json.dumps({"ok": False, "error": f"Codex state DB not found: {CODEX_STATE_DB}"}, ensure_ascii=False))
        return 1

    now_ts = now_utc().timestamp()
    cutoff_ts = now_ts - float(args.older_than_days) * 86400.0
    try:
        rows = conn.execute(
            """
            SELECT t.id, COALESCE(t.name, ''), COALESCE(t.title, ''), COALESCE(t.cwd, ''),
                   COALESCE(t.updated_at, 0),
                   (CASE WHEN COALESCE(t.is_pinned, 0) = 1 OR lower(COALESCE(ts.name, '')) = 'pinned' THEN 1 ELSE 0 END),
                   COALESCE(p.name, '')
            FROM threads t
            LEFT JOIN projects p ON t.project_id = p.id
            LEFT JOIN thread_sections ts ON t.thread_section_id = ts.id
            WHERE t.archived = 0
              AND COALESCE(t.agent_path, '') = ''
              AND COALESCE(t.attached_thread_parent_id, '') = ''
              AND lower(COALESCE(t.source, '')) NOT LIKE '%subagent%'
              AND t.id NOT IN (SELECT child_thread_id FROM thread_spawn_edges)
            ORDER BY t.updated_at ASC
            """
        ).fetchall()
    finally:
        conn.close()

    candidates: List[Dict[str, Any]] = []
    skipped_pinned = 0
    kept_recent = 0

    for tid, name, title, cwd, updated_at, is_pinned, proj_name in rows:
        if is_pinned and not args.include_pinned:
            skipped_pinned += 1
            continue
        display_title = (name or title or "").strip()
        norm_title = display_title.lower().rstrip(".!。！")
        is_test = bool(args.include_test_threads and norm_title in TEST_THREAD_TITLES)
        is_stale = updated_at < cutoff_ts
        if not (is_stale or is_test):
            kept_recent += 1
            continue
        reason = "test_thread" if (is_test and not is_stale) else f"inactive>{args.older_than_days:g}d"
        candidates.append({
            "id": tid,
            "title": display_title[:60],
            "project": proj_name or (Path(cwd).name if cwd else "-"),
            "updatedAt": datetime.fromtimestamp(updated_at, tz=timezone.utc).isoformat().replace("+00:00", "Z") if updated_at else "",
            "reason": reason,
        })

    if args.limit and args.limit > 0:
        candidates = candidates[: args.limit]

    archived: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []

    if args.dry_run:
        out = {
            "ok": True,
            "dryRun": True,
            "olderThanDays": args.older_than_days,
            "totalActiveTopLevel": len(rows),
            "candidateCount": len(candidates),
            "keptRecent": kept_recent,
            "skippedPinned": skipped_pinned,
            "sample": candidates[-10:],
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    archived_id_list, errors = codex_archive_threads_batch([c["id"] for c in candidates])
    archived_set = set(archived_id_list)
    archived = [c for c in candidates if c["id"] in archived_set]

    # Write reversible audit log under DATA_DIR
    ensure_dirs()
    log_path = DATA_DIR / "codex_cleanup_log.json"
    log_entry = {
        "at": iso_now(),
        "olderThanDays": args.older_than_days,
        "includeTestThreads": bool(args.include_test_threads),
        "archivedCount": len(archived),
        "errorCount": len(errors),
        "archivedIds": [x["id"] for x in archived],
    }
    try:
        prev = json.loads(log_path.read_text(encoding="utf-8")) if log_path.exists() else []
        if not isinstance(prev, list):
            prev = []
    except Exception:
        prev = []
    prev.append(log_entry)
    log_path.write_text(json.dumps(prev[-20:], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    out = {
        "ok": len(errors) == 0,
        "dryRun": False,
        "olderThanDays": args.older_than_days,
        "totalActiveTopLevelBefore": len(rows),
        "archivedCount": len(archived),
        "keptRecent": kept_recent,
        "skippedPinned": skipped_pinned,
        "errorCount": len(errors),
        "errors": errors[:10],
        "auditLog": str(log_path),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if not errors else 1


def cmd_codex_bootstrap(args: argparse.Namespace) -> int:
    """Import currently active Codex top-level threads into the shared Lifecycle Tree and tag their sidebar titles."""
    conn = _open_codex_db_ro()
    if not conn:
        print(json.dumps({"ok": False, "error": f"Codex state DB not found: {CODEX_STATE_DB}"}, ensure_ascii=False))
        return 1

    try:
        rows = conn.execute(
            """
            SELECT t.id, COALESCE(t.name, ''), COALESCE(t.title, ''), COALESCE(t.cwd, ''),
                   COALESCE(t.created_at, 0), COALESCE(t.updated_at, 0),
                   (CASE WHEN COALESCE(t.is_pinned, 0) = 1 OR lower(COALESCE(ts.name, '')) = 'pinned' THEN 1 ELSE 0 END),
                   COALESCE(t.project_id, ''), COALESCE(p.name, '')
            FROM threads t
            LEFT JOIN projects p ON t.project_id = p.id
            LEFT JOIN thread_sections ts ON t.thread_section_id = ts.id
            WHERE t.archived = 0
              AND COALESCE(t.agent_path, '') = ''
              AND COALESCE(t.attached_thread_parent_id, '') = ''
              AND lower(COALESCE(t.source, '')) NOT LIKE '%subagent%'
              AND t.id NOT IN (SELECT child_thread_id FROM thread_spawn_edges)
            ORDER BY t.updated_at DESC
            """
        ).fetchall()
    finally:
        conn.close()

    cfg = load_config()
    max_len = int(cfg.get("maxTitleLength", 0))
    now_dt = now_utc()
    now_ts = now_dt.timestamp()
    active_cutoff_ts = now_ts - float(args.active_hours) * 3600.0

    def _ts_to_iso(ts: int) -> str:
        if not ts:
            return iso_now()
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")

    rename_batch: List[Tuple[str, str]] = []
    imported = 0
    skipped_existing = 0

    with FileLock(LOCK_FILE):
        data = load_data()
        nodes = data["nodes"]

        for tid, name, title, cwd, created_at, updated_at, is_pinned, project_id, proj_name in rows:
            existing = nodes.get(tid)
            if existing and not args.force:
                skipped_existing += 1
                continue

            raw_title = (name or title or "未命名会话").strip().splitlines()[0][:60]
            status = "in_progress" if (is_pinned or updated_at >= active_cutoff_ts) else "todo"
            formatted_title = format_conversation_title(status, raw_title, max_len)
            clean_title = formatted_title[len(STATUS_META[status]["prefix"]):].strip()
            resolved_proj = proj_name or infer_project_name(cwd, project_id)

            started_iso = _ts_to_iso(created_at)
            updated_iso = _ts_to_iso(updated_at)

            nodes[tid] = {
                "conversationId": tid,
                "source": "codex",
                "projectId": project_id,
                "projectName": resolved_proj,
                "workspacePath": cwd,
                "branch": "Codex会话",
                "parentId": None,
                "title": clean_title,
                "formattedTitle": formatted_title,
                "status": status,
                "startedAt": started_iso,
                "updatedAt": updated_iso,
                "completedAt": None,
                "archivedAt": None,
                "archived": False,
                "summary": "从 Codex 活跃会话初始化纳管，后续对话结束将自动更新具体进展与实现摘要。",
                "implementation": "",
                "directionChanges": [],
                "timeline": [
                    {
                        "at": updated_iso,
                        "status": status,
                        "title": clean_title,
                        "summary": "初始化纳管至跨端 Task Lifecycle 演进树",
                        "implementation": "",
                        "directionChange": "",
                    }
                ],
            }
            imported += 1
            if not args.no_remote and name != formatted_title:
                rename_batch.append((tid, formatted_title))

        renamed_ids: List[str] = []
        rename_errors: List[Dict[str, str]] = []
        if rename_batch and not args.dry_run:
            renamed_ids, rename_errors = codex_set_thread_names_batch(rename_batch)

        if not args.dry_run:
            save_data(data)
            regenerate_views(data, cfg)

    print(
        json.dumps(
            {
                "ok": len(rename_errors) == 0,
                "dryRun": bool(args.dry_run),
                "totalActiveThreads": len(rows),
                "imported": imported,
                "skippedExisting": skipped_existing,
                "renamedCount": len(renamed_ids),
                "renameErrorCount": len(rename_errors),
                "renameErrors": rename_errors[:10],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0 if not rename_errors else 1


def cmd_open(_args: argparse.Namespace) -> int:
    cfg = load_config()
    with FileLock(LOCK_FILE):
        data = load_data()
        regenerate_views(data, cfg)
    if sys.platform == "darwin":
        subprocess.run(["open", str(HTML_FILE)], check=False)
    print(json.dumps({"ok": True, "viewerPath": str(HTML_FILE), "markdownPath": str(MARKDOWN_FILE)}, ensure_ascii=False))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Antigravity Task Lifecycle Manager")
    sub = p.add_subparsers(dest="command", required=True)

    s_sync = sub.add_parser("sync", help="Update dynamic title and lifecycle node")
    s_sync.add_argument("--source", default="auto", choices=["auto", "antigravity", "codex"])
    s_sync.add_argument("--conversation-id", default="")
    s_sync.add_argument("--project-id", default="")
    s_sync.add_argument("--project-name", default="")
    s_sync.add_argument("--workspace", default="")
    s_sync.add_argument("--branch", default="")
    s_sync.add_argument("--parent-id", default=None)
    s_sync.add_argument("--status", required=True, choices=list(STATUS_META.keys()))
    s_sync.add_argument("--title", required=True)
    s_sync.add_argument("--summary", default="")
    s_sync.add_argument("--implementation", default="")
    s_sync.add_argument("--direction-change", default="")
    s_sync.add_argument("--no-remote", action="store_true")
    s_sync.add_argument("--no-sweep", action="store_true")
    s_sync.set_defaults(func=cmd_sync)

    s_sweep = sub.add_parser("sweep", help="Run 24h buffered auto-archive sweep")
    s_sweep.add_argument("--dry-run", action="store_true")
    s_sweep.add_argument("--force", action="store_true")
    s_sweep.add_argument("--buffer-hours", type=float, default=None)
    s_sweep.set_defaults(func=cmd_sweep)

    s_render = sub.add_parser("render", help="Regenerate LIFECYCLE.md and viewer.html")
    s_render.set_defaults(func=cmd_render)

    s_list = sub.add_parser("list", help="List tracked lifecycle nodes")
    s_list.add_argument("--project", default="")
    s_list.add_argument("--status", default="")
    s_list.add_argument("--source", default="", choices=["", "antigravity", "codex"])
    s_list.add_argument("--json", action="store_true")
    s_list.set_defaults(func=cmd_list)

    s_open = sub.add_parser("open", help="Open interactive HTML lifecycle tree viewer")
    s_open.set_defaults(func=cmd_open)

    s_cleanup = sub.add_parser("codex-cleanup", help="Batch-archive stale or test Codex threads (reversible)")
    s_cleanup.add_argument("--older-than-days", type=float, default=7.0)
    s_cleanup.add_argument("--include-test-threads", action="store_true")
    s_cleanup.add_argument("--include-pinned", action="store_true")
    s_cleanup.add_argument("--limit", type=int, default=0)
    s_cleanup.add_argument("--dry-run", action="store_true")
    s_cleanup.set_defaults(func=cmd_codex_cleanup)

    s_boot = sub.add_parser("codex-bootstrap", help="Import active Codex threads into Lifecycle Tree and add status icons")
    s_boot.add_argument("--active-hours", type=float, default=48.0)
    s_boot.add_argument("--force", action="store_true")
    s_boot.add_argument("--no-remote", action="store_true")
    s_boot.add_argument("--dry-run", action="store_true")
    s_boot.set_defaults(func=cmd_codex_bootstrap)

    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
