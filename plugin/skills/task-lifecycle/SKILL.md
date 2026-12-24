---
name: task-lifecycle
description: Inspect, search, reconcile, compact, schedule, render, or open the cross-project Task Lifecycle Tree, and trigger or dry-run the 24-hour buffered auto-archive sweeper.
---

# Task Lifecycle Skill

Use `~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py` to manage the centralized Task Lifecycle Tree and 24-hour buffered auto-archive system.

## Data Locations (Centralized, Non-Intrusive)

- Structured store: `~/.gemini/antigravity/lifecycle/data.json`
- Cold archive shards: `~/.gemini/antigravity/lifecycle/archive/YYYY-MM.json`
- Config (buffer hours, hook mode, etc.): `~/.gemini/antigravity/lifecycle/config.json`
- Markdown Lifecycle Tree: `~/.gemini/antigravity/lifecycle/LIFECYCLE.md`
- Interactive HTML Tree Viewer: `~/.gemini/antigravity/lifecycle/viewer.html`

## Common Commands

1. **Open the interactive HTML Lifecycle Tree viewer**:
   ```bash
   python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py open
   ```
2. **List tracked tasks or search for a parent conversation ID**:
   ```bash
   python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py list --status done
   python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py find --project "<name>" --query "<keyword>" --include-cold
   ```
3. **Exclude one-off Q&A from the tree**:
   ```bash
   python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py ignore --conversation-id "<id>" --remove-node
   ```
4. **Two-way reconciliation against live backends**:
   ```bash
   python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py reconcile --dry-run
   python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py reconcile
   ```
5. **Preview or run the 24-hour buffered auto-archive sweep**:
   ```bash
   python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py sweep --dry-run
   python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py sweep
   ```
6. **Compact old archived nodes into monthly cold shards & regenerate views**:
   ```bash
   python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py compact --dry-run
   python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py render
   ```
7. **Manage OS-native periodic sweep schedule (`launchd` / `systemd`)**:
   ```bash
   python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py schedule --action status
   python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py schedule --action install --interval-minutes 30
   ```
