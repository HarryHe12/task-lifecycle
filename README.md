# Task Lifecycle — Antigravity & Codex 跨端全自动任务标题、24h 缓冲归档与演进树

一套轻量、零外部依赖（仅依赖 Python 3 标准库）的全局自动化插件，将 **Antigravity** 和 **Codex** 的原生会话列表升级为自动化 To-Do List，并共用同一棵跨项目、跨端全生命周期演进树（Lifecycle Tree）。

## 核心能力

1. **动态会话标题（原生列表即 To-Do）**
   - 自动将当前会话标题更新为单字符状态图标 + 凝练中文进展，彻底取代静态过时的初始摘要：
     - `⚪` `todo`：已明确但尚未开始
     - `🔵` `in_progress`：正在排查或实施中
     - `🟠` `waiting_user`：等待用户决策、验收或补充信息
     - `🟣` `waiting_external`：等待外部依赖或第三方反馈
     - `✅` `done`：任务已完成（进入 24 小时归档缓冲期）
     - `📦` `archived`：已自动归档封存
2. **闭环 Stop Hook 防漏机制**
   - Antigravity 与 Codex 均配有 `Stop` Hook：若本轮有实质进展但 Agent 忘记同步标题与演进树，Hook 会在结束前自动提醒一次（至多拦截一次，不会死循环）。
3. **24 小时缓冲期自动归档 + 复聊保护**
   - 任务标记为 `done`（`✅`）后保留 **24 小时**缓冲期；期间若无新交互，后台自动归档并封存节点（`📦`）。
   - 若缓冲期内你又回到该会话继续聊，`Stop` Hook 会自动取消归档倒计时，切回 `🔵` 进行中状态，避免误归档。
4. **跨项目、跨端全生命周期演进树（Lifecycle Tree）**
   - 集中存储在 `~/.gemini/antigravity/lifecycle/`（不污染各项目的 Git 仓库）。
   - 每个节点自动记录：**时间段**、**做了什么/修好了什么**、**方向变化**、**关键实现方式**，支持父子节点演进挂载。
   - 自动同步生成两份视图：
     - `~/.gemini/antigravity/lifecycle/LIFECYCLE.md`（结构化 Markdown 树，方便编辑器阅读与 Agent 检索）
     - `~/.gemini/antigravity/lifecycle/viewer.html`（本地离线交互式树状图页面，支持按项目/来源/状态筛选、关键词搜索、折叠展开、查看完整演进时间轴）

## 环境要求

- macOS / Linux（Windows 需在 Git Bash / WSL 环境下运行）
- Python 3.10+（零第三方包依赖）
- Antigravity 和/或 Codex CLI

## 快速安装

```bash
git clone https://github.com/HarryHe12/task-lifecycle.git
cd task-lifecycle
chmod +x install.sh
./install.sh
```

`install.sh` 会自动完成以下安装：
- **Antigravity 插件**：安装到 `~/.gemini/config/plugins/task-lifecycle/`（包含 `rules/AGENTS.md`、`skills/task-lifecycle/SKILL.md`、`hooks.json` 及核心脚本）。
- **Codex 集成**（当检测到 `~/.codex` 目录存在时）：
  - 安装 Skill 到 `~/.codex/skills/task-lifecycle/SKILL.md`
  - 安装 Stop Hook 脚本到 `~/.codex/scripts/task_lifecycle_stop_hook.py`

### Codex 启用 Stop Hook（可选）

如果你使用 Codex，请在 `~/.codex/hooks.json` 的 `hooks.Stop` 中添加以下配置（将 `<HOME>` 替换为你的用户主目录绝对路径）：

```json
{
  "hooks": {
    "Stop": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "python3 <HOME>/.codex/scripts/task_lifecycle_stop_hook.py",
            "timeout": 15,
            "statusMessage": "Sync Task Lifecycle title and 24h archive buffer"
          }
        ]
      }
    ]
  }
}
```

## 目录结构

```text
.
├── install.sh                                 # 一键安装/更新脚本（Antigravity + Codex）
├── plugin/                                    # Antigravity 插件主体
│   ├── plugin.json                            # 插件清单
│   ├── hooks.json                             # Antigravity Stop Hook 配置
│   ├── rules/AGENTS.md                        # 全局同步规范
│   ├── skills/task-lifecycle/SKILL.md         # Antigravity Skill
│   └── scripts/
│       ├── lifecycle.py                       # 核心引擎（同步、渲染、24h 归档、Codex 清理）
│       ├── stop_hook.py                       # Antigravity Stop Hook
│       ├── codex_stop_hook.py                 # Codex Stop Hook
│       └── viewer_template.html               # 交互式演进树 HTML 模板
├── codex/
│   └── skills/task-lifecycle/SKILL.md         # Codex Skill
└── tests/
    └── test_lifecycle.py                      # 单元测试
```

## 配置调整

首次运行后会自动生成 `~/.gemini/antigravity/lifecycle/config.json`，可按需修改：

```json
{
  "bufferHours": 24,
  "sweepIntervalMinutes": 15,
  "resumeGraceMinutes": 5,
  "maxTitleLength": 42
}
```

## 常用命令

```bash
# 打开交互式演进树网页（含 Antigravity + Codex）
python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py open

# 查看所有追踪中的任务（可按 --source antigravity|codex 或 --status 筛选）
python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py list

# 演练检查哪些已完成会话已满 24 小时待归档
python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py sweep --dry-run

# 立即执行一次 24 小时归档清理
python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py sweep

# 演练批量归档超过 7 天未活跃的 Codex 旧会话（可通过 codex unarchive 恢复）
python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py codex-cleanup --older-than-days 7 --dry-run
```

## 运行测试

```bash
python3 -m unittest discover -s tests -v
```

## License

[MIT](./LICENSE)
