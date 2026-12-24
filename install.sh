#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC_DIR="${SCRIPT_DIR}/plugin"
DEST_DIR="${HOME}/.gemini/config/plugins/task-lifecycle"

DRY_RUN=0
WITH_SCHEDULE=0

for arg in "$@"; do
  case "$arg" in
    --dry-run)
      DRY_RUN=1
      ;;
    --with-schedule)
      WITH_SCHEDULE=1
      ;;
    -h|--help)
      echo "Usage: ./install.sh [--dry-run] [--with-schedule]"
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 1
      ;;
  esac
done

run_cmd() {
  if [ "$DRY_RUN" -eq 1 ]; then
    echo "[dry-run] $*"
  else
    "$@"
  fi
}

run_cmd mkdir -p "${DEST_DIR}/rules" "${DEST_DIR}/skills/task-lifecycle" "${DEST_DIR}/scripts"
run_cmd cp "${SRC_DIR}/plugin.json" "${DEST_DIR}/plugin.json"
run_cmd cp "${SRC_DIR}/hooks.json" "${DEST_DIR}/hooks.json"
run_cmd cp "${SRC_DIR}/rules/AGENTS.md" "${DEST_DIR}/rules/AGENTS.md"
run_cmd cp "${SRC_DIR}/skills/task-lifecycle/SKILL.md" "${DEST_DIR}/skills/task-lifecycle/SKILL.md"
run_cmd cp "${SRC_DIR}/scripts/lifecycle.py" "${DEST_DIR}/scripts/lifecycle.py"
run_cmd cp "${SRC_DIR}/scripts/stop_hook.py" "${DEST_DIR}/scripts/stop_hook.py"
run_cmd cp "${SRC_DIR}/scripts/codex_stop_hook.py" "${DEST_DIR}/scripts/codex_stop_hook.py"
run_cmd cp "${SRC_DIR}/scripts/viewer_template.html" "${DEST_DIR}/scripts/viewer_template.html"
run_cmd chmod +x "${DEST_DIR}/scripts/lifecycle.py" "${DEST_DIR}/scripts/stop_hook.py" "${DEST_DIR}/scripts/codex_stop_hook.py"
echo "Installed Antigravity task-lifecycle plugin to: ${DEST_DIR}"

# Sync Codex skill & stop hook script if ~/.codex exists
if [ -d "${HOME}/.codex" ]; then
  CODEX_SKILL_DEST="${HOME}/.codex/skills/task-lifecycle"
  run_cmd mkdir -p "${CODEX_SKILL_DEST}"
  run_cmd cp "${SCRIPT_DIR}/codex/skills/task-lifecycle/SKILL.md" "${CODEX_SKILL_DEST}/SKILL.md"

  CODEX_SCRIPTS_DEST="${HOME}/.codex/scripts"
  run_cmd mkdir -p "${CODEX_SCRIPTS_DEST}"
  run_cmd cp "${SRC_DIR}/scripts/codex_stop_hook.py" "${CODEX_SCRIPTS_DEST}/task_lifecycle_stop_hook.py"
  run_cmd chmod +x "${CODEX_SCRIPTS_DEST}/task_lifecycle_stop_hook.py"

  echo "Installed Codex skill to: ${CODEX_SKILL_DEST}"
  echo "Installed Codex stop hook script to: ${CODEX_SCRIPTS_DEST}/task_lifecycle_stop_hook.py"
fi

if [ "$WITH_SCHEDULE" -eq 1 ]; then
  if [ "$DRY_RUN" -eq 1 ]; then
    echo "[dry-run] python3 ${DEST_DIR}/scripts/lifecycle.py schedule --action install --interval-minutes 30"
  else
    python3 "${DEST_DIR}/scripts/lifecycle.py" schedule --action install --interval-minutes 30 >/dev/null || true
    echo "Installed OS periodic sweep schedule (every 30m)."
  fi
fi

echo "Done. To uninstall later, run: ./uninstall.sh"
