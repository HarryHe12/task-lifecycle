---
name: task-lifecycle
description: Sync Codex thread dynamic Chinese sidebar title, shared cross-tool Lifecycle Tree (LIFECYCLE.md & viewer.html), 24h buffered auto-archive, and stale thread cleanup. Use at the end of meaningful Codex turns or when inspecting/cleaning task history.
---

# Task Lifecycle（跨端动态标题 + 24h 缓冲归档 + 演进树）

与 Antigravity 共用 `~/.gemini/antigravity/lifecycle/` 演进树（`LIFECYCLE.md` 与 `viewer.html`），同时自动维护 Codex 侧边栏中文动态标题与 24 小时缓冲自动归档。

## 何时同步

在有实质进展、等待用户确认、方向调整或任务完成的回合结束前，运行一次：

```bash
python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py sync \
  --source codex \
  --conversation-id "<thread_id，可省略由脚本按 cwd 自动推断>" \
  --status "<todo|in_progress|waiting_user|waiting_external|done>" \
  --title "<纯中文、前12-16字体现模块+最新具体进展>" \
  --branch "<所属模块/专题>" \
  --summary "<做了什么或修好了什么>" \
  --implementation "<关键文件或实现方式>" \
  --direction-change "<可选：方案转向及原因>"
```

## 状态与图标规范

- `todo`（`⚪`）：已明确但尚未开始
- `in_progress`（`🔵`）：正在排查或实施中
- `waiting_user`（`🟠`）：等待用户拍板、验收或补充信息
- `waiting_external`（`🟣`）：等待外部依赖或第三方反馈
- `done`（`✅`）：任务完成，自动进入 **24 小时缓冲期**；期间无新交互自动 `codex archive` 归档（`📦`），有新交互自动取消倒计时切回 `🔵`

标题必须是**中文**（允许保留 `main`、`PR#29`、`MCP`、`API` 等技术专有名词），不手写图标前缀（脚本自动添加）。

## 常用运维命令

```bash
# 打开跨端交互式演进树网页（含 Antigravity + Codex）
python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py open

# 查看追踪中的任务（可按来源筛选）
python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py list --source codex

# 演练检查满 24h 待自动归档的会话
python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py sweep --dry-run

# 演练/批量归档超过 N 天未活跃的 Codex 旧会话（可通过 codex unarchive 随时恢复）
python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py codex-cleanup --older-than-days 7 --include-test-threads --dry-run
```
