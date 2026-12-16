#!/usr/bin/env bash
# Uninstall opencode-provider-sync for the current user (Linux/macOS).
# Never touches OpenCode configuration files. Backups and other tool data are kept
# unless --purge-data is given explicitly.
set -euo pipefail

INSTALL_ROOT="${XDG_DATA_HOME:-$HOME/.local/share}/opencode-provider-sync"
BIN_DIR="${OPENCODE_PROVIDER_SYNC_BIN_DIR:-$HOME/.local/bin}"
WRAPPER="$BIN_DIR/opencode-provider-sync"
PURGE=0
REMOVE_SCHEDULE=1

usage() {
  cat <<'EOF'
Usage: uninstall.sh [--purge-data] [--keep-schedule]

Removes the CLI wrapper and the scheduled update (if installed).
OpenCode configuration files are never modified.

  --purge-data     Also delete the tool's virtual environment, backups, cache and state
                   (${XDG_DATA_HOME:-~/.local/share}/opencode-provider-sync).
  --keep-schedule  Do not remove the scheduled update entry.
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --purge-data) PURGE=1 ;;
    --keep-schedule) REMOVE_SCHEDULE=0 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "error: unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

if [ "$REMOVE_SCHEDULE" -eq 1 ]; then
  if [ -x "$WRAPPER" ]; then
    "$WRAPPER" uninstall-schedule --yes || echo "Warning: could not remove scheduled update entry." >&2
  else
    echo "CLI wrapper not found; remove any leftover cron/launchd entry manually if needed."
  fi
fi

if [ -e "$WRAPPER" ]; then
  rm -f "$WRAPPER"
  echo "Removed CLI wrapper: $WRAPPER"
else
  echo "No CLI wrapper found at $WRAPPER"
fi

if [ -d "$INSTALL_ROOT" ]; then
  if [ "$PURGE" -eq 1 ]; then
    rm -rf "$INSTALL_ROOT"
    echo "Removed tool data directory: $INSTALL_ROOT"
  else
    echo "Kept tool data (including backups): $INSTALL_ROOT"
    echo "To remove it later: $0 --purge-data"
  fi
fi
echo "OpenCode configuration files were not modified."
