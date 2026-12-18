#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC_DIR="${SCRIPT_DIR}/plugin"
DEST_DIR="${HOME}/.gemini/config/plugins/task-lifecycle"

mkdir -p "${DEST_DIR}"
rsync -a --delete "${SRC_DIR}/" "${DEST_DIR}/"
chmod +x "${DEST_DIR}/scripts/lifecycle.py" "${DEST_DIR}/scripts/stop_hook.py" "${DEST_DIR}/scripts/codex_stop_hook.py"
echo "Installed Antigravity task-lifecycle plugin to: ${DEST_DIR}"

# Sync Codex skill & stop hook script if ~/.codex exists
if [ -d "${HOME}/.codex" ]; then
  CODEX_SKILL_DEST="${HOME}/.codex/skills/task-lifecycle"
  mkdir -p "${CODEX_SKILL_DEST}"
  cp "${SCRIPT_DIR}/codex/skills/task-lifecycle/SKILL.md" "${CODEX_SKILL_DEST}/SKILL.md"

  CODEX_SCRIPTS_DEST="${HOME}/.codex/scripts"
  mkdir -p "${CODEX_SCRIPTS_DEST}"
  cp "${SRC_DIR}/scripts/codex_stop_hook.py" "${CODEX_SCRIPTS_DEST}/task_lifecycle_stop_hook.py"
  chmod +x "${CODEX_SCRIPTS_DEST}/task_lifecycle_stop_hook.py"

  echo "Installed Codex skill to: ${CODEX_SKILL_DEST}"
  echo "Installed Codex stop hook script to: ${CODEX_SCRIPTS_DEST}/task_lifecycle_stop_hook.py"
fi
