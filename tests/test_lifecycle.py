#!/usr/bin/env python3
import importlib.util
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "plugin" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))


def load_lifecycle_with_tempdir(tmpdir: Path):
    os.environ["TASK_LIFECYCLE_DATA_DIR"] = str(tmpdir)
    spec = importlib.util.spec_from_file_location("lifecycle_test_mod", SCRIPTS_DIR / "lifecycle.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


class TestTaskLifecycle(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmpdir.name)
        self.lc = load_lifecycle_with_tempdir(self.data_dir)

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_format_conversation_title(self):
        self.assertEqual(
            self.lc.format_conversation_title("waiting_user", "核对实验指标"),
            "🟠 核对实验指标",
        )
        # Deduplicates accidental legacy bracket or emoji prefix
        self.assertEqual(
            self.lc.format_conversation_title("done", "[进行中] 修复导出乱码"),
            "✅ 修复导出乱码",
        )
        self.assertEqual(
            self.lc.format_conversation_title("done", "🔵 修复导出乱码"),
            "✅ 修复导出乱码",
        )
        # Truncates only when max_len > 0
        long_title = "这是一个非常非常长长长长长长长长长长长长长长长长长长长长长长长长长长长长长长的标题"
        formatted = self.lc.format_conversation_title("in_progress", long_title, max_len=20)
        self.assertTrue(formatted.startswith("🔵 "))
        self.assertTrue(formatted.endswith("…"))

    def test_sync_tree_hierarchy_and_views(self):
        parser = self.lc.build_parser()
        args1 = parser.parse_args([
            "sync",
            "--conversation-id", "conv-root-001",
            "--project-name", "Student-Zhang",
            "--branch", "消融实验",
            "--status", "done",
            "--title", "完成基线模型训练脚本",
            "--summary", "补齐了 ResNet-50 基线训练与日志评估",
            "--implementation", "新增 train_baseline.py 并接入 TensorBoard",
            "--direction-change", "放弃手动调参，改为 CosineAnnealing 调度器",
            "--no-remote",
            "--no-sweep",
        ])
        self.assertEqual(self.lc.cmd_sync(args1), 0)

        args2 = parser.parse_args([
            "sync",
            "--conversation-id", "conv-child-002",
            "--project-name", "Student-Zhang",
            "--branch", "消融实验",
            "--parent-id", "conv-root-001",
            "--status", "waiting_user",
            "--title", "核对学习率衰减曲线异常",
            "--summary", "定位到 warmup 步数过大导致前期震荡",
            "--implementation", "修改 scheduler warmup_steps=500",
            "--no-remote",
            "--no-sweep",
        ])
        self.assertEqual(self.lc.cmd_sync(args2), 0)

        md_text = (self.data_dir / "LIFECYCLE.md").read_text(encoding="utf-8")
        self.assertIn("## 📁 Student-Zhang", md_text)
        self.assertIn("### 🌿 消融实验", md_text)
        self.assertIn("完成基线模型训练脚本", md_text)
        self.assertIn("放弃手动调参", md_text)
        self.assertIn("  - **🟠 核对学习率衰减曲线异常**", md_text)

        html_text = (self.data_dir / "viewer.html").read_text(encoding="utf-8")
        self.assertIn("conv-root-001", html_text)
        self.assertIn("conv-child-002", html_text)
        self.assertNotIn("__LIFECYCLE_DATA_JSON__", html_text)

        # Verify generated inline JS has zero syntax errors via node --check
        scripts = re.findall(r"<script>([\s\S]*?)</script>", html_text)
        self.assertEqual(len(scripts), 1)
        js_tmp = self.data_dir / "check.js"
        js_tmp.write_text(scripts[0], encoding="utf-8")
        res = subprocess.run(["node", "--check", str(js_tmp)], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"JS syntax error: {res.stderr}")

    def test_24h_buffer_archive_and_resume_guard(self):
        now = datetime.now(timezone.utc)
        t_23h = (now - timedelta(hours=23)).isoformat().replace("+00:00", "Z")
        t_25h = (now - timedelta(hours=25)).isoformat().replace("+00:00", "Z")
        t_recent = (now - timedelta(minutes=10)).isoformat().replace("+00:00", "Z")

        data = {
            "version": 1,
            "lastSweepAt": None,
            "nodes": {
                "c-still-buffered": {
                    "conversationId": "c-still-buffered",
                    "projectName": "ProjA",
                    "branch": "主线",
                    "title": "未满24小时任务",
                    "status": "done",
                    "startedAt": t_25h,
                    "completedAt": t_23h,
                    "updatedAt": t_23h,
                    "archived": False,
                    "timeline": [],
                },
                "c-ready-archive": {
                    "conversationId": "c-ready-archive",
                    "projectName": "ProjA",
                    "branch": "主线",
                    "title": "已满24小时任务",
                    "status": "done",
                    "startedAt": t_25h,
                    "completedAt": t_25h,
                    "updatedAt": t_25h,
                    "archived": False,
                    "timeline": [],
                },
                "c-resumed": {
                    "conversationId": "c-resumed",
                    "projectName": "ProjB",
                    "branch": "主线",
                    "title": "完成后又继续聊的任务",
                    "status": "done",
                    "startedAt": t_25h,
                    "completedAt": t_25h,
                    "updatedAt": t_25h,
                    "archived": False,
                    "timeline": [],
                },
            },
        }
        self.lc.save_data(data)

        def fake_get(cid):
            if cid == "c-ready-archive":
                return True, {"state": {"runState": "RUN_STATE_IDLE", "updateTime": t_25h}, "annotations": {"archived": False}}
            if cid == "c-resumed":
                return True, {"state": {"runState": "RUN_STATE_IDLE", "updateTime": t_recent}, "annotations": {"archived": False}}
            return True, {"state": {"runState": "RUN_STATE_IDLE", "updateTime": t_23h}, "annotations": {"archived": False}}

        with mock.patch.object(self.lc, "get_remote_conversation", side_effect=fake_get), \
             mock.patch.object(self.lc, "update_remote_conversation", return_value=(True, {})) as mock_upd:
            cfg = self.lc.load_config()
            result = self.lc.sweep_archive_locked(data, cfg, dry_run=False)

        self.assertEqual(result["archived"], ["c-ready-archive"])
        self.assertEqual(result["resumed"], ["c-resumed"])
        self.assertEqual(data["nodes"]["c-still-buffered"]["status"], "done")
        self.assertEqual(data["nodes"]["c-ready-archive"]["status"], "archived")
        self.assertTrue(data["nodes"]["c-ready-archive"]["archived"])
        self.assertEqual(data["nodes"]["c-resumed"]["status"], "in_progress")
        self.assertIsNone(data["nodes"]["c-resumed"]["completedAt"])
        self.assertTrue(mock_upd.called)

    def test_stop_hook_contract_and_resume_cancel(self):
        t_old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
        data = {
            "version": 1,
            "lastSweepAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "nodes": {
                "c-hook-test": {
                    "conversationId": "c-hook-test",
                    "projectName": "ProjHook",
                    "branch": "主线",
                    "title": "测试Hook恢复",
                    "status": "done",
                    "startedAt": t_old,
                    "completedAt": t_old,
                    "updatedAt": t_old,
                    "archived": False,
                    "timeline": [],
                }
            },
        }
        self.lc.save_data(data)

        env = dict(os.environ)
        env["TASK_LIFECYCLE_DATA_DIR"] = str(self.data_dir)
        env.pop("ANTIGRAVITY_LS_ADDRESS", None)
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "stop_hook.py")],
            input=json.dumps({"conversationId": "c-hook-test", "terminationReason": "NO_TOOL_CALL"}),
            text=True,
            capture_output=True,
            env=env,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(json.loads(proc.stdout), {"decision": "allow"})

        updated = self.lc.load_data()
        self.assertEqual(updated["nodes"]["c-hook-test"]["status"], "in_progress")
        self.assertIsNone(updated["nodes"]["c-hook-test"]["completedAt"])

    def test_stop_hook_closed_loop_nudge_once(self):
        env = dict(os.environ)
        env["TASK_LIFECYCLE_DATA_DIR"] = str(self.data_dir)
        env.pop("ANTIGRAVITY_LS_ADDRESS", None)

        # Unsynced conversation on first stop -> nudges once with decision=continue
        proc1 = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "stop_hook.py")],
            input=json.dumps({
                "conversationId": "c-unsynced-001",
                "terminationReason": "NO_TOOL_CALL",
                "continuationActive": False,
                "executionNum": 1,
                "lastUserInput": "帮我修一下登录接口的报错",
            }),
            text=True,
            capture_output=True,
            env=env,
        )
        self.assertEqual(proc1.returncode, 0)
        res1 = json.loads(proc1.stdout)
        self.assertEqual(res1["decision"], "continue")
        self.assertIn("lifecycle.py sync", res1["reason"])

        # Second stop with continuationActive=True -> MUST allow (never infinite loop)
        proc2 = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "stop_hook.py")],
            input=json.dumps({
                "conversationId": "c-unsynced-001",
                "terminationReason": "NO_TOOL_CALL",
                "continuationActive": True,
                "executionNum": 2,
                "lastUserInput": "帮我修一下登录接口的报错",
            }),
            text=True,
            capture_output=True,
            env=env,
        )
        self.assertEqual(proc2.returncode, 0)
        self.assertEqual(json.loads(proc2.stdout), {"decision": "allow"})

    def test_codex_sync_and_cross_tool_views(self):
        parser = self.lc.build_parser()
        args = parser.parse_args([
            "sync",
            "--source", "codex",
            "--conversation-id", "codex-thread-001",
            "--project-name", "表单",
            "--branch", "移动端优化",
            "--status", "in_progress",
            "--title", "移除手机端表单隐藏字段",
            "--summary", "排查隐藏字段导致移动端无法填写的问题",
            "--implementation", "修改 FormRenderer 移动端字段可见性逻辑",
            "--no-remote",
            "--no-sweep",
        ])
        self.assertEqual(self.lc.cmd_sync(args), 0)

        data = self.lc.load_data()
        node = data["nodes"]["codex-thread-001"]
        self.assertEqual(node["source"], "codex")
        self.assertEqual(node["formattedTitle"], "🔵 移除手机端表单隐藏字段")

        md_text = (self.data_dir / "LIFECYCLE.md").read_text(encoding="utf-8")
        self.assertIn("`[Codex]`", md_text)
        self.assertIn("Codex `1`", md_text)

        html_text = (self.data_dir / "viewer.html").read_text(encoding="utf-8")
        self.assertIn("sourceSelect", html_text)
        self.assertIn("codex-thread-001", html_text)
        scripts = re.findall(r"<script>([\s\S]*?)</script>", html_text)
        js_tmp = self.data_dir / "check_codex.js"
        js_tmp.write_text(scripts[0], encoding="utf-8")
        res = subprocess.run(["node", "--check", str(js_tmp)], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"JS syntax error: {res.stderr}")

    def test_codex_24h_sweep_and_resume_guard(self):
        now = datetime.now(timezone.utc)
        t_25h = (now - timedelta(hours=25)).isoformat().replace("+00:00", "Z")
        t_recent = (now - timedelta(minutes=10)).isoformat().replace("+00:00", "Z")

        data = {
            "version": 1,
            "lastSweepAt": None,
            "nodes": {
                "codex-archive": {
                    "conversationId": "codex-archive",
                    "source": "codex",
                    "projectName": "表单",
                    "branch": "主线",
                    "title": "已满24h待归档",
                    "status": "done",
                    "startedAt": t_25h,
                    "completedAt": t_25h,
                    "updatedAt": t_25h,
                    "archived": False,
                    "timeline": [],
                },
                "codex-resumed": {
                    "conversationId": "codex-resumed",
                    "source": "codex",
                    "projectName": "表单",
                    "branch": "主线",
                    "title": "缓冲期继续聊过",
                    "status": "done",
                    "startedAt": t_25h,
                    "completedAt": t_25h,
                    "updatedAt": t_25h,
                    "archived": False,
                    "timeline": [],
                },
            },
        }
        self.lc.save_data(data)

        def fake_get_codex(tid, db_path=None):
            if tid == "codex-resumed":
                return True, {"id": tid, "archived": False, "isPinned": False, "updatedAt": t_recent}
            return True, {"id": tid, "archived": False, "isPinned": False, "updatedAt": t_25h}

        updates = []

        def fake_update_codex(tid, title=None, archived=None):
            updates.append((tid, title, archived))
            return True, {}

        with mock.patch.object(self.lc, "get_codex_thread", side_effect=fake_get_codex), \
             mock.patch.object(self.lc, "update_codex_thread", side_effect=fake_update_codex):
            cfg = self.lc.load_config()
            result = self.lc.sweep_archive_locked(data, cfg, dry_run=False)

        self.assertEqual(result["archived"], ["codex-archive"])
        self.assertEqual(result["resumed"], ["codex-resumed"])
        self.assertEqual(data["nodes"]["codex-archive"]["status"], "archived")
        self.assertEqual(data["nodes"]["codex-resumed"]["status"], "in_progress")
        self.assertIn(("codex-archive", "📦 已满24h待归档", True), updates)
        self.assertIn(("codex-resumed", "🔵 缓冲期继续聊过", None), updates)

    def test_codex_stop_hook_nudge_once_and_subagent_skip(self):
        env = dict(os.environ)
        env["TASK_LIFECYCLE_DATA_DIR"] = str(self.data_dir)

        # Unsynced Codex main thread on first stop -> blocks once with sync reminder
        proc1 = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "codex_stop_hook.py")],
            input=json.dumps({
                "hook_event_name": "Stop",
                "thread_id": "codex-unsynced-001",
                "stop_hook_active": False,
            }),
            text=True,
            capture_output=True,
            env=env,
        )
        self.assertEqual(proc1.returncode, 0)
        res1 = json.loads(proc1.stdout)
        self.assertEqual(res1.get("decision"), "block")
        self.assertIn("--source codex", res1.get("reason", ""))

        # Second stop with stop_hook_active=True -> MUST allow ({})
        proc2 = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "codex_stop_hook.py")],
            input=json.dumps({
                "hook_event_name": "Stop",
                "thread_id": "codex-unsynced-001",
                "stop_hook_active": True,
            }),
            text=True,
            capture_output=True,
            env=env,
        )
        self.assertEqual(proc2.returncode, 0)
        self.assertEqual(json.loads(proc2.stdout), {})

        # Subagent thread (agent_id present) -> MUST allow ({})
        proc3 = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "codex_stop_hook.py")],
            input=json.dumps({
                "hook_event_name": "Stop",
                "thread_id": "codex-subagent-001",
                "agent_id": "sub-123",
                "stop_hook_active": False,
            }),
            text=True,
            capture_output=True,
            env=env,
        )
        self.assertEqual(proc3.returncode, 0)
        self.assertEqual(json.loads(proc3.stdout), {})

    def test_default_config_consistency_and_atomic_write(self):
        cfg = self.lc.load_config()
        self.assertEqual(cfg["maxTitleLength"], 42)
        self.assertEqual(cfg["stopHookMode"], "strict")
        self.assertTrue(cfg["asyncSweep"])

        target = self.data_dir / "nested" / "atomic.txt"
        self.lc.atomic_write_text(target, "hello atomic\n")
        self.assertEqual(target.read_text(encoding="utf-8"), "hello atomic\n")
        leftovers = [p.name for p in target.parent.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_short_lock_concurrency_in_sync_and_sweep(self):
        now = datetime.now(timezone.utc)
        t_25h = (now - timedelta(hours=25)).isoformat().replace("+00:00", "Z")
        data = {
            "version": 1,
            "lastSweepAt": None,
            "nodes": {
                "c-sweep-1": {
                    "conversationId": "c-sweep-1",
                    "source": "antigravity",
                    "projectName": "LockProj",
                    "branch": "主线",
                    "title": "待归档节点",
                    "status": "done",
                    "startedAt": t_25h,
                    "completedAt": t_25h,
                    "updatedAt": t_25h,
                    "archived": False,
                    "timeline": [],
                },
                "c-sweep-modified": {
                    "conversationId": "c-sweep-modified",
                    "source": "antigravity",
                    "projectName": "LockProj",
                    "branch": "主线",
                    "title": "并发被改回活跃",
                    "status": "done",
                    "startedAt": t_25h,
                    "completedAt": t_25h,
                    "updatedAt": t_25h,
                    "archived": False,
                    "timeline": [],
                },
            },
            "ignored": {},
        }
        self.lc.save_data(data)

        lock_held_during_remote = []

        def check_lock_free():
            try:
                with self.lc.FileLock(self.lc.LOCK_FILE, blocking=False):
                    lock_held_during_remote.append(False)
            except BlockingIOError:
                lock_held_during_remote.append(True)

        def fake_get_remote(cid):
            check_lock_free()
            if cid == "c-sweep-modified":
                # Simulate a concurrent sync updating an unrelated node AND resuming c-sweep-modified
                with self.lc.FileLock(self.lc.LOCK_FILE):
                    cur = self.lc.load_data()
                    cur["nodes"]["c-sweep-modified"]["status"] = "in_progress"
                    cur["nodes"]["c-sweep-modified"]["completedAt"] = None
                    cur["nodes"]["c-concurrent-other"] = {
                        "conversationId": "c-concurrent-other",
                        "source": "antigravity",
                        "projectName": "LockProj",
                        "branch": "主线",
                        "title": "并发新增节点",
                        "status": "in_progress",
                        "startedAt": t_25h,
                        "updatedAt": t_25h,
                        "archived": False,
                        "timeline": [],
                    }
                    self.lc.save_data(cur)
            return True, {"state": {"runState": "RUN_STATE_IDLE", "updateTime": t_25h}, "annotations": {"archived": False}}

        def fake_upd_remote(cid, title=None, archived=None):
            check_lock_free()
            return True, {}

        with mock.patch.object(self.lc, "get_remote_conversation", side_effect=fake_get_remote), \
             mock.patch.object(self.lc, "update_remote_conversation", side_effect=fake_upd_remote):
            cfg = self.lc.load_config()
            res = self.lc.sweep_archive(cfg, dry_run=False)

            parser = self.lc.build_parser()
            sync_args = parser.parse_args([
                "sync",
                "--conversation-id", "c-sync-lock-check",
                "--project-name", "LockProj",
                "--status", "in_progress",
                "--title", "验证锁外网络调用",
                "--no-sweep",
            ])
            self.assertEqual(self.lc.cmd_sync(sync_args), 0)

        self.assertTrue(len(lock_held_during_remote) >= 3)
        self.assertTrue(all(held is False for held in lock_held_during_remote))
        self.assertEqual(res["archived"], ["c-sweep-1"])
        self.assertIn("c-sweep-modified", res["skipped"])
        final_data = self.lc.load_data()
        self.assertIn("c-concurrent-other", final_data["nodes"])
        self.assertEqual(final_data["nodes"]["c-sweep-modified"]["status"], "in_progress")
        self.assertEqual(final_data["nodes"]["c-sweep-1"]["status"], "archived")

    def test_codex_app_server_rpc_timeout_and_cleanup(self):
        stub = self.data_dir / "fake_codex.py"
        stub.write_text(
            "#!/usr/bin/env python3\nimport sys, time\ntime.sleep(30)\n",
            encoding="utf-8",
        )
        stub.chmod(0o755)

        start = time.monotonic()
        with mock.patch.object(self.lc, "find_codex_bin", return_value=str(stub)):
            ok, resp = self.lc.codex_set_thread_name("tid-hang", "测试RPC超时", timeout=1)
        elapsed = time.monotonic() - start

        self.assertFalse(ok)
        self.assertIn("timed out", resp.get("error", "").lower())
        self.assertLess(elapsed, 4.0)

    def test_codex_trivial_filter_and_stop_hook_modes(self):
        env = dict(os.environ)
        env["TASK_LIFECYCLE_DATA_DIR"] = str(self.data_dir)

        # 1. Explicit trivial input in Codex payload -> allow ({})
        p_triv = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "codex_stop_hook.py")],
            input=json.dumps({
                "hook_event_name": "Stop",
                "thread_id": "codex-triv-001",
                "stop_hook_active": False,
                "last_user_message": "好的，谢谢！",
            }),
            text=True,
            capture_output=True,
            env=env,
        )
        self.assertEqual(p_triv.returncode, 0)
        self.assertEqual(json.loads(p_triv.stdout), {})

        # 1b. Trivial input via transcript JSONL -> also allow ({})
        transcript = self.data_dir / "codex_rollout.jsonl"
        transcript.write_text(
            json.dumps({
                "timestamp": self.lc.iso_now(),
                "role": "user",
                "content": "收到",
            }) + "\n",
            encoding="utf-8",
        )
        p_triv_tx = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "codex_stop_hook.py")],
            input=json.dumps({
                "hook_event_name": "Stop",
                "thread_id": "codex-triv-002",
                "stop_hook_active": False,
                "transcript_path": str(transcript),
            }),
            text=True,
            capture_output=True,
            env=env,
        )
        self.assertEqual(p_triv_tx.returncode, 0)
        self.assertEqual(json.loads(p_triv_tx.stdout), {})

        # 2. Passive mode -> both hooks allow without nudging
        cfg = self.lc.load_config()
        cfg["stopHookMode"] = "passive"
        self.lc.atomic_write_text(self.lc.CONFIG_FILE, json.dumps(cfg, ensure_ascii=False))

        p_agy_passive = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "stop_hook.py")],
            input=json.dumps({
                "conversationId": "agy-passive-001",
                "terminationReason": "NO_TOOL_CALL",
                "continuationActive": False,
                "executionNum": 1,
                "lastUserInput": "帮我重构核心模块",
            }),
            text=True,
            capture_output=True,
            env=env,
        )
        self.assertEqual(json.loads(p_agy_passive.stdout), {"decision": "allow"})

        p_codex_passive = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "codex_stop_hook.py")],
            input=json.dumps({
                "hook_event_name": "Stop",
                "thread_id": "codex-passive-001",
                "stop_hook_active": False,
                "last_user_message": "修复构建脚本报错",
            }),
            text=True,
            capture_output=True,
            env=env,
        )
        self.assertEqual(json.loads(p_codex_passive.stdout), {})

        # 3. Async command mode -> spawns user command detached and allows immediately
        marker = self.data_dir / "async_hook_marker.json"
        helper_py = self.data_dir / "hook_worker.py"
        helper_py.write_text(
            "import json, os, pathlib\n"
            f"pathlib.Path({str(marker)!r}).write_text(json.dumps({{'cid': os.environ.get('TASK_LIFECYCLE_CONVERSATION_ID'), 'src': os.environ.get('TASK_LIFECYCLE_SOURCE')}}))\n",
            encoding="utf-8",
        )
        cfg["stopHookMode"] = "async_command"
        cfg["asyncHookCommand"] = f'"{sys.executable}" "{helper_py}"'
        self.lc.atomic_write_text(self.lc.CONFIG_FILE, json.dumps(cfg, ensure_ascii=False))

        p_async = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "stop_hook.py")],
            input=json.dumps({
                "conversationId": "agy-async-001",
                "terminationReason": "NO_TOOL_CALL",
                "continuationActive": False,
                "executionNum": 1,
                "lastUserInput": "优化数据库索引",
            }),
            text=True,
            capture_output=True,
            env=env,
        )
        self.assertEqual(json.loads(p_async.stdout), {"decision": "allow"})
        for _ in range(40):
            if marker.exists():
                break
            time.sleep(0.05)
        self.assertTrue(marker.exists(), "asyncHookCommand did not run")
        marker_data = json.loads(marker.read_text(encoding="utf-8"))
        self.assertEqual(marker_data, {"cid": "agy-async-001", "src": "antigravity"})

    def test_ephemeral_sync_and_ignore_list(self):
        parser = self.lc.build_parser()
        with mock.patch.object(self.lc, "update_remote_conversation", return_value=(True, {})) as mock_upd:
            args = parser.parse_args([
                "sync",
                "--conversation-id", "eph-001",
                "--status", "done",
                "--title", "临时查一下命令语法",
                "--ephemeral",
                "--no-sweep",
            ])
            self.assertEqual(self.lc.cmd_sync(args), 0)
            self.assertTrue(mock_upd.called)

        data = self.lc.load_data()
        self.assertNotIn("eph-001", data["nodes"])
        self.assertIn("eph-001", data["ignored"])

        env = dict(os.environ)
        env["TASK_LIFECYCLE_DATA_DIR"] = str(self.data_dir)
        p_hook = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "stop_hook.py")],
            input=json.dumps({
                "conversationId": "eph-001",
                "terminationReason": "NO_TOOL_CALL",
                "continuationActive": False,
                "executionNum": 1,
                "lastUserInput": "再追问一个问题",
            }),
            text=True,
            capture_output=True,
            env=env,
        )
        self.assertEqual(json.loads(p_hook.stdout), {"decision": "allow"})

        # Add normal node then ignore --remove-node, then --undo
        args_norm = parser.parse_args([
            "sync", "--conversation-id", "norm-002", "--status", "in_progress",
            "--title", "待忽略任务", "--no-remote", "--no-sweep",
        ])
        self.assertEqual(self.lc.cmd_sync(args_norm), 0)
        self.assertIn("norm-002", self.lc.load_data()["nodes"])

        args_ign = parser.parse_args(["ignore", "--conversation-id", "norm-002", "--remove-node"])
        self.assertEqual(self.lc.cmd_ignore(args_ign), 0)
        after_ign = self.lc.load_data()
        self.assertNotIn("norm-002", after_ign["nodes"])
        self.assertIn("norm-002", after_ign["ignored"])

        args_undo = parser.parse_args(["ignore", "--conversation-id", "norm-002", "--undo"])
        self.assertEqual(self.lc.cmd_ignore(args_undo), 0)
        self.assertNotIn("norm-002", self.lc.load_data()["ignored"])

    def test_two_way_reconcile_and_missing_env_skip(self):
        now_str = self.lc.iso_now()
        codex_db = self.data_dir / "state_5.sqlite"
        conn = sqlite3.connect(str(codex_db))
        conn.execute(
            "CREATE TABLE threads (id TEXT PRIMARY KEY, name TEXT, title TEXT, cwd TEXT, created_at INTEGER, updated_at INTEGER, archived INTEGER, archived_at INTEGER)"
        )
        ts = int(datetime.now(timezone.utc).timestamp())
        conn.execute(
            "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("cx-arch", "📦 Codex已归档", "orig", "/tmp/p", ts, ts, 1, ts),
        )
        conn.execute(
            "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("cx-renamed", "🔵 Codex手动改名后", "orig", "/tmp/p", ts, ts, 0, 0),
        )
        conn.commit()
        conn.close()

        data = {
            "version": 1,
            "lastSweepAt": None,
            "nodes": {
                "agy-arch": {"conversationId": "agy-arch", "source": "antigravity", "projectName": "P", "branch": "B", "title": "旧名A", "status": "done", "startedAt": now_str, "updatedAt": now_str, "archived": False, "timeline": []},
                "agy-ren": {"conversationId": "agy-ren", "source": "antigravity", "projectName": "P", "branch": "B", "title": "旧名B", "status": "in_progress", "startedAt": now_str, "updatedAt": now_str, "archived": False, "timeline": []},
                "agy-miss": {"conversationId": "agy-miss", "source": "antigravity", "projectName": "P", "branch": "B", "title": "被删会话", "status": "in_progress", "startedAt": now_str, "updatedAt": now_str, "archived": False, "timeline": []},
                "cx-arch": {"conversationId": "cx-arch", "source": "codex", "projectName": "P", "branch": "B", "title": "Codex待归档", "status": "done", "startedAt": now_str, "updatedAt": now_str, "archived": False, "timeline": []},
                "cx-renamed": {"conversationId": "cx-renamed", "source": "codex", "projectName": "P", "branch": "B", "title": "Codex旧标题", "status": "in_progress", "startedAt": now_str, "updatedAt": now_str, "archived": False, "timeline": []},
                "cx-miss": {"conversationId": "cx-miss", "source": "codex", "projectName": "P", "branch": "B", "title": "Codex不存在", "status": "in_progress", "startedAt": now_str, "updatedAt": now_str, "archived": False, "timeline": []},
            },
            "ignored": {},
        }
        self.lc.save_data(data)

        def fake_agy_get(cid):
            if cid == "agy-arch":
                return True, {"annotations": {"archived": True}}
            if cid == "agy-ren":
                return True, {"annotations": {"archived": False, "title": "🟠 AGY手动改名后"}}
            return False, {"error": "HTTP 404: NOT_FOUND"}

        parser = self.lc.build_parser()
        # 1. Without AGY env vars, AGY nodes are gracefully skipped (not marked missing!)
        with mock.patch.dict(os.environ, {"CODEX_STATE_DB": str(codex_db)}, clear=False):
            os.environ.pop("ANTIGRAVITY_LS_ADDRESS", None)
            os.environ.pop("ANTIGRAVITY_CSRF_TOKEN", None)
            with mock.patch.object(self.lc, "get_remote_conversation", side_effect=fake_agy_get):
                self.lc.cmd_reconcile(parser.parse_args(["reconcile", "--source", "antigravity"]))
        mid_data = self.lc.load_data()
        self.assertEqual(mid_data["nodes"]["agy-miss"]["status"], "in_progress")

        # 2. With AGY env vars + Codex DB, all remote states reconcile cleanly
        with mock.patch.dict(
            os.environ,
            {
                "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:9999",
                "ANTIGRAVITY_CSRF_TOKEN": "tok",
                "CODEX_STATE_DB": str(codex_db),
            },
            clear=False,
        ), mock.patch.object(self.lc, "get_remote_conversation", side_effect=fake_agy_get):
            self.assertEqual(self.lc.cmd_reconcile(parser.parse_args(["reconcile"])), 0)

        after = self.lc.load_data()["nodes"]
        self.assertTrue(after["agy-arch"]["archived"])
        self.assertEqual(after["agy-ren"]["title"], "AGY手动改名后")
        self.assertTrue(after["agy-miss"]["remoteMissing"])
        self.assertTrue(after["cx-arch"]["archived"])
        self.assertEqual(after["cx-renamed"]["title"], "Codex手动改名后")
        self.assertTrue(after["cx-miss"]["remoteMissing"])

    def test_adaptive_codex_sqlite_version_and_schema_degradation(self):
        codex_dir = self.data_dir / "codex_home"
        codex_dir.mkdir(parents=True, exist_ok=True)
        db5 = codex_dir / "state_5.sqlite"
        db7 = codex_dir / "state_7.sqlite"
        db5.touch()

        # Minimal schema lacking projects, thread_sections, thread_spawn_edges, and optional columns
        conn = sqlite3.connect(str(db7))
        conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, title TEXT, cwd TEXT, updated_at INTEGER, archived INTEGER)")
        old_ts = int((datetime.now(timezone.utc) - timedelta(days=30)).timestamp())
        conn.execute("INSERT INTO threads VALUES (?, ?, ?, ?, ?)", ("min-t-1", "minimal thread", "/tmp/minproj", old_ts, 0))
        conn.commit()
        conn.close()

        with mock.patch.dict(os.environ, {"CODEX_HOME": str(codex_dir)}, clear=False), \
             mock.patch.object(self.lc, "CODEX_HOME", codex_dir), \
             mock.patch.object(self.lc, "CODEX_STATE_DB", codex_dir / "state_5.sqlite"):
            os.environ.pop("CODEX_STATE_DB", None)
            resolved = self.lc.resolve_codex_state_db()
            self.assertEqual(resolved, db7)

            ok, th = self.lc.get_codex_thread("min-t-1")
            self.assertTrue(ok)
            self.assertEqual(th["title"], "minimal thread")
            self.assertFalse(self.lc.is_codex_subagent_thread("min-t-1"))
            self.assertEqual(self.lc.infer_codex_thread_id(), "min-t-1")

            parser = self.lc.build_parser()
            self.assertEqual(self.lc.cmd_codex_cleanup(parser.parse_args(["codex-cleanup", "--dry-run"])), 0)
            self.assertEqual(self.lc.cmd_codex_bootstrap(parser.parse_args(["codex-bootstrap", "--dry-run", "--no-remote"])), 0)

    def test_cold_archive_compaction_and_lazy_html_render(self):
        now = datetime.now(timezone.utc)
        t_old = (now - timedelta(days=120)).isoformat().replace("+00:00", "Z")
        t_recent = (now - timedelta(days=5)).isoformat().replace("+00:00", "Z")
        old_month = (now - timedelta(days=120)).astimezone(timezone.utc).strftime("%Y-%m")

        data = {
            "version": 1,
            "lastSweepAt": None,
            "nodes": {
                "old-arch": {
                    "conversationId": "old-arch",
                    "source": "antigravity",
                    "projectName": "ColdProj",
                    "branch": "主线",
                    "title": "三个月前归档任务",
                    "status": "archived",
                    "startedAt": t_old,
                    "completedAt": t_old,
                    "archivedAt": t_old,
                    "updatedAt": t_old,
                    "archived": True,
                    "timeline": [],
                },
                "recent-arch": {
                    "conversationId": "recent-arch",
                    "source": "antigravity",
                    "projectName": "ColdProj",
                    "branch": "主线",
                    "title": "五天前归档任务",
                    "status": "archived",
                    "startedAt": t_recent,
                    "completedAt": t_recent,
                    "archivedAt": t_recent,
                    "updatedAt": t_recent,
                    "archived": True,
                    "timeline": [],
                },
            },
            "ignored": {},
        }
        self.lc.save_data(data)

        parser = self.lc.build_parser()
        self.assertEqual(self.lc.cmd_compact(parser.parse_args(["compact", "--older-than-days", "90"])), 0)

        hot_nodes = self.lc.load_data()["nodes"]
        self.assertNotIn("old-arch", hot_nodes)
        self.assertIn("recent-arch", hot_nodes)

        shard = self.data_dir / "archive" / f"{old_month}.json"
        self.assertTrue(shard.exists())
        merged = self.lc.load_merged_nodes(self.lc.load_data(), include_cold=True)
        self.assertIn("old-arch", merged)

        # Verify lazyHtmlRender skips HTML on sync but render generates it on demand
        cfg = self.lc.load_config()
        cfg["lazyHtmlRender"] = True
        self.lc.atomic_write_text(self.lc.CONFIG_FILE, json.dumps(cfg, ensure_ascii=False))
        if self.lc.HTML_FILE.exists():
            self.lc.HTML_FILE.unlink()

        self.assertEqual(
            self.lc.cmd_sync(parser.parse_args([
                "sync", "--conversation-id", "hot-new", "--project-name", "ColdProj",
                "--status", "in_progress", "--title", "延迟HTML渲染测试", "--no-remote", "--no-sweep",
            ])),
            0,
        )
        self.assertFalse(self.lc.HTML_FILE.exists())
        self.assertIn("三个月前归档任务", self.lc.MARKDOWN_FILE.read_text(encoding="utf-8"))

        self.assertEqual(self.lc.cmd_render(parser.parse_args(["render"])), 0)
        self.assertTrue(self.lc.HTML_FILE.exists())
        self.assertIn("old-arch", self.lc.HTML_FILE.read_text(encoding="utf-8"))

    def test_find_parent_suggestions_and_cycle_protection(self):
        parser = self.lc.build_parser()
        self.assertEqual(
            self.lc.cmd_sync(parser.parse_args([
                "sync", "--conversation-id", "prev-parent-1", "--project-name", "CycleProj",
                "--branch", "检索模块", "--status", "done", "--title", "完成基础索引搭建",
                "--summary", "建立倒排索引", "--no-remote", "--no-sweep",
            ])),
            0,
        )

        # Second node in same project & branch without --parent-id receives suggestedParents
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(
                self.lc.cmd_sync(parser.parse_args([
                    "sync", "--conversation-id", "new-child-2", "--project-name", "CycleProj",
                    "--branch", "检索模块", "--status", "in_progress", "--title", "接入语义检索排序",
                    "--no-remote", "--no-sweep",
                ])),
                0,
            )
        sync_out = json.loads(buf.getvalue())
        self.assertIn("suggestedParents", sync_out)
        self.assertEqual(sync_out["suggestedParents"][0]["conversationId"], "prev-parent-1")

        # Test find command
        find_buf = io.StringIO()
        with redirect_stdout(find_buf):
            self.assertEqual(
                self.lc.cmd_find(parser.parse_args(["find", "--query", "倒排索引", "--json"])),
                0,
            )
        found = json.loads(find_buf.getvalue())
        self.assertEqual([x["conversationId"] for x in found], ["prev-parent-1"])

        # Test 2-node parent cycle A <-> B never causes RecursionError or vanishes
        now_str = self.lc.iso_now()
        data = self.lc.load_data()
        data["nodes"]["cycle-a"] = {
            "conversationId": "cycle-a", "source": "antigravity", "projectName": "CycleProj",
            "branch": "环检测", "parentId": "cycle-b", "title": "循环节点A",
            "status": "in_progress", "startedAt": now_str, "updatedAt": now_str, "archived": False, "timeline": [],
        }
        data["nodes"]["cycle-b"] = {
            "conversationId": "cycle-b", "source": "antigravity", "projectName": "CycleProj",
            "branch": "环检测", "parentId": "cycle-a", "title": "循环节点B",
            "status": "in_progress", "startedAt": now_str, "updatedAt": now_str, "archived": False, "timeline": [],
        }
        self.lc.save_data(data)
        cfg = self.lc.load_config()
        md = self.lc.render_markdown(data, cfg)
        self.assertIn("循环节点A", md)
        self.assertIn("循环节点B", md)

        html_doc = self.lc.render_html(data, cfg)
        scripts = re.findall(r"<script>([\s\S]*?)</script>", html_doc)
        js_tmp = self.data_dir / "check_cycle.js"
        js_tmp.write_text(scripts[0], encoding="utf-8")
        res = subprocess.run(["node", "--check", str(js_tmp)], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"JS syntax error: {res.stderr}")

    def test_schedule_dry_run(self):
        import io
        from contextlib import redirect_stdout
        parser = self.lc.build_parser()

        buf = io.StringIO()
        with mock.patch.object(sys, "platform", "darwin"), redirect_stdout(buf):
            self.assertEqual(
                self.lc.cmd_schedule(parser.parse_args(["schedule", "--action", "install", "--interval-minutes", "30", "--dry-run"])),
                0,
            )
        mac_out = json.loads(buf.getvalue())
        self.assertTrue(mac_out["dryRun"])
        self.assertEqual(mac_out["scheduler"], "launchd")
        self.assertIn("<integer>1800</integer>", mac_out["content"])

        buf_linux = io.StringIO()
        with mock.patch.object(sys, "platform", "linux"), redirect_stdout(buf_linux):
            self.assertEqual(
                self.lc.cmd_schedule(parser.parse_args(["schedule", "--action", "install", "--interval-minutes", "45", "--dry-run"])),
                0,
            )
        linux_out = json.loads(buf_linux.getvalue())
        self.assertEqual(linux_out["scheduler"], "systemd-user")
        self.assertIn("OnUnitActiveSec=45m", linux_out["timerContent"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
