#!/usr/bin/env bash
set -euo pipefail

DEST_DIR="${HOME}/.gemini/config/plugins/task-lifecycle"
CODEX_SKILL_DEST="${HOME}/.codex/skills/task-lifecycle"
CODEX_HOOK_SCRIPT="${HOME}/.codex/scripts/task_lifecycle_stop_hook.py"
DATA_DIR="${TASK_LIFECYCLE_DATA_DIR:-${HOME}/.gemini/antigravity/lifecycle}"

DRY_RUN=0
PURGE_DATA=0

for arg in "$@"; do
  case "$arg" in
    --dry-run)
      DRY_RUN=1
      ;;
    --purge-data)
      PURGE_DATA=1
      ;;
    -h|--help)
      echo "Usage: ./uninstall.sh [--dry-run] [--purge-data]"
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

if [ -f "${DEST_DIR}/scripts/lifecycle.py" ]; then
  if [ "$DRY_RUN" -eq 1 ]; then
    python3 "${DEST_DIR}/scripts/lifecycle.py" schedule --action uninstall --dry-run >/dev/null 2>&1 || true
    echo "[dry-run] Uninstall OS sweep schedule if installed"
  else
    python3 "${DEST_DIR}/scripts/lifecycle.py" schedule --action uninstall >/dev/null 2>&1 || true
  fi
fi

if [ -d "${DEST_DIR}" ]; then
  run_cmd rm -rf "${DEST_DIR}"
  echo "Removed Antigravity plugin: ${DEST_DIR}"
fi

if [ -d "${CODEX_SKILL_DEST}" ]; then
  run_cmd rm -rf "${CODEX_SKILL_DEST}"
  echo "Removed Codex skill: ${CODEX_SKILL_DEST}"
fi

if [ -f "${CODEX_HOOK_SCRIPT}" ]; then
  run_cmd rm -f "${CODEX_HOOK_SCRIPT}"
  echo "Removed Codex stop hook script: ${CODEX_HOOK_SCRIPT}"
fi

if [ "$PURGE_DATA" -eq 1 ]; then
  if [ -d "${DATA_DIR}" ]; then
    run_cmd rm -rf "${DATA_DIR}"
    echo "Purged lifecycle data directory: ${DATA_DIR}"
  fi
else
  echo "Preserved lifecycle history at: ${DATA_DIR} (pass --purge-data to remove it)."
fi

if [ -f "${HOME}/.codex/hooks.json" ]; then
  echo "Reminder: if you configured hooks.Stop in ${HOME}/.codex/hooks.json, please remove the task_lifecycle_stop_hook.py entry manually."
fi
