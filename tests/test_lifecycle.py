#!/usr/bin/env python3
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
