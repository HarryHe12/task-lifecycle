#!/usr/bin/env python3
"""
Task Lifecycle Engine for Antigravity & Codex
- Dynamically updates conversation titles via ConversationService / Codex app-server
- Maintains a centralized, cross-project Lifecycle Tree (JSON + Markdown + Interactive HTML)
- Supports short-lock concurrency, background buffered auto-archiving, two-way reconciliation,
  cold archive compaction, parent discovery, and OS-native scheduled sweeps (zero third-party deps)
"""

from __future__ import annotations

import argparse
import html
import json
import os
import plistlib
import queue
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore[assignment]

DATA_DIR = Path(os.environ.get("TASK_LIFECYCLE_DATA_DIR", Path.home() / ".gemini" / "antigravity" / "lifecycle"))
DATA_FILE = DATA_DIR / "data.json"
CONFIG_FILE = DATA_DIR / "config.json"
MARKDOWN_FILE = DATA_DIR / "LIFECYCLE.md"
HTML_FILE = DATA_DIR / "viewer.html"
LOCK_FILE = DATA_DIR / ".lifecycle.lock"
SWEEP_LOCK_FILE = DATA_DIR / ".sweep.lock"
ARCHIVE_DIR = DATA_DIR / "archive"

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

TRIVIAL_INPUTS = {
    "好",
    "好的",
    "行",
    "可以",
    "ok",
    "okay",
    "谢谢",
    "收到",
    "明白",
    "嗯",
    "嗯嗯",
    "继续",
    "thanks",
    "thx",
    "好的谢谢",
    "辛苦",
    "辛苦了",
    "没问题",
    "赞",
    "nice",
    "cool",
    "got it",
    "sure",
    "yes",
    "yep",
}

DEFAULT_CONFIG: Dict[str, Any] = {
    "bufferHours": 24,
    "sweepIntervalMinutes": 15,
    "resumeGraceMinutes": 5,
    "maxTitleLength": 42,
    "titleLanguage": "zh",
    "stopHookMode": "strict",
    "asyncHookCommand": "",
    "asyncSweep": True,
    "lazyHtmlRender": False,
    "archiveRetentionDays": 90,
    "trivialInputs": [],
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


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(content)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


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
        atomic_write_text(CONFIG_FILE, json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
    return cfg


def load_data() -> Dict[str, Any]:
    ensure_dirs()
    default_data: Dict[str, Any] = {"version": 1, "lastSweepAt": None, "nodes": {}, "ignored": {}}
    if not DATA_FILE.exists():
        return default_data
    try:
        data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return default_data
        data.setdefault("version", 1)
        data.setdefault("lastSweepAt", None)
        if not isinstance(data.get("nodes"), dict):
            data["nodes"] = {}
        if not isinstance(data.get("ignored"), dict):
            data["ignored"] = {}
        return data
    except Exception:
        return default_data


def save_data(data: Dict[str, Any]) -> None:
    ensure_dirs()
    data.setdefault("version", 1)
    data.setdefault("lastSweepAt", None)
    data.setdefault("nodes", {})
    data.setdefault("ignored", {})
    atomic_write_text(DATA_FILE, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


class FileLock:
    """Cross-platform advisory file lock supporting blocking and non-blocking modes."""

    def __init__(self, path: Path, blocking: bool = True):
        self.path = path
        self.blocking = blocking
        self.fp = None

    def __enter__(self):
        ensure_dirs()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fp = open(self.path, "a+", encoding="utf-8")
        try:
            if fcntl is not None:
                flags = fcntl.LOCK_EX if self.blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(self.fp.fileno(), flags)
            elif msvcrt is not None:
                self.fp.seek(0)
                mode = msvcrt.LK_LOCK if self.blocking else msvcrt.LK_NBLCK
                msvcrt.locking(self.fp.fileno(), mode, 1)
        except OSError as e:
            self.fp.close()
            self.fp = None
            if not self.blocking:
                raise BlockingIOError(f"Lock already held: {self.path}") from e
            raise
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.fp:
            try:
                if fcntl is not None:
                    fcntl.flock(self.fp.fileno(), fcntl.LOCK_UN)
                elif msvcrt is not None:
                    self.fp.seek(0)
                    msvcrt.locking(self.fp.fileno(), msvcrt.LK_UNLCK, 1)
            finally:
                self.fp.close()
                self.fp = None


def strip_conversation_prefix(title: str) -> str:
    clean = (title or "").strip()
    all_prefixes = [m["prefix"] for m in STATUS_META.values()] + list(LEGACY_PREFIXES)
    changed = True
    while changed:
        changed = False
        for p in all_prefixes:
            if clean.startswith(p):
                clean = clean[len(p):].strip()
                changed = True
    return clean


def format_conversation_title(status: str, title: str, max_len: int = 0) -> str:
    meta = STATUS_META.get(status, STATUS_META["in_progress"])
    prefix = meta["prefix"]
    clean = strip_conversation_prefix(title)
    if max_len and max_len > 0 and len(clean) > max_len:
        clean = clean[: max(1, max_len - 1)].rstrip() + "…"
    return f"{prefix} {clean}" if clean else prefix


def is_trivial_turn(text: Optional[str], extra_trivial: Optional[List[str]] = None) -> bool:
    clean = (text or "").strip().lower().rstrip("。！!~～,，. ")
    if not clean:
        return True
    trivial_set = set(TRIVIAL_INPUTS)
    if extra_trivial:
        for item in extra_trivial:
            norm = str(item).strip().lower().rstrip("。！!~～,，. ")
            if norm:
                trivial_set.add(norm)
    if clean in trivial_set:
        return True
    tokens = [t for t in re.split(r"[\s,，、;；]+", clean) if t]
    return bool(tokens and len(tokens) <= 3 and all(t in trivial_set for t in tokens))


def infer_project_name(workspace_path: Optional[str], project_id: Optional[str]) -> str:
    if workspace_path:
        p = Path(workspace_path.rstrip("/\\"))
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


def resolve_codex_state_db(db_path: Optional[Path] = None) -> Path:
    if db_path is not None:
        return Path(db_path)
    env_db = os.environ.get("CODEX_STATE_DB", "").strip()
    if env_db:
        return Path(env_db)
    # Honor explicit module-level monkeypatch of CODEX_STATE_DB in callers/tests
    default_module_db = CODEX_HOME / "state_5.sqlite"
    if CODEX_STATE_DB != default_module_db:
        return CODEX_STATE_DB

    codex_home = Path(os.environ.get("CODEX_HOME", str(CODEX_HOME)))
    if codex_home.exists():
        candidates: List[Tuple[int, Path]] = []
        for entry in codex_home.iterdir():
            m = re.fullmatch(r"state_(\d+)\.sqlite", entry.name)
            if m and entry.is_file():
                candidates.append((int(m.group(1)), entry))
        if candidates:
            candidates.sort(key=lambda item: item[0], reverse=True)
            return candidates[0][1]
    return codex_home / "state_5.sqlite"


def _open_codex_db_ro(db_path: Optional[Path] = None) -> Optional[sqlite3.Connection]:
    p = resolve_codex_state_db(db_path)
    if not p.exists():
        return None
    try:
        return sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=1.0)
    except Exception:
        return None


def _sqlite_tables(conn: sqlite3.Connection) -> Set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {str(r[0]) for r in rows}


def _sqlite_columns(conn: sqlite3.Connection, table: str) -> Set[str]:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table):
        return set()
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {str(r[1]) for r in rows}


def _query_codex_threads(
    conn: sqlite3.Connection,
    *,
    thread_id: Optional[str] = None,
    only_active: bool = False,
    only_top_level: bool = False,
    order_by: str = "",
    limit: int = 0,
) -> List[Dict[str, Any]]:
    tables = _sqlite_tables(conn)
    if "threads" not in tables:
        return []
    t_cols = _sqlite_columns(conn, "threads")
    if "id" not in t_cols:
        return []

    has_projects = "projects" in tables and "project_id" in t_cols
    p_cols = _sqlite_columns(conn, "projects") if has_projects else set()
    has_sections = "thread_sections" in tables and "thread_section_id" in t_cols
    ts_cols = _sqlite_columns(conn, "thread_sections") if has_sections else set()
    has_spawn_edges = "thread_spawn_edges" in tables and "child_thread_id" in _sqlite_columns(conn, "thread_spawn_edges")

    def t_col(name: str, default_sql: str) -> str:
        return f"COALESCE(t.{name}, {default_sql})" if name in t_cols else default_sql

    select_fields = [
        "t.id",
        t_col("name", "''"),
        t_col("title", "''"),
        t_col("cwd", "''"),
        t_col("created_at", "0"),
        t_col("updated_at", "0"),
        t_col("archived", "0"),
        t_col("archived_at", "0"),
        t_col("is_pinned", "0"),
        t_col("project_id", "''"),
        "COALESCE(p.name, '')" if (has_projects and "name" in p_cols) else "''",
        "COALESCE(ts.name, '')" if (has_sections and "name" in ts_cols) else "''",
        t_col("source", "''"),
        t_col("agent_path", "''"),
        t_col("attached_thread_parent_id", "''"),
    ]

    joins: List[str] = []
    if has_projects and "id" in p_cols:
        joins.append("LEFT JOIN projects p ON t.project_id = p.id")
    if has_sections and "id" in ts_cols:
        joins.append("LEFT JOIN thread_sections ts ON t.thread_section_id = ts.id")

    where_clauses: List[str] = []
    params: List[Any] = []
    if thread_id is not None:
        where_clauses.append("t.id = ?")
        params.append(thread_id)
    if only_active and "archived" in t_cols:
        where_clauses.append("COALESCE(t.archived, 0) = 0")
    if only_top_level:
        if "agent_path" in t_cols:
            where_clauses.append("COALESCE(t.agent_path, '') = ''")
        if "attached_thread_parent_id" in t_cols:
            where_clauses.append("COALESCE(t.attached_thread_parent_id, '') = ''")
        if "source" in t_cols:
            where_clauses.append("lower(COALESCE(t.source, '')) NOT LIKE '%subagent%'")
        if has_spawn_edges:
            where_clauses.append("t.id NOT IN (SELECT child_thread_id FROM thread_spawn_edges)")

    sql = f"SELECT {', '.join(select_fields)} FROM threads t"
    if joins:
        sql += " " + " ".join(joins)
    if where_clauses:
        sql += " WHERE " + " AND ".join(where_clauses)
    if order_by and ("updated_at" in t_cols or "created_at" in t_cols):
        sql += f" ORDER BY {order_by}"
    if limit > 0:
        sql += f" LIMIT {int(limit)}"

    def _ts_to_iso(ts: Optional[int]) -> Optional[str]:
        if not ts:
            return None
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")

    rows = conn.execute(sql, params).fetchall()
    out: List[Dict[str, Any]] = []
    for row in rows:
        (
            tid,
            name,
            title,
            cwd,
            created_at,
            updated_at,
            archived,
            archived_at,
            is_pinned,
            project_id,
            project_name,
            section_name,
            src_col,
            agent_path,
            attached_parent,
        ) = row
        out.append(
            {
                "id": tid,
                "name": name or "",
                "title": title or "",
                "cwd": cwd or "",
                "createdAtTs": int(created_at or 0),
                "updatedAtTs": int(updated_at or 0),
                "createdAt": _ts_to_iso(created_at),
                "updatedAt": _ts_to_iso(updated_at),
                "archived": bool(archived),
                "archivedAt": _ts_to_iso(archived_at),
                "isPinned": bool(is_pinned) or (str(section_name or "").lower() == "pinned"),
                "projectId": project_id or "",
                "projectName": project_name or "",
                "sourceCol": src_col or "",
                "agentPath": agent_path or "",
                "attachedParent": attached_parent or "",
            }
        )
    return out


def is_codex_subagent_thread(thread_id: str, db_path: Optional[Path] = None) -> bool:
    if not thread_id:
        return False
    conn = _open_codex_db_ro(db_path)
    if not conn:
        return False
    try:
        tables = _sqlite_tables(conn)
        rows = _query_codex_threads(conn, thread_id=thread_id, limit=1)
        if rows:
            r = rows[0]
            if (
                "subagent" in r["sourceCol"].lower()
                or r["agentPath"].strip() != ""
                or r["attachedParent"].strip() != ""
            ):
                return True
        if "thread_spawn_edges" in tables and "child_thread_id" in _sqlite_columns(conn, "thread_spawn_edges"):
            if conn.execute(
                "SELECT 1 FROM thread_spawn_edges WHERE child_thread_id = ? LIMIT 1",
                (thread_id,),
            ).fetchone():
                return True
    except Exception:
        return False
    finally:
        conn.close()
    return False


def get_codex_thread(thread_id: str, db_path: Optional[Path] = None) -> Tuple[bool, Dict[str, Any]]:
    if not thread_id:
        return False, {"error": "Missing thread_id"}
    resolved_db = resolve_codex_state_db(db_path)
    conn = _open_codex_db_ro(resolved_db)
    if not conn:
        return False, {"error": f"Codex state DB not found: {resolved_db}"}
    try:
        rows = _query_codex_threads(conn, thread_id=thread_id, limit=1)
        if not rows:
            return False, {"error": f"Codex thread not found: {thread_id}"}
        r = rows[0]
        return True, {
            "id": r["id"],
            "name": r["name"],
            "title": r["title"],
            "cwd": r["cwd"],
            "createdAt": r["createdAt"],
            "updatedAt": r["updatedAt"],
            "archived": r["archived"],
            "archivedAt": r["archivedAt"],
            "isPinned": r["isPinned"],
            "projectId": r["projectId"],
            "projectName": r["projectName"],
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
        target_cwd = os.path.realpath(cwd) if cwd else ""
        rows = _query_codex_threads(
            conn,
            only_active=True,
            only_top_level=True,
            order_by="t.updated_at DESC",
            limit=40,
        )
        if target_cwd:
            for r in rows:
                r_cwd = r.get("cwd") or ""
                if r_cwd and os.path.realpath(r_cwd) == target_cwd:
                    return r["id"]
        return rows[0]["id"] if rows else ""
    except Exception:
        return ""
    finally:
        conn.close()


class _CodexAppServerClient:
    """Timeout-safe JSON-RPC stdio client for `codex app-server --stdio`."""

    def __init__(self, codex_bin: str):
        self.proc = subprocess.Popen(
            [codex_bin, "app-server", "--stdio"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self._stdout_queue: "queue.Queue[Optional[str]]" = queue.Queue()
        self._stderr_tail: deque[str] = deque(maxlen=10)
        self._stdout_thread = threading.Thread(target=self._read_stdout, daemon=True)
        self._stderr_thread = threading.Thread(target=self._read_stderr, daemon=True)
        self._stdout_thread.start()
        self._stderr_thread.start()

    def _read_stdout(self) -> None:
        assert self.proc.stdout is not None
        try:
            for line in iter(self.proc.stdout.readline, ""):
                self._stdout_queue.put(line)
        except Exception:
            pass
        finally:
            self._stdout_queue.put(None)

    def _read_stderr(self) -> None:
        assert self.proc.stderr is not None
        try:
            for line in iter(self.proc.stderr.readline, ""):
                stripped = line.strip()
                if stripped:
                    self._stderr_tail.append(stripped)
        except Exception:
            pass

    def notify(self, method: str, params: Dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": method, "params": params}, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def rpc(self, req_id: int, method: str, params: Dict[str, Any], timeout: float) -> Optional[Dict[str, Any]]:
        assert self.proc.stdin is not None
        msg = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
        self.proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

        deadline = time.monotonic() + max(0.05, float(timeout))
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"codex app-server RPC timed out after {timeout:g}s ({method})")
            try:
                line = self._stdout_queue.get(timeout=remaining)
            except queue.Empty as e:
                raise TimeoutError(f"codex app-server RPC timed out after {timeout:g}s ({method})") from e
            if line is None:
                return None
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if isinstance(obj, dict) and obj.get("id") == req_id:
                return obj

    def stderr_summary(self) -> str:
        return " | ".join(self._stderr_tail)

    def close(self) -> None:
        if self.proc.stdin:
            try:
                self.proc.stdin.close()
            except Exception:
                pass
        if self.proc.poll() is None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=2)
            except Exception:
                try:
                    self.proc.kill()
                    self.proc.wait(timeout=2)
                except Exception:
                    pass
        for pipe in (self.proc.stdout, self.proc.stderr):
            if pipe:
                try:
                    pipe.close()
                except Exception:
                    pass


def codex_set_thread_name(thread_id: str, name: str, timeout: int = 10) -> Tuple[bool, Dict[str, Any]]:
    codex_bin = find_codex_bin()
    if not codex_bin:
        return False, {"error": "codex CLI binary not found"}
    client: Optional[_CodexAppServerClient] = None
    deadline = time.monotonic() + max(0.1, float(timeout))
    try:
        client = _CodexAppServerClient(codex_bin)
        init_resp = client.rpc(
            1,
            "initialize",
            {"clientInfo": {"name": "task-lifecycle", "version": "1.0.0"}, "capabilities": {}},
            timeout=max(0.05, deadline - time.monotonic()),
        )
        if not init_resp or "error" in init_resp:
            err_detail = client.stderr_summary()
            return False, {"error": f"app-server initialize failed: {init_resp or err_detail}"}

        client.notify("initialized", {})

        resp = client.rpc(
            2,
            "thread/name/set",
            {"threadId": thread_id, "name": name},
            timeout=max(0.05, deadline - time.monotonic()),
        )
        if not resp:
            return False, {"error": "empty response from codex app-server"}
        if "error" in resp:
            return False, {"error": str(resp["error"])}
        return True, resp.get("result") or {}
    except Exception as e:
        return False, {"error": str(e)}
    finally:
        if client:
            client.close()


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


def codex_set_thread_names_batch(items: List[Tuple[str, str]], timeout: int = 30) -> Tuple[List[str], List[Dict[str, str]]]:
    """Batch-update Codex thread sidebar names over a single app-server stdio session."""
    if not items:
        return [], []
    codex_bin = find_codex_bin()
    if not codex_bin:
        return [], [{"id": tid, "error": "codex CLI binary not found"} for tid, _ in items]

    updated: List[str] = []
    errors: List[Dict[str, str]] = []
    client: Optional[_CodexAppServerClient] = None
    per_call_timeout = max(2.0, min(10.0, float(timeout)))
    try:
        client = _CodexAppServerClient(codex_bin)
        init_resp = client.rpc(
            1,
            "initialize",
            {"clientInfo": {"name": "task-lifecycle-batch-rename", "version": "1.0.0"}, "capabilities": {}},
            timeout=per_call_timeout,
        )
        if not init_resp or "error" in init_resp:
            return [], [{"id": tid, "error": f"app-server init failed: {init_resp}"} for tid, _ in items]

        client.notify("initialized", {})

        for idx, (tid, new_name) in enumerate(items, start=2):
            resp = client.rpc(idx, "thread/name/set", {"threadId": tid, "name": new_name}, timeout=per_call_timeout)
            if resp and "error" not in resp:
                updated.append(tid)
            else:
                errors.append({"id": tid, "error": str((resp or {}).get("error") or "empty response")})
    except Exception as e:
        done_set = set(updated) | {x["id"] for x in errors}
        for tid, _ in items:
            if tid not in done_set:
                errors.append({"id": tid, "error": str(e)})
    finally:
        if client:
            client.close()
    return updated, errors


def codex_archive_threads_batch(thread_ids: List[str], timeout: int = 60) -> Tuple[List[str], List[Dict[str, str]]]:
    """Batch-archive Codex threads over a single app-server stdio session (reversible via `codex unarchive`)."""
    if not thread_ids:
        return [], []
    codex_bin = find_codex_bin()
    if not codex_bin:
        return [], [{"id": tid, "error": "codex CLI binary not found"} for tid in thread_ids]

    archived: List[str] = []
    errors: List[Dict[str, str]] = []
    client: Optional[_CodexAppServerClient] = None
    per_call_timeout = max(2.0, min(15.0, float(timeout)))
    try:
        client = _CodexAppServerClient(codex_bin)
        init_resp = client.rpc(
            1,
            "initialize",
            {"clientInfo": {"name": "task-lifecycle-cleanup", "version": "1.0.0"}, "capabilities": {}},
            timeout=per_call_timeout,
        )
        if not init_resp or "error" in init_resp:
            return [], [{"id": tid, "error": f"app-server init failed: {init_resp}"} for tid in thread_ids]

        client.notify("initialized", {})

        for idx, tid in enumerate(thread_ids, start=2):
            resp = client.rpc(idx, "thread/archive", {"threadId": tid}, timeout=per_call_timeout)
            if resp and "error" not in resp:
                archived.append(tid)
            else:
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
        if client:
            client.close()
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


# --- Cold Archive Compaction & Views ---


def load_cold_nodes() -> Dict[str, Dict[str, Any]]:
    if not ARCHIVE_DIR.exists():
        return {}
    cold: Dict[str, Dict[str, Any]] = {}
    for shard in sorted(ARCHIVE_DIR.glob("*.json")):
        try:
            payload = json.loads(shard.read_text(encoding="utf-8"))
            if isinstance(payload, dict) and isinstance(payload.get("nodes"), dict):
                for cid, node in payload["nodes"].items():
                    if isinstance(node, dict):
                        cold[cid] = node
        except Exception:
            continue
    return cold


def load_merged_nodes(data: Dict[str, Any], include_cold: bool = True) -> Dict[str, Dict[str, Any]]:
    hot_nodes = data.get("nodes", {})
    if not include_cold:
        return dict(hot_nodes)
    merged = load_cold_nodes()
    merged.update(hot_nodes)
    return merged


def render_markdown(data: Dict[str, Any], cfg: Dict[str, Any]) -> str:
    nodes: Dict[str, Dict[str, Any]] = data.get("nodes", {})
    buffer_hours = cfg.get("bufferHours", DEFAULT_CONFIG["bufferHours"])
    now_dt = now_utc()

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

    def render_node(
        node: Dict[str, Any],
        children_map: Dict[str, List[Dict[str, Any]]],
        visited: Set[str],
        depth: int = 0,
    ) -> None:
        cid = node.get("conversationId", "")
        if cid in visited:
            return
        visited.add(cid)

        indent = "  " * depth
        status = node.get("status", "in_progress")
        prefix = STATUS_META.get(status, STATUS_META["in_progress"])["prefix"]
        title = node.get("title", "未命名任务")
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
            render_node(child, children_map, visited, depth + 1)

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
            visited: Set[str] = set()
            for root in roots:
                render_node(root, children_map, visited, 0)
            # Break any disconnected parentId cycles cleanly so no node is hidden
            remaining = sorted(
                [n for n in br_nodes if n.get("conversationId") not in visited],
                key=lambda x: x.get("updatedAt") or x.get("startedAt") or "",
                reverse=True,
            )
            for orphan in remaining:
                if orphan.get("conversationId") not in visited:
                    render_node(orphan, children_map, visited, 0)
            lines.append("")

    return "\n".join(lines) + "\n"


def render_html(data: Dict[str, Any], cfg: Dict[str, Any]) -> str:
    template_path = Path(__file__).resolve().parent / "viewer_template.html"
    payload = {
        "generatedAt": iso_now(),
        "bufferHours": cfg.get("bufferHours", DEFAULT_CONFIG["bufferHours"]),
        "nodes": list(data.get("nodes", {}).values()),
    }
    safe_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    if template_path.exists():
        tpl = template_path.read_text(encoding="utf-8")
        return tpl.replace("__LIFECYCLE_DATA_JSON__", safe_json)
    return (
        "<!doctype html><meta charset='utf-8'><title>Task Lifecycle</title>"
        f"<pre>{html.escape(json.dumps(payload, ensure_ascii=False, indent=2))}</pre>"
    )


def regenerate_views(data: Dict[str, Any], cfg: Dict[str, Any], force_html: bool = False) -> None:
    ensure_dirs()
    merged_data = dict(data)
    merged_data["nodes"] = load_merged_nodes(data, include_cold=True)
    md = render_markdown(merged_data, cfg)
    atomic_write_text(MARKDOWN_FILE, md)
    lazy_html = bool(cfg.get("lazyHtmlRender", DEFAULT_CONFIG["lazyHtmlRender"]))
    if force_html or not lazy_html:
        html_doc = render_html(merged_data, cfg)
        atomic_write_text(HTML_FILE, html_doc)


# --- Archive Sweep (Short-Lock + Legacy In-Place API) ---


def has_pending_archive_candidates(
    data: Dict[str, Any],
    cfg: Dict[str, Any],
    force: bool = False,
    buffer_hours_override: Optional[float] = None,
    source_filter: str = "all",
) -> bool:
    buffer_hours = float(
        buffer_hours_override
        if buffer_hours_override is not None
        else cfg.get("bufferHours", DEFAULT_CONFIG["bufferHours"])
    )
    now_dt = now_utc()
    for node in data.get("nodes", {}).values():
        if node.get("status") != "done" or node.get("archived"):
            continue
        src = node.get("source") or "antigravity"
        if source_filter not in ("", "all") and src != source_filter:
            continue
        comp_dt = parse_iso(node.get("completedAt"))
        if not comp_dt:
            continue
        elapsed = (now_dt - comp_dt).total_seconds() / 3600.0
        if force or elapsed >= buffer_hours:
            return True
    return False


def _evaluate_sweep_candidate(
    cid: str,
    snap: Dict[str, Any],
    buffer_hours: float,
    grace_minutes: float,
    max_len: int,
    dry_run: bool,
    use_legacy_agy_fn: bool = False,
) -> Dict[str, Any]:
    src = snap.get("source") or "antigravity"
    comp_dt = parse_iso(snap.get("completedAt"))
    assert comp_dt is not None

    if src == "codex":
        ok_get, cthread = get_codex_thread(cid)
        if ok_get and isinstance(cthread, dict):
            if cthread.get("archived"):
                return {
                    "action": "mark_archived_remote",
                    "archivedAt": snap.get("archivedAt") or cthread.get("archivedAt") or iso_now(),
                }
            if cthread.get("isPinned"):
                return {"action": "skip"}
            remote_update_dt = parse_iso(cthread.get("updatedAt"))
            if remote_update_dt and (remote_update_dt - comp_dt) > timedelta(minutes=grace_minutes):
                new_title = format_conversation_title("in_progress", snap.get("title", ""), max_len)
                if not dry_run:
                    update_remote_by_source("codex", cid, title=new_title)
                return {"action": "resume", "formattedTitle": new_title}
    else:
        ok_get, remote = get_remote_conversation(cid)
        if ok_get and isinstance(remote, dict):
            state = remote.get("state") or {}
            annotations = remote.get("annotations") or {}
            if annotations.get("archived"):
                return {"action": "mark_archived_remote", "archivedAt": snap.get("archivedAt") or iso_now()}
            if state.get("runState") == "RUN_STATE_RUNNING":
                return {"action": "skip"}
            remote_update_dt = parse_iso(state.get("updateTime"))
            if remote_update_dt and (remote_update_dt - comp_dt) > timedelta(minutes=grace_minutes):
                new_title = format_conversation_title("in_progress", snap.get("title", ""), max_len)
                if not dry_run:
                    if use_legacy_agy_fn:
                        update_remote_conversation(cid, title=new_title)
                    else:
                        update_remote_by_source("antigravity", cid, title=new_title)
                return {"action": "resume", "formattedTitle": new_title}

    if dry_run:
        return {"action": "dry_archive"}

    final_title = format_conversation_title("archived", snap.get("title", ""), max_len)
    if use_legacy_agy_fn and src != "codex":
        ok_upd, resp = update_remote_conversation(cid, title=final_title, archived=True)
    else:
        ok_upd, resp = update_remote_by_source(src, cid, title=final_title, archived=True)
    if ok_upd:
        return {"action": "archive", "formattedTitle": final_title, "bufferHours": buffer_hours}
    return {"action": "error", "error": str(resp.get("error", "unknown"))}


def _apply_sweep_outcome(node: Dict[str, Any], outcome: Dict[str, Any]) -> str:
    action = outcome["action"]
    now_str = iso_now()
    if action == "mark_archived_remote":
        node["status"] = "archived"
        node["archived"] = True
        node["archivedAt"] = outcome.get("archivedAt") or now_str
        node["updatedAt"] = now_str
        return "archived"
    if action == "resume":
        node["status"] = "in_progress"
        node["completedAt"] = None
        node["updatedAt"] = now_str
        node["formattedTitle"] = outcome["formattedTitle"]
        return "resumed"
    if action == "archive":
        node["status"] = "archived"
        node["archived"] = True
        node["archivedAt"] = now_str
        node["updatedAt"] = now_str
        node["formattedTitle"] = outcome["formattedTitle"]
        buf_h = outcome.get("bufferHours", 24)
        node.setdefault("timeline", []).append(
            {
                "at": now_str,
                "status": "archived",
                "summary": f"超过 {buf_h:g} 小时缓冲期无新交互，已自动归档封存。",
            }
        )
        return "archived"
    return action


def sweep_archive_locked(
    data: Dict[str, Any],
    cfg: Dict[str, Any],
    dry_run: bool = False,
    force: bool = False,
    buffer_hours_override: Optional[float] = None,
    source_filter: str = "all",
) -> Dict[str, Any]:
    buffer_hours = float(
        buffer_hours_override
        if buffer_hours_override is not None
        else cfg.get("bufferHours", DEFAULT_CONFIG["bufferHours"])
    )
    grace_minutes = float(cfg.get("resumeGraceMinutes", DEFAULT_CONFIG["resumeGraceMinutes"]))
    max_len = int(cfg.get("maxTitleLength", DEFAULT_CONFIG["maxTitleLength"]))
    now_dt = now_utc()
    nodes = data.get("nodes", {})

    archived_ids: List[str] = []
    resumed_ids: List[str] = []
    skipped_ids: List[str] = []
    errors: List[Dict[str, str]] = []

    for cid, node in nodes.items():
        if node.get("status") != "done" or node.get("archived"):
            continue
        src = node.get("source") or "antigravity"
        if source_filter not in ("", "all") and src != source_filter:
            continue
        comp_dt = parse_iso(node.get("completedAt"))
        if not comp_dt:
            continue
        elapsed = (now_dt - comp_dt).total_seconds() / 3600.0
        if not force and elapsed < buffer_hours:
            continue

        outcome = _evaluate_sweep_candidate(
            cid, node, buffer_hours, grace_minutes, max_len, dry_run, use_legacy_agy_fn=True
        )
        act = outcome["action"]
        if act == "skip":
            skipped_ids.append(cid)
        elif act == "dry_archive":
            archived_ids.append(cid)
        elif act == "error":
            errors.append({"conversationId": cid, "error": outcome["error"]})
        elif not dry_run:
            bucket = _apply_sweep_outcome(node, outcome)
            if bucket == "archived":
                archived_ids.append(cid)
            elif bucket == "resumed":
                resumed_ids.append(cid)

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


def sweep_archive(
    cfg: Dict[str, Any],
    dry_run: bool = False,
    force: bool = False,
    buffer_hours_override: Optional[float] = None,
    source_filter: str = "all",
) -> Dict[str, Any]:
    """Short-lock sweep: snapshot due candidates under lock, run remote I/O lock-free, merge under lock."""
    buffer_hours = float(
        buffer_hours_override
        if buffer_hours_override is not None
        else cfg.get("bufferHours", DEFAULT_CONFIG["bufferHours"])
    )
    grace_minutes = float(cfg.get("resumeGraceMinutes", DEFAULT_CONFIG["resumeGraceMinutes"]))
    max_len = int(cfg.get("maxTitleLength", DEFAULT_CONFIG["maxTitleLength"]))
    now_dt = now_utc()

    candidates: List[Tuple[str, Dict[str, Any]]] = []
    with FileLock(LOCK_FILE):
        data = load_data()
        for cid, node in data.get("nodes", {}).items():
            if node.get("status") != "done" or node.get("archived"):
                continue
            src = node.get("source") or "antigravity"
            if source_filter not in ("", "all") and src != source_filter:
                continue
            comp_dt = parse_iso(node.get("completedAt"))
            if not comp_dt:
                continue
            elapsed = (now_dt - comp_dt).total_seconds() / 3600.0
            if not force and elapsed < buffer_hours:
                continue
            candidates.append((cid, dict(node)))
        if not candidates and not dry_run:
            data["lastSweepAt"] = iso_now()
            save_data(data)

    if not candidates:
        return {
            "dryRun": dry_run,
            "bufferHours": buffer_hours,
            "archived": [],
            "resumed": [],
            "skipped": [],
            "errors": [],
        }

    archived_ids: List[str] = []
    resumed_ids: List[str] = []
    skipped_ids: List[str] = []
    errors: List[Dict[str, str]] = []
    pending_outcomes: List[Tuple[str, Dict[str, Any], Dict[str, Any]]] = []

    for cid, snap in candidates:
        outcome = _evaluate_sweep_candidate(cid, snap, buffer_hours, grace_minutes, max_len, dry_run)
        act = outcome["action"]
        if act == "skip":
            skipped_ids.append(cid)
        elif act == "dry_archive":
            archived_ids.append(cid)
        elif act == "error":
            errors.append({"conversationId": cid, "error": outcome["error"]})
        elif not dry_run:
            pending_outcomes.append((cid, snap, outcome))

    if not dry_run:
        with FileLock(LOCK_FILE):
            fresh = load_data()
            nodes = fresh.get("nodes", {})
            for cid, snap, outcome in pending_outcomes:
                live = nodes.get(cid)
                # Guard against concurrent sync modifying this node while remote I/O was in flight
                if (
                    not live
                    or live.get("status") != "done"
                    or live.get("archived")
                    or live.get("completedAt") != snap.get("completedAt")
                ):
                    skipped_ids.append(cid)
                    continue
                bucket = _apply_sweep_outcome(live, outcome)
                if bucket == "archived":
                    archived_ids.append(cid)
                elif bucket == "resumed":
                    resumed_ids.append(cid)
            fresh["lastSweepAt"] = iso_now()
            save_data(fresh)
            regenerate_views(fresh, cfg)

    return {
        "dryRun": dry_run,
        "bufferHours": buffer_hours,
        "archived": archived_ids,
        "resumed": resumed_ids,
        "skipped": skipped_ids,
        "errors": errors,
    }


def spawn_background_sweep(cfg: Dict[str, Any], source_filter: str = "all") -> bool:
    """Spawn a detached background sweep subprocess guarded by non-blocking SWEEP_LOCK_FILE."""
    try:
        with FileLock(SWEEP_LOCK_FILE, blocking=False):
            pass
    except BlockingIOError:
        return False
    except Exception:
        pass

    cmd = [sys.executable, str(Path(__file__).resolve()), "sweep", "--if-idle"]
    if source_filter and source_filter != "all":
        cmd.extend(["--source", source_filter])
    popen_kwargs: Dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "env": os.environ.copy(),
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        )
    else:
        popen_kwargs["start_new_session"] = True
    try:
        subprocess.Popen(cmd, **popen_kwargs)
        return True
    except Exception:
        return False


def spawn_async_hook_command(
    cfg: Dict[str, Any],
    source: str,
    conversation_id: str,
    transcript_path: str = "",
    last_user_input: str = "",
) -> bool:
    """Spawn a user-configured async summarizer/sync command detached from the Stop Hook."""
    hook_cmd = cfg.get("asyncHookCommand", "")
    if isinstance(hook_cmd, str):
        hook_cmd = hook_cmd.strip()
    if not hook_cmd:
        return False

    env = os.environ.copy()
    env["TASK_LIFECYCLE_SOURCE"] = source
    env["TASK_LIFECYCLE_CONVERSATION_ID"] = conversation_id
    env["TASK_LIFECYCLE_TRANSCRIPT_PATH"] = transcript_path
    env["TASK_LIFECYCLE_LAST_INPUT"] = last_user_input
    env["TASK_LIFECYCLE_SCRIPT"] = str(Path(__file__).resolve())
    env["TASK_LIFECYCLE_DATA_DIR"] = str(DATA_DIR)

    popen_kwargs: Dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "env": env,
        "shell": isinstance(hook_cmd, str),
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        )
    else:
        popen_kwargs["start_new_session"] = True
    try:
        subprocess.Popen(hook_cmd, **popen_kwargs)
        return True
    except Exception:
        return False


def should_run_throttled_sweep(data: Dict[str, Any], cfg: Dict[str, Any]) -> bool:
    last_dt = parse_iso(data.get("lastSweepAt"))
    if not last_dt:
        return True
    interval_min = float(cfg.get("sweepIntervalMinutes", DEFAULT_CONFIG["sweepIntervalMinutes"]))
    return (now_utc() - last_dt) >= timedelta(minutes=interval_min)


def suggest_parent_candidates(
    data: Dict[str, Any],
    current_cid: str,
    project_name: str,
    workspace_path: str,
    branch: str,
    max_age_days: int = 7,
    limit: int = 3,
) -> List[Dict[str, Any]]:
    cutoff = now_utc() - timedelta(days=max_age_days)
    real_ws = os.path.realpath(workspace_path) if workspace_path else ""
    scored: List[Tuple[int, str, Dict[str, Any]]] = []

    for cid, node in data.get("nodes", {}).items():
        if cid == current_cid:
            continue
        upd_str = node.get("updatedAt") or node.get("startedAt") or ""
        upd_dt = parse_iso(upd_str)
        if upd_dt and upd_dt < cutoff:
            continue

        score = 0
        n_ws = node.get("workspacePath") or ""
        if real_ws and n_ws:
            try:
                if os.path.realpath(n_ws) == real_ws:
                    score += 4
            except OSError:
                pass
        if project_name and (node.get("projectName") or "") == project_name:
            score += 3
        if score == 0:
            continue
        if branch and (node.get("branch") or "") == branch:
            score += 2
        if node.get("status") != "archived":
            score += 1

        scored.append(
            (
                score,
                upd_str,
                {
                    "conversationId": cid,
                    "title": node.get("title", ""),
                    "branch": node.get("branch", ""),
                    "status": node.get("status", ""),
                    "updatedAt": upd_str,
                },
            )
        )

    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [item[2] for item in scored[:limit]]


# --- CLI Subcommands ---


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

    status = args.status
    if status not in STATUS_META:
        print(json.dumps({"ok": False, "error": f"Invalid status: {status}"}, ensure_ascii=False))
        return 1

    cfg = load_config()
    max_len = int(cfg.get("maxTitleLength", DEFAULT_CONFIG["maxTitleLength"]))

    # Lock-free read of Codex thread metadata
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

    is_ephemeral = bool(getattr(args, "ephemeral", False))

    # Quick read under short lock to check existing startedAt before optional remote lookup
    existing_started_at: Optional[str] = None
    with FileLock(LOCK_FILE):
        peek_data = load_data()
        peek_node = peek_data.get("nodes", {}).get(cid)
        if peek_node:
            existing_started_at = peek_node.get("startedAt")

    now_str = iso_now()
    started_at = existing_started_at
    if not started_at and not is_ephemeral:
        if source == "codex":
            started_at = (codex_thread or {}).get("createdAt") or now_str
        elif not args.no_remote:
            ok_get, remote = get_remote_conversation(cid)
            if ok_get and isinstance(remote, dict):
                started_at = (remote.get("metadata") or {}).get("createTime") or now_str
            else:
                started_at = now_str
        else:
            started_at = now_str

    formatted_title = format_conversation_title(status, args.title, max_len)
    suggested_parents: List[Dict[str, Any]] = []
    need_sweep = False
    pending_candidates = False

    with FileLock(LOCK_FILE):
        data = load_data()
        if is_ephemeral:
            data.setdefault("ignored", {})[cid] = {
                "at": now_str,
                "source": source,
                "title": args.title.strip(),
                "reason": "ephemeral",
            }
            save_data(data)
        else:
            data.get("ignored", {}).pop(cid, None)
            nodes = data["nodes"]
            existing = nodes.get(cid)
            is_new_node = existing is None

            node: Dict[str, Any] = (
                existing
                if existing
                else {
                    "conversationId": cid,
                    "source": source,
                    "projectId": project_id,
                    "projectName": project_name,
                    "workspacePath": workspace_path,
                    "branch": args.branch or "主线任务",
                    "parentId": args.parent_id or None,
                    "title": args.title,
                    "status": status,
                    "startedAt": started_at or now_str,
                    "updatedAt": now_str,
                    "completedAt": None,
                    "archivedAt": None,
                    "archived": False,
                    "summary": "",
                    "implementation": "",
                    "directionChanges": [],
                    "timeline": [],
                }
            )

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
                node["completedAt"] = None
                node["archived"] = False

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

            formatted_title = format_conversation_title(status, node["title"], max_len)
            node["formattedTitle"] = formatted_title
            nodes[cid] = node

            if is_new_node and args.parent_id is None:
                suggested_parents = suggest_parent_candidates(
                    data, cid, node["projectName"], node["workspacePath"], node.get("branch", "")
                )

            if not args.no_sweep and should_run_throttled_sweep(data, cfg):
                pending_candidates = has_pending_archive_candidates(data, cfg)
                if pending_candidates:
                    need_sweep = True
                else:
                    data["lastSweepAt"] = iso_now()

            save_data(data)
            regenerate_views(data, cfg, force_html=False)

    # Lock-free remote sidebar update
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

    # Lock-free background or inline sweep
    sweep_result = None
    if need_sweep:
        if cfg.get("asyncSweep", DEFAULT_CONFIG["asyncSweep"]):
            spawn_background_sweep(cfg)
        else:
            sweep_result = sweep_archive(cfg, dry_run=False)

    out: Dict[str, Any] = {
        "ok": True,
        "source": source,
        "conversationId": cid,
        "formattedTitle": formatted_title,
        "titleUpdated": title_updated,
        "status": status,
        "markdownPath": str(MARKDOWN_FILE),
        "viewerPath": str(HTML_FILE),
    }
    if is_ephemeral:
        out["ephemeral"] = True
    if suggested_parents:
        out["suggestedParents"] = suggested_parents
    if title_error:
        out["titleError"] = title_error
    if sweep_result:
        out["sweep"] = sweep_result
    print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_sweep(args: argparse.Namespace) -> int:
    cfg = load_config()
    if_idle = bool(getattr(args, "if_idle", False))
    source_filter = getattr(args, "source", "all") or "all"

    try:
        with FileLock(SWEEP_LOCK_FILE, blocking=not if_idle):
            result = sweep_archive(
                cfg,
                dry_run=args.dry_run,
                force=args.force,
                buffer_hours_override=args.buffer_hours,
                source_filter=source_filter,
            )
    except BlockingIOError:
        print(json.dumps({"ok": True, "skipped": "sweep_already_running"}, ensure_ascii=False))
        return 0

    print(json.dumps({"ok": True, **result}, ensure_ascii=False, indent=2))
    return 0


def cmd_render(_args: argparse.Namespace) -> int:
    cfg = load_config()
    with FileLock(LOCK_FILE):
        data = load_data()
        regenerate_views(data, cfg, force_html=True)
    print(
        json.dumps(
            {"ok": True, "markdownPath": str(MARKDOWN_FILE), "viewerPath": str(HTML_FILE)},
            ensure_ascii=False,
        )
    )
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    data = load_data()
    include_cold = bool(getattr(args, "include_cold", False))
    nodes = list(load_merged_nodes(data, include_cold=include_cold).values())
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


def cmd_find(args: argparse.Namespace) -> int:
    data = load_data()
    include_cold = bool(getattr(args, "include_cold", False))
    nodes = list(load_merged_nodes(data, include_cold=include_cold).values())

    q = (args.query or "").strip().lower()
    proj = (args.project or "").strip().lower()
    branch = (args.branch or "").strip().lower()
    src_filter = (args.source or "").strip().lower()
    status_filter = (args.status or "").strip()

    matches: List[Dict[str, Any]] = []
    for n in nodes:
        if proj and proj not in (n.get("projectName") or "").lower():
            continue
        if branch and branch not in (n.get("branch") or "").lower():
            continue
        if src_filter and (n.get("source") or "antigravity").lower() != src_filter:
            continue
        if status_filter and n.get("status") != status_filter:
            continue
        if q:
            hay = " ".join(
                [
                    n.get("conversationId", ""),
                    n.get("title", ""),
                    n.get("projectName", ""),
                    n.get("branch", ""),
                    n.get("summary", ""),
                    n.get("implementation", ""),
                    " ".join(d.get("note", "") for d in (n.get("directionChanges") or [])),
                ]
            ).lower()
            if q not in hay:
                continue
        matches.append(n)

    matches.sort(key=lambda x: x.get("updatedAt") or x.get("startedAt") or "", reverse=True)
    if args.limit and args.limit > 0:
        matches = matches[: args.limit]

    if args.json:
        print(json.dumps(matches, ensure_ascii=False, indent=2))
        return 0
    if not matches:
        print("未找到匹配的父/关联会话。")
        return 0
    for n in matches:
        prefix = STATUS_META.get(n.get("status", ""), {}).get("prefix", "[?]")
        src_short = SOURCE_META.get(n.get("source") or "antigravity", {}).get("short", "AGY")
        print(
            f"{prefix} [{src_short}] [{n.get('projectName')}/{n.get('branch')}] "
            f"{n.get('title')} | id={n.get('conversationId')}"
        )
    return 0


def cmd_ignore(args: argparse.Namespace) -> int:
    source = resolve_source(getattr(args, "source", "auto"))
    workspace_path = os.getcwd()
    if source == "codex":
        cid = args.conversation_id or infer_codex_thread_id(workspace_path)
    else:
        cid = args.conversation_id or os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()

    if not cid:
        print(json.dumps({"ok": False, "error": "Missing conversation_id", "source": source}, ensure_ascii=False))
        return 1

    cfg = load_config()
    removed_node = False
    with FileLock(LOCK_FILE):
        data = load_data()
        ignored = data.setdefault("ignored", {})
        if args.undo:
            ignored.pop(cid, None)
        else:
            ignored[cid] = {
                "at": iso_now(),
                "source": source,
                "reason": (args.reason or "manual").strip(),
            }
            if args.remove_node and cid in data.get("nodes", {}):
                data["nodes"].pop(cid, None)
                removed_node = True
        save_data(data)
        if removed_node:
            regenerate_views(data, cfg, force_html=False)

    print(
        json.dumps(
            {
                "ok": True,
                "conversationId": cid,
                "ignored": not args.undo,
                "removedNode": removed_node,
            },
            ensure_ascii=False,
        )
    )
    return 0


def cmd_reconcile(args: argparse.Namespace) -> int:
    """Two-way reconciliation against live Antigravity / Codex backends."""
    cfg = load_config()
    max_len = int(cfg.get("maxTitleLength", DEFAULT_CONFIG["maxTitleLength"]))
    source_filter = getattr(args, "source", "all") or "all"

    snapshots: List[Tuple[str, Dict[str, Any]]] = []
    with FileLock(LOCK_FILE):
        data = load_data()
        for cid, node in data.get("nodes", {}).items():
            if node.get("status") == "archived" or node.get("archived"):
                continue
            src = node.get("source") or "antigravity"
            if source_filter != "all" and src != source_filter:
                continue
            snapshots.append((cid, dict(node)))

    agy_ready = bool(
        os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
        and os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    )
    codex_db_exists = resolve_codex_state_db().exists()

    archived_synced: List[str] = []
    titles_synced: List[Dict[str, str]] = []
    missing_archived: List[str] = []
    skipped: List[Dict[str, str]] = []
    actions: List[Tuple[str, Dict[str, Any]]] = []

    for cid, snap in snapshots:
        src = snap.get("source") or "antigravity"
        if src == "antigravity":
            if not agy_ready:
                skipped.append({"conversationId": cid, "reason": "antigravity_env_unavailable"})
                continue
            ok_get, resp = get_remote_conversation(cid)
            if ok_get and isinstance(resp, dict):
                annotations = resp.get("annotations") or {}
                if annotations.get("archived"):
                    archived_synced.append(cid)
                    actions.append((cid, {"type": "archive_synced", "archivedAt": iso_now()}))
                    continue
                remote_title = (annotations.get("title") or resp.get("title") or "").strip()
                clean_remote = strip_conversation_prefix(remote_title)
                if clean_remote and clean_remote != (snap.get("title") or "").strip():
                    titles_synced.append({"conversationId": cid, "oldTitle": snap.get("title", ""), "newTitle": clean_remote})
                    actions.append((cid, {"type": "title_synced", "title": clean_remote}))
            else:
                err = str(resp.get("error", ""))
                err_l = err.lower()
                if "404" in err_l or "not_found" in err_l or "not found" in err_l:
                    missing_archived.append(cid)
                    actions.append((cid, {"type": "missing_archived"}))
                else:
                    skipped.append({"conversationId": cid, "reason": err or "remote_unavailable"})
        else:
            if not codex_db_exists:
                skipped.append({"conversationId": cid, "reason": "codex_db_unavailable"})
                continue
            ok_get, ct = get_codex_thread(cid)
            if ok_get and isinstance(ct, dict):
                if ct.get("archived"):
                    archived_synced.append(cid)
                    actions.append((cid, {"type": "archive_synced", "archivedAt": ct.get("archivedAt") or iso_now()}))
                    continue
                remote_name = (ct.get("name") or "").strip()
                clean_remote = strip_conversation_prefix(remote_name)
                if clean_remote and clean_remote != (snap.get("title") or "").strip():
                    titles_synced.append({"conversationId": cid, "oldTitle": snap.get("title", ""), "newTitle": clean_remote})
                    actions.append((cid, {"type": "title_synced", "title": clean_remote}))
            else:
                err = str(ct.get("error", ""))
                if "not found" in err.lower():
                    missing_archived.append(cid)
                    actions.append((cid, {"type": "missing_archived"}))
                else:
                    skipped.append({"conversationId": cid, "reason": err or "codex_unavailable"})

    if not args.dry_run and actions:
        now_str = iso_now()
        with FileLock(LOCK_FILE):
            fresh = load_data()
            nodes = fresh.get("nodes", {})
            changed = False
            for cid, act in actions:
                node = nodes.get(cid)
                if not node or node.get("status") == "archived" or node.get("archived"):
                    continue
                if act["type"] == "archive_synced":
                    node["status"] = "archived"
                    node["archived"] = True
                    node["archivedAt"] = node.get("archivedAt") or act["archivedAt"]
                    node["updatedAt"] = now_str
                    node.setdefault("timeline", []).append(
                        {"at": now_str, "status": "archived", "summary": "对账发现远端已归档，已同步本地状态。"}
                    )
                    changed = True
                elif act["type"] == "missing_archived":
                    node["status"] = "archived"
                    node["archived"] = True
                    node["remoteMissing"] = True
                    node["archivedAt"] = node.get("archivedAt") or now_str
                    node["updatedAt"] = now_str
                    node.setdefault("timeline", []).append(
                        {"at": now_str, "status": "archived", "summary": "对账发现远端会话已不存在（可能已删除），已自动封存。"}
                    )
                    changed = True
                elif act["type"] == "title_synced":
                    node["title"] = act["title"]
                    node["formattedTitle"] = format_conversation_title(node.get("status", "in_progress"), act["title"], max_len)
                    node["updatedAt"] = now_str
                    node.setdefault("timeline", []).append(
                        {"at": now_str, "status": node.get("status", "in_progress"), "title": act["title"], "summary": "对账同步远端手动修改的标题。"}
                    )
                    changed = True
            if changed:
                save_data(fresh)
                regenerate_views(fresh, cfg)

    print(
        json.dumps(
            {
                "ok": True,
                "dryRun": bool(args.dry_run),
                "checked": len(snapshots),
                "archivedSynced": archived_synced,
                "titlesSynced": titles_synced,
                "missingArchived": missing_archived,
                "skipped": skipped,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_compact(args: argparse.Namespace) -> int:
    """Move archived nodes older than N days from hot data.json into archive/YYYY-MM.json shards."""
    cfg = load_config()
    days = float(
        args.older_than_days
        if args.older_than_days is not None
        else cfg.get("archiveRetentionDays", DEFAULT_CONFIG["archiveRetentionDays"])
    )
    cutoff = now_utc() - timedelta(days=days)

    with FileLock(LOCK_FILE):
        data = load_data()
        nodes = data.get("nodes", {})
        to_compact: Dict[str, List[Tuple[str, Dict[str, Any]]]] = {}

        for cid, node in nodes.items():
            if node.get("status") != "archived" and not node.get("archived"):
                continue
            ts = node.get("archivedAt") or node.get("completedAt") or node.get("updatedAt")
            dt = parse_iso(ts)
            if not dt or dt >= cutoff:
                continue
            month_key = dt.astimezone(timezone.utc).strftime("%Y-%m")
            to_compact.setdefault(month_key, []).append((cid, node))

        total_compacted = sum(len(v) for v in to_compact.values())
        shard_paths = [str(ARCHIVE_DIR / f"{m}.json") for m in sorted(to_compact.keys())]

        if not args.dry_run and total_compacted > 0:
            ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
            for month_key, items in sorted(to_compact.items()):
                shard_path = ARCHIVE_DIR / f"{month_key}.json"
                existing_shard: Dict[str, Any] = {"version": 1, "month": month_key, "nodes": {}}
                if shard_path.exists():
                    try:
                        loaded = json.loads(shard_path.read_text(encoding="utf-8"))
                        if isinstance(loaded, dict) and isinstance(loaded.get("nodes"), dict):
                            existing_shard = loaded
                    except Exception:
                        pass
                for cid, node in items:
                    existing_shard["nodes"][cid] = node
                    nodes.pop(cid, None)
                atomic_write_text(shard_path, json.dumps(existing_shard, ensure_ascii=False, indent=2) + "\n")

            save_data(data)
            regenerate_views(data, cfg, force_html=False)

        remaining_hot = len(nodes) if not args.dry_run else max(0, len(nodes) - total_compacted)

    print(
        json.dumps(
            {
                "ok": True,
                "dryRun": bool(args.dry_run),
                "olderThanDays": days,
                "compactedCount": total_compacted,
                "remainingHotNodes": remaining_hot,
                "shardFiles": shard_paths,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_schedule(args: argparse.Namespace) -> int:
    """Install, inspect, or uninstall OS-native periodic sweep schedule (launchd / systemd)."""
    action = args.action
    interval_min = max(1, int(args.interval_minutes))
    source_filter = getattr(args, "source", "codex") or "codex"
    script_path = str(Path(__file__).resolve())
    python_bin = sys.executable

    if sys.platform == "darwin":
        launch_dir = Path(
            os.environ.get("TASK_LIFECYCLE_LAUNCH_AGENTS_DIR", str(Path.home() / "Library" / "LaunchAgents"))
        )
        plist_path = launch_dir / "com.task-lifecycle.sweep.plist"
        plist_obj = {
            "Label": "com.task-lifecycle.sweep",
            "ProgramArguments": [python_bin, script_path, "sweep", "--if-idle", "--source", source_filter],
            "StartInterval": interval_min * 60,
            "RunAtLoad": True,
            "StandardOutPath": str(DATA_DIR / "sweep-scheduler.log"),
            "StandardErrorPath": str(DATA_DIR / "sweep-scheduler.log"),
        }
        plist_xml = plistlib.dumps(plist_obj).decode("utf-8")

        if action == "status":
            print(
                json.dumps(
                    {
                        "ok": True,
                        "platform": "darwin",
                        "scheduler": "launchd",
                        "installed": plist_path.exists(),
                        "path": str(plist_path),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
        if action == "install":
            if not args.dry_run:
                launch_dir.mkdir(parents=True, exist_ok=True)
                atomic_write_text(plist_path, plist_xml)
                subprocess.run(["launchctl", "unload", str(plist_path)], capture_output=True, check=False)
                subprocess.run(["launchctl", "load", str(plist_path)], capture_output=True, check=False)
            print(
                json.dumps(
                    {
                        "ok": True,
                        "dryRun": bool(args.dry_run),
                        "platform": "darwin",
                        "scheduler": "launchd",
                        "action": "install",
                        "path": str(plist_path),
                        "intervalMinutes": interval_min,
                        "content": plist_xml,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
        if action == "uninstall":
            removed = False
            if not args.dry_run and plist_path.exists():
                subprocess.run(["launchctl", "unload", str(plist_path)], capture_output=True, check=False)
                plist_path.unlink()
                removed = True
            print(
                json.dumps(
                    {
                        "ok": True,
                        "dryRun": bool(args.dry_run),
                        "platform": "darwin",
                        "scheduler": "launchd",
                        "action": "uninstall",
                        "path": str(plist_path),
                        "removed": removed,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0

    if sys.platform.startswith("linux"):
        systemd_dir = Path(
            os.environ.get("TASK_LIFECYCLE_SYSTEMD_USER_DIR", str(Path.home() / ".config" / "systemd" / "user"))
        )
        service_path = systemd_dir / "task-lifecycle-sweep.service"
        timer_path = systemd_dir / "task-lifecycle-sweep.timer"
        service_text = (
            "[Unit]\n"
            "Description=Task Lifecycle periodic archive sweep\n\n"
            "[Service]\n"
            "Type=oneshot\n"
            f"ExecStart={python_bin} {script_path} sweep --if-idle --source {source_filter}\n"
        )
        timer_text = (
            "[Unit]\n"
            "Description=Run Task Lifecycle sweep periodically\n\n"
            "[Timer]\n"
            f"OnUnitActiveSec={interval_min}m\n"
            "OnBootSec=2m\n"
            "Persistent=true\n\n"
            "[Install]\n"
            "WantedBy=timers.target\n"
        )
        if action == "status":
            print(
                json.dumps(
                    {
                        "ok": True,
                        "platform": "linux",
                        "scheduler": "systemd-user",
                        "installed": service_path.exists() and timer_path.exists(),
                        "servicePath": str(service_path),
                        "timerPath": str(timer_path),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
        if action == "install":
            if not args.dry_run:
                systemd_dir.mkdir(parents=True, exist_ok=True)
                atomic_write_text(service_path, service_text)
                atomic_write_text(timer_path, timer_text)
                subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True, check=False)
                subprocess.run(["systemctl", "--user", "enable", "--now", "task-lifecycle-sweep.timer"], capture_output=True, check=False)
            print(
                json.dumps(
                    {
                        "ok": True,
                        "dryRun": bool(args.dry_run),
                        "platform": "linux",
                        "scheduler": "systemd-user",
                        "action": "install",
                        "servicePath": str(service_path),
                        "timerPath": str(timer_path),
                        "serviceContent": service_text,
                        "timerContent": timer_text,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
        if action == "uninstall":
            removed = False
            if not args.dry_run:
                subprocess.run(["systemctl", "--user", "disable", "--now", "task-lifecycle-sweep.timer"], capture_output=True, check=False)
                for p in (timer_path, service_path):
                    if p.exists():
                        p.unlink()
                        removed = True
            print(
                json.dumps(
                    {
                        "ok": True,
                        "dryRun": bool(args.dry_run),
                        "platform": "linux",
                        "scheduler": "systemd-user",
                        "action": "uninstall",
                        "servicePath": str(service_path),
                        "timerPath": str(timer_path),
                        "removed": removed,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0

    print(
        json.dumps(
            {
                "ok": True,
                "platform": sys.platform,
                "scheduler": "manual",
                "message": f'Use OS Task Scheduler to run: "{python_bin}" "{script_path}" sweep --if-idle --source {source_filter}',
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_codex_cleanup(args: argparse.Namespace) -> int:
    """Safely archive stale or test Codex top-level threads (fully reversible via `codex unarchive`)."""
    resolved_db = resolve_codex_state_db()
    conn = _open_codex_db_ro(resolved_db)
    if not conn:
        print(json.dumps({"ok": False, "error": f"Codex state DB not found: {resolved_db}"}, ensure_ascii=False))
        return 1

    now_ts = now_utc().timestamp()
    cutoff_ts = now_ts - float(args.older_than_days) * 86400.0
    try:
        rows = _query_codex_threads(
            conn,
            only_active=True,
            only_top_level=True,
            order_by="t.updated_at ASC",
        )
    finally:
        conn.close()

    candidates: List[Dict[str, Any]] = []
    skipped_pinned = 0
    kept_recent = 0

    for r in rows:
        if r["isPinned"] and not args.include_pinned:
            skipped_pinned += 1
            continue
        display_title = (r["name"] or r["title"] or "").strip()
        norm_title = display_title.lower().rstrip(".!。！")
        is_test = bool(args.include_test_threads and norm_title in TEST_THREAD_TITLES)
        updated_at = r["updatedAtTs"]
        is_stale = updated_at < cutoff_ts
        if not (is_stale or is_test):
            kept_recent += 1
            continue
        reason = "test_thread" if (is_test and not is_stale) else f"inactive>{args.older_than_days:g}d"
        cwd = r["cwd"]
        candidates.append(
            {
                "id": r["id"],
                "title": display_title[:60],
                "project": r["projectName"] or (Path(cwd).name if cwd else "-"),
                "updatedAt": r["updatedAt"] or "",
                "reason": reason,
            }
        )

    if args.limit and args.limit > 0:
        candidates = candidates[: args.limit]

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
    atomic_write_text(log_path, json.dumps(prev[-20:], ensure_ascii=False, indent=2) + "\n")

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
    resolved_db = resolve_codex_state_db()
    conn = _open_codex_db_ro(resolved_db)
    if not conn:
        print(json.dumps({"ok": False, "error": f"Codex state DB not found: {resolved_db}"}, ensure_ascii=False))
        return 1

    try:
        rows = _query_codex_threads(
            conn,
            only_active=True,
            only_top_level=True,
            order_by="t.updated_at DESC",
        )
    finally:
        conn.close()

    cfg = load_config()
    max_len = int(cfg.get("maxTitleLength", DEFAULT_CONFIG["maxTitleLength"]))
    now_dt = now_utc()
    now_ts = now_dt.timestamp()
    active_cutoff_ts = now_ts - float(args.active_hours) * 3600.0

    rename_batch: List[Tuple[str, str]] = []
    imported = 0
    skipped_existing = 0

    with FileLock(LOCK_FILE):
        data = load_data()
        nodes = data["nodes"]

        for r in rows:
            tid = r["id"]
            existing = nodes.get(tid)
            if existing and not args.force:
                skipped_existing += 1
                continue

            raw_title = (r["name"] or r["title"] or "未命名会话").strip().splitlines()[0][:60]
            status = "in_progress" if (r["isPinned"] or r["updatedAtTs"] >= active_cutoff_ts) else "todo"
            formatted_title = format_conversation_title(status, raw_title, max_len)
            clean_title = strip_conversation_prefix(formatted_title)
            resolved_proj = r["projectName"] or infer_project_name(r["cwd"], r["projectId"])

            started_iso = r["createdAt"] or iso_now()
            updated_iso = r["updatedAt"] or iso_now()

            nodes[tid] = {
                "conversationId": tid,
                "source": "codex",
                "projectId": r["projectId"],
                "projectName": resolved_proj,
                "workspacePath": r["cwd"],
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
            if not args.no_remote and r["name"] != formatted_title:
                rename_batch.append((tid, formatted_title))

        if not args.dry_run:
            save_data(data)
            regenerate_views(data, cfg)

    # Lock-free batch rename outside FileLock
    renamed_ids: List[str] = []
    rename_errors: List[Dict[str, str]] = []
    if rename_batch and not args.dry_run:
        renamed_ids, rename_errors = codex_set_thread_names_batch(rename_batch)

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
        regenerate_views(data, cfg, force_html=True)
    if sys.platform == "darwin":
        subprocess.run(["open", str(HTML_FILE)], check=False)
    elif sys.platform.startswith("linux"):
        subprocess.run(["xdg-open", str(HTML_FILE)], check=False)
    elif os.name == "nt":
        os.startfile(str(HTML_FILE))  # type: ignore[attr-defined]
    print(json.dumps({"ok": True, "viewerPath": str(HTML_FILE), "markdownPath": str(MARKDOWN_FILE)}, ensure_ascii=False))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Antigravity & Codex Task Lifecycle Manager")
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
    s_sync.add_argument("--ephemeral", action="store_true", help="Update sidebar title only without adding to Lifecycle Tree")
    s_sync.add_argument("--no-remote", action="store_true")
    s_sync.add_argument("--no-sweep", action="store_true")
    s_sync.set_defaults(func=cmd_sync)

    s_sweep = sub.add_parser("sweep", help="Run 24h buffered auto-archive sweep")
    s_sweep.add_argument("--dry-run", action="store_true")
    s_sweep.add_argument("--force", action="store_true")
    s_sweep.add_argument("--buffer-hours", type=float, default=None)
    s_sweep.add_argument("--source", default="all", choices=["all", "antigravity", "codex"])
    s_sweep.add_argument("--if-idle", action="store_true", help="Exit quietly if another sweep is already running")
    s_sweep.set_defaults(func=cmd_sweep)

    s_render = sub.add_parser("render", help="Regenerate LIFECYCLE.md and viewer.html")
    s_render.set_defaults(func=cmd_render)

    s_list = sub.add_parser("list", help="List tracked lifecycle nodes")
    s_list.add_argument("--project", default="")
    s_list.add_argument("--status", default="")
    s_list.add_argument("--source", default="", choices=["", "antigravity", "codex"])
    s_list.add_argument("--include-cold", action="store_true")
    s_list.add_argument("--json", action="store_true")
    s_list.set_defaults(func=cmd_list)

    s_find = sub.add_parser("find", help="Search lifecycle nodes to discover parent conversation IDs")
    s_find.add_argument("--project", default="")
    s_find.add_argument("--branch", default="")
    s_find.add_argument("--query", default="")
    s_find.add_argument("--source", default="", choices=["", "antigravity", "codex"])
    s_find.add_argument("--status", default="")
    s_find.add_argument("--include-cold", action="store_true")
    s_find.add_argument("--limit", type=int, default=10)
    s_find.add_argument("--json", action="store_true")
    s_find.set_defaults(func=cmd_find)

    s_ignore = sub.add_parser("ignore", help="Mark or unmark a conversation as ignored/ephemeral")
    s_ignore.add_argument("--source", default="auto", choices=["auto", "antigravity", "codex"])
    s_ignore.add_argument("--conversation-id", default="")
    s_ignore.add_argument("--reason", default="manual")
    s_ignore.add_argument("--remove-node", action="store_true")
    s_ignore.add_argument("--undo", action="store_true")
    s_ignore.set_defaults(func=cmd_ignore)

    s_reconcile = sub.add_parser("reconcile", help="Reconcile local nodes with live Antigravity / Codex backends")
    s_reconcile.add_argument("--source", default="all", choices=["all", "antigravity", "codex"])
    s_reconcile.add_argument("--dry-run", action="store_true")
    s_reconcile.set_defaults(func=cmd_reconcile)

    s_compact = sub.add_parser("compact", help="Archive old archived nodes into monthly cold shards")
    s_compact.add_argument("--older-than-days", type=float, default=None)
    s_compact.add_argument("--dry-run", action="store_true")
    s_compact.set_defaults(func=cmd_compact)

    s_sched = sub.add_parser("schedule", help="Manage OS-native periodic sweep schedule (launchd / systemd)")
    s_sched.add_argument("--action", default="status", choices=["status", "install", "uninstall"])
    s_sched.add_argument("--interval-minutes", type=int, default=30)
    s_sched.add_argument("--source", default="codex", choices=["all", "antigravity", "codex"])
    s_sched.add_argument("--dry-run", action="store_true")
    s_sched.set_defaults(func=cmd_schedule)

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
