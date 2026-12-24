# Task Lifecycle — Antigravity & Codex 跨端全自动任务标题、24h 缓冲归档与演进树

一套轻量、零外部依赖（仅依赖 Python 3 标准库）的全局自动化插件，将 **Antigravity** 和 **Codex** 的原生会话列表升级为自动化 To-Do List，并共用同一棵跨项目、跨端全生命周期演进树（Lifecycle Tree）。

## 核心能力

1. **动态会话标题（原生列表即 To-Do）**
   - 自动将当前会话标题更新为单字符状态图标 + 凝练进展，彻底取代静态过时的初始摘要：
     - `⚪` `todo`：已明确但尚未开始
     - `🔵` `in_progress`：正在排查或实施中
     - `🟠` `waiting_user`：等待用户决策、验收或补充信息
     - `🟣` `waiting_external`：等待外部依赖或第三方反馈
     - `✅` `done`：任务已完成（进入 24 小时归档缓冲期）
     - `📦` `archived`：已自动归档封存
2. **可配置的闭环 Stop Hook（含闲聊与一次性对话豁免）**
   - Antigravity 与 Codex 均配有 `Stop` Hook，且共享闲聊过滤（如「好的」「谢谢」「ok」）：
     - `strict`（默认）：若本轮有实质进展但 Agent 忘记同步，结束前提醒一次（最多一次，不会死循环）。
     - `passive`：仅做复聊取消归档与后台清扫，不打断对话。
     - `async_command`：触发自定义的异步后台命令（如接入轻量小模型总结），零等待、零主模型额外回合。
   - 纯一次性问答或临时查询可使用 `sync --ephemeral` 或 `ignore` 跳过演进树入库，保持树结构干净。
3. **24 小时缓冲期自动归档 + 非阻塞异步清扫 + 原生定时任务**
   - 任务标记为 `done`（`✅`）后保留 **24 小时**缓冲期；到期自动归档并封存节点（`📦`）；缓冲期内复聊会自动取消倒计时切回 `🔵`。
   - 对话触发的定期清扫默认通过脱离主进程的后台子进程执行（`asyncSweep: true`），不卡住当前会话；并支持 `schedule` 子命令注册系统原生定时任务（macOS `launchd` / Linux `systemd --user`）。
4. **跨项目、跨端演进树 + 父节点发现 + 双向对账 + 冷热分片**
   - 集中存储在 `~/.gemini/antigravity/lifecycle/`（不污染项目 Git 仓库），同步生成 `LIFECYCLE.md` 与离线交互式网页 `viewer.html`（内置环引用防护，不会因异常 `parentId` 丢失节点或栈溢出）。
   - 支持 `find` 检索历史节点、新会话自动联想候选父节点 `suggestedParents`、`reconcile` 与远端会话双向对账、以及 `compact` 按月拆出冷归档分片（`archive/YYYY-MM.json`）。
5. **工程可靠性保障（零第三方依赖）**
   - **短锁隔离**：`FileLock` 仅包裹本地 JSON 读写，HTTP / Codex `app-server` 通信与批量操作全部锁外执行，避免多窗口并发卡死。
   - **JSON-RPC 真超时**：`codex app-server --stdio` 读写采用独立守护线程 + `Queue` 计时器，超时立即清理子进程。
   - **Codex SQLite 版本自适应**：自动扫描 `CODEX_HOME/state_*.sqlite` 最高版本，并在缺表/缺字段时自动降级查询。
   - **跨平台锁与原子落盘**：兼容 POSIX `fcntl` / Windows `msvcrt`，所有 JSON / Markdown / HTML 写入均走同目录临时文件 + `os.replace`。

## 环境要求

- macOS / Linux / Windows（原生 Python 3.10+ 或 Git Bash / WSL）
- Python 3.10+（零第三方包依赖）
- Antigravity 和/或 Codex CLI

## 快速安装与卸载

```bash
git clone https://github.com/HarryHe12/task-lifecycle.git
cd task-lifecycle
chmod +x install.sh uninstall.sh
./install.sh                  # 或 ./install.sh --with-schedule 同时注册 30 分钟原生定时归档
```

`install.sh` 会自动完成以下安装（支持 `--dry-run` 预演）：
- **Antigravity 插件**：安装到 `~/.gemini/config/plugins/task-lifecycle/`（包含 `rules/AGENTS.md`、`skills/task-lifecycle/SKILL.md`、`hooks.json` 及核心脚本）。
- **Codex 集成**（当检测到 `~/.codex` 目录存在时）：
  - 安装 Skill 到 `~/.codex/skills/task-lifecycle/SKILL.md`
  - 安装 Stop Hook 脚本到 `~/.codex/scripts/task_lifecycle_stop_hook.py`

需要卸载时运行（默认保留历史数据，传入 `--purge-data` 才删除历史目录）：

```bash
./uninstall.sh [--dry-run] [--purge-data]
```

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
├── install.sh                                 # 一键安装/更新脚本（支持 --dry-run / --with-schedule）
├── uninstall.sh                               # 一键卸载脚本（支持 --dry-run / --purge-data）
├── plugin/                                    # Antigravity 插件主体
│   ├── plugin.json                            # 插件清单
│   ├── hooks.json                             # Antigravity Stop Hook 配置
│   ├── rules/AGENTS.md                        # 全局同步规范
│   ├── skills/task-lifecycle/SKILL.md         # Antigravity Skill
│   └── scripts/
│       ├── lifecycle.py                       # 核心引擎（同步、渲染、后台归档、对账、冷热分片、定时任务）
│       ├── stop_hook.py                       # Antigravity Stop Hook
│       ├── codex_stop_hook.py                 # Codex Stop Hook
│       └── viewer_template.html               # 交互式演进树 HTML 模板
├── codex/
│   └── skills/task-lifecycle/SKILL.md         # Codex Skill
└── tests/
    └── test_lifecycle.py                      # 单元测试
```

## 配置调整

首次运行后会自动生成 `~/.gemini/antigravity/lifecycle/config.json`，完整默认配置如下（与代码 `DEFAULT_CONFIG` 严格一致）：

```json
{
  "bufferHours": 24,
  "sweepIntervalMinutes": 15,
  "resumeGraceMinutes": 5,
  "maxTitleLength": 42,
  "titleLanguage": "zh",
  "stopHookMode": "strict",
  "asyncHookCommand": "",
  "asyncSweep": true,
  "lazyHtmlRender": false,
  "archiveRetentionDays": 90,
  "trivialInputs": []
}
```

- `stopHookMode`：`"strict"`（默认提醒一次）/ `"passive"`（不打断）/ `"async_command"`（异步调用 `asyncHookCommand`）。
- `titleLanguage`：`"zh"`（默认中文）/ `"en"` / `"auto"`。
- `lazyHtmlRender`：设为 `true` 时，`sync` 仅刷新 `LIFECYCLE.md`，`viewer.html` 延迟到执行 `render` 或 `open` 时按需生成。
- `archiveRetentionDays`：执行 `compact` 时将已归档超过该天数的节点转入 `archive/YYYY-MM.json`。

## 常用命令

```bash
# 打开交互式演进树网页（含 Antigravity + Codex + 冷归档历史）
python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py open

# 查看追踪中的任务（支持 --source / --status / --include-cold）
python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py list

# 检索历史任务以关联 --parent-id
python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py find --project "<项目>" --query "<关键词>" --include-cold

# 忽略一次性闲聊或只改标题不入树
python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py ignore --conversation-id "<id>" --remove-node

# 双向对账（同步远端手动改名、已归档或已删除会话）
python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py reconcile --dry-run

# 演练/执行 24 小时缓冲归档
python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py sweep --dry-run
python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py sweep

# 注册或查看系统原生定时巡检（launchd / systemd）
python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py schedule --action status
python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py schedule --action install --interval-minutes 30

# 将超期已归档节点拆入按月冷分片
python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py compact --older-than-days 90 --dry-run

# 演练批量归档超过 7 天未活跃的 Codex 旧会话（可通过 codex unarchive 恢复）
python3 ~/.gemini/config/plugins/task-lifecycle/scripts/lifecycle.py codex-cleanup --older-than-days 7 --dry-run
```

## 运行测试

```bash
python3 -m unittest discover -s tests -v
```

## License

[MIT](./LICENSE)
