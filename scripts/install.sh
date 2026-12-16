#!/usr/bin/env bash
# Install opencode-provider-sync for the current user (Linux/macOS).
# Does not use sudo, does not modify OpenCode configuration and does not run an update.
# Optional daily schedule is installed only with --with-schedule.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
INSTALL_ROOT="${XDG_DATA_HOME:-$HOME/.local/share}/opencode-provider-sync"
VENV_DIR="$INSTALL_ROOT/venv"
BIN_DIR="${OPENCODE_PROVIDER_SYNC_BIN_DIR:-$HOME/.local/bin}"
WRAPPER="$BIN_DIR/opencode-provider-sync"
WITH_SCHEDULE=0
SCHEDULE_TIME="08:00"

usage() {
  cat <<'EOF'
Usage: install.sh [--with-schedule] [--schedule-time HH:MM]

Installs opencode-provider-sync into a private virtual environment under
${XDG_DATA_HOME:-~/.local/share}/opencode-provider-sync and creates a CLI wrapper
in ~/.local/bin (override with OPENCODE_PROVIDER_SYNC_BIN_DIR).

  --with-schedule       Also install the optional daily scheduled update (default 08:00).
  --schedule-time HH:MM Local time for the scheduled task (implies --with-schedule).
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --with-schedule) WITH_SCHEDULE=1 ;;
    --schedule-time)
      shift
      [ $# -gt 0 ] || { echo "error: --schedule-time requires HH:MM" >&2; exit 2; }
      SCHEDULE_TIME="$1"
      WITH_SCHEDULE=1
      ;;
    -h|--help) usage; exit 0 ;;
    *) echo "error: unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

PYTHON=""
for candidate in python3 python; do
  if command -v "$candidate" >/dev/null 2>&1; then
    if "$candidate" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1; then
      PYTHON="$(command -v "$candidate")"
      break
    fi
  fi
done
if [ -z "$PYTHON" ]; then
  echo "error: Python 3.10 or newer was not found in PATH." >&2
  exit 1
fi
echo "Using Python: $PYTHON ($("$PYTHON" -c 'import sys; print("%d.%d" % sys.version_info[:2])'))"

if [ ! -f "$REPO_DIR/pyproject.toml" ]; then
  echo "error: pyproject.toml not found in $REPO_DIR" >&2
  exit 1
fi

mkdir -p "$INSTALL_ROOT" "$BIN_DIR"
if [ ! -x "$VENV_DIR/bin/python" ]; then
  echo "Creating virtual environment: $VENV_DIR"
  "$PYTHON" -m venv "$VENV_DIR"
fi

echo "Installing opencode-provider-sync..."
"$VENV_DIR/bin/python" -m pip install --disable-pip-version-check --upgrade "$REPO_DIR"

cat > "$WRAPPER" <<EOF
#!/usr/bin/env sh
PYTHONUTF8=1 exec "$VENV_DIR/bin/python" -m opencode_provider_sync "\$@"
EOF
chmod +x "$WRAPPER"
echo "Installed CLI: $WRAPPER"
"$WRAPPER" --version

case ":$PATH:" in
  *":$BIN_DIR:"*) ;;
  *) echo "Note: $BIN_DIR is not on PATH. Add it to your shell profile to run 'opencode-provider-sync' directly." ;;
esac

if [ "$WITH_SCHEDULE" -eq 1 ]; then
  echo "Installing optional scheduled task (daily at $SCHEDULE_TIME)..."
  if ! "$WRAPPER" install-schedule --yes --time "$SCHEDULE_TIME"; then
    echo "Warning: scheduled task was not installed. Retry later with: opencode-provider-sync install-schedule" >&2
  fi
else
  echo "No scheduled task was installed (automatic updates are optional). Use --with-schedule to add one."
fi

echo
echo "Done. OpenCode configuration was not modified."
echo "Next steps:"
echo "  opencode-provider-sync discover"
echo "  opencode-provider-sync update --dry-run --diff"
echo "  opencode-provider-sync update"
