---
name: task-lifecycle
description: Inspect, search, render, or open the cross-project Task Lifecycle Tree, and trigger or dry-run the 24-hour buffered auto-archive sweeper.
---

# Task Lifecycle Skill

Use `~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py` to manage the centralized Task Lifecycle Tree and 24-hour buffered auto-archive system.

## Data Locations (Centralized, Non-Intrusive)

- Structured store: `~/.gemini/antigravity/lifecycle/data.json`
- Config (buffer hours, etc.): `~/.gemini/antigravity/lifecycle/config.json`
- Markdown Lifecycle Tree: `~/.gemini/antigravity/lifecycle/LIFECYCLE.md`
- Interactive HTML Tree Viewer: `~/.gemini/antigravity/lifecycle/viewer.html`

## Common Commands

1. **Open the interactive HTML Lifecycle Tree viewer**:
   ```bash
   python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py open
   ```
2. **List tracked tasks (optionally filter by project or status)**:
   ```bash
   python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py list
   python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py list --status done
   ```
3. **Preview or run the 24-hour buffered auto-archive sweep**:
   ```bash
   python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py sweep --dry-run
   python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py sweep
   ```
4. **Regenerate Markdown and HTML views**:
   ```bash
   python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py render
   ```
