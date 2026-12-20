#!/usr/bin/env bash
# ============================================================
# ShortForge uninstaller (section 16)
#   - disables/removes systemd user units
#   - removes the console shim
#   - removes the repo virtual environment
#   - optionally purges ~/.shortforge (config, data, releases)
#     with --purge-home; default KEEPS user data.
# ============================================================
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SF_HOME="${SHORTFORGE_HOME:-$HOME/.shortforge}"
BIN_DIR="${SHORTFORGE_BIN_DIR:-$HOME/.local/bin}"
PURGE_HOME=0
PURGE_DB=0

for arg in "$@"; do
    case "$arg" in
        --purge-home) PURGE_HOME=1 ;;
        --purge-db)   PURGE_DB=1 ;;
        -h|--help)
            cat <<EOF
Usage: ./uninstall.sh [--purge-home] [--purge-db]

  (no flags)       remove code, venv, shim and systemd units;
                   KEEP ~/.shortforge (config/data) and the repo .env
  --purge-home     also delete ~/.shortforge entirely
                   (releases, backups, logs, data DB copy)
  --purge-db       also delete the repo-local shortforge.db
EOF
            exit 0
            ;;
        *) echo "unknown option: $arg (see --help)" >&2; exit 2 ;;
    esac
done

info() { printf '\033[1;34m[shortforge]\033[0m %s\n' "$*"; }

# --- 1. stop any running scheduler ------------------------------------------
info "Stopping scheduler (if running)…"
"$REPO_DIR/shortforge_launcher.py" stop >/dev/null 2>&1 || true

# --- 2. systemd units -------------------------------------------------------
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
if command -v systemctl >/dev/null 2>&1; then
    systemctl --user disable --now shortforge.timer 2>/dev/null || true
    systemctl --user disable --now shortforge.service 2>/dev/null || true
fi
rm -f "$UNIT_DIR/shortforge.service" "$UNIT_DIR/shortforge.timer" 2>/dev/null || true
command -v systemctl >/dev/null 2>&1 && systemctl --user daemon-reload 2>/dev/null || true
info "systemd units removed."

# --- 3. console shim --------------------------------------------------------
rm -f "$BIN_DIR/shortforge"
info "Removed $BIN_DIR/shortforge"

# --- 4. virtual environment -------------------------------------------------
if [ -d "$REPO_DIR/.venv" ]; then
    rm -rf "$REPO_DIR/.venv"
    info "Removed .venv"
fi

# --- 5. optional data purge -------------------------------------------------
if [ "$PURGE_HOME" = 1 ]; then
    rm -rf "$SF_HOME"
    info "Removed $SF_HOME (releases, backups, logs, data)"
else
    info "Kept $SF_HOME (use --purge-home to delete)"
fi

if [ "$PURGE_DB" = 1 ]; then
    rm -f "$REPO_DIR/shortforge.db" "$REPO_DIR/shortforge.db-wal" \
          "$REPO_DIR/shortforge.db-shm"
    info "Removed repo-local shortforge.db"
fi

# --- 6. .env kept by default (credentials) ----------------------------------
if [ -f "$REPO_DIR/.env" ]; then
    info "Kept $REPO_DIR/.env (delete manually to remove credentials)"
fi

info "Uninstall complete. Repository source was left in place:"
info "  $REPO_DIR"
