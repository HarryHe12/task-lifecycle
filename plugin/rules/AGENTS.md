# Task Lifecycle Automation (Global Rule)

You have the `task-lifecycle` plugin enabled. Its job is to keep Antigravity's native conversation list working as an automated To-Do list (with accurate dynamic titles and 24-hour buffered auto-archiving) while maintaining a centralized Lifecycle Tree (`~/.gemini/antigravity/lifecycle/LIFECYCLE.md` & `viewer.html`) for traceability.

## When to Sync

At the end of any meaningful task turn (when starting a task, making concrete progress, pivoting direction, waiting on user confirmation, or finishing the task), run one quick command:

```bash
python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py sync \
  --status "<status>" \
  --title "<concise latest next step or conclusion>" \
  --branch "<topic/module name>" \
  --summary "<what was done or fixed>" \
  --implementation "<how it was implemented / key files or mechanisms>" \
  --direction-change "<optional: pivot or architectural change + why>" \
  --parent-id "<optional: parent conversationId if continuing a prior task>"
```

Skip syncing for trivial one-line acknowledgments where nothing changed.

## Status Values (1-Char Native Sidebar Icons)

- `todo`: Defined action item, not yet started (`⚪`).
- `in_progress`: Actively being implemented or investigated (`🔵`).
- `waiting_user`: Blocked on user decision, review, or confirmation (`🟠`).
- `waiting_external`: Waiting on a student, external data, or third-party event (`🟣`).
- `done`: Task completed (`✅`). Automatically enters a **24-hour inactivity buffer** before being auto-archived (`📦`).

## Title Guidelines (Strict — Chinese Only + Front-Loaded Concrete Progress)

- **Mandatory Chinese**: `--title` MUST be written in **Chinese** (technical proper nouns/identifiers like `main`, `PR#29`, `MCP`, `API`, `CLI`, `ESP32` may be kept, never full English titles).
- **Front-load key progress for the narrow native sidebar**: Put the **core module + latest concrete milestone** right in the first ~12–16 Chinese characters (so it reads cleanly even in Antigravity's narrow left sidebar!). Do NOT include status icons or brackets (the script prepends `✅`, `🟠`, `🔵`, etc. automatically).
- Good:
  - `单库双层标签合main并线上升级`
  - `插件管理页v3.15合main(PR#29)`
  - `一次性绑定码已部署(待合main)`
- Bad:
  - `经营数据同步与AI回答优化` (too vague, doesn't show latest milestone)
  - `Integrating Knowledge Base In-Project` (English!)
  - `讨论项目问题` / `代码修改与问题排查`

## Lifecycle Traceability Guidelines

- `--summary`: Concisely record **what was built or fixed** in this task.
- `--implementation`: Concisely record **how it was implemented** (approach, key files/APIs) so the user can trace it weeks later.
- `--direction-change`: Only pass when the approach, scope, or architecture actually changed (e.g. `放弃聚合看板，改为纯原生列表 + 演进树`).
- `--branch`: Group related tasks within the same project under a short branch name (e.g. `核心引擎`, `消融实验`, `论文修订`).
