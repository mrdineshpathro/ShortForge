#!/usr/bin/env bash
# ============================================================
# ShortForge installer (section 16)
#   - creates the stable ~/.shortforge tree OUTSIDE the repo
#   - creates .venv inside the repo and installs dependencies
#   - installs the shortforge console command
#   - seeds .env from .env.example on first run
#   - installs systemd user units when available
# Safe to re-run (idempotent).
# ============================================================
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SF_HOME="${SHORTFORGE_HOME:-$HOME/.shortforge}"
PYTHON="${PYTHON:-python3}"
MIN_PY=3.10

info()  { printf '\033[1;34m[shortforge]\033[0m %s\n' "$*"; }
warn()  { printf '\033[1;33m[shortforge]\033[0m %s\n' "$*"; }
die()   { printf '\033[1;31m[shortforge]\033[0m %s\n' "$*" >&2; exit 1; }

# --- 0. prerequisites -------------------------------------------------------
command -v "$PYTHON" >/dev/null 2>&1 || die "python3 not found (need >= $MIN_PY)"
"$PYTHON" - <<'EOF' || die "Python >= 3.10 required"
import sys
raise SystemExit(0 if sys.version_info >= (3, 10) else 1)
EOF

info "Repository : $REPO_DIR"
info "Stable home: $SF_HOME"

# Termux (Android) — drives platform-specific decisions below
IS_TERMUX=0
case "${PREFIX:-}" in *com.termux*) IS_TERMUX=1 ;; esac
[ -d /data/data/com.termux ] && IS_TERMUX=1
if [ "$IS_TERMUX" = 1 ]; then
    info "Platform   : Termux (Android) — see docs/termux.md"
fi

# --- 1. stable launcher tree (outside versioned app) ------------------------
mkdir -p "$SF_HOME"/{releases,backups,config,data,output,logs}
info "Stable home ready ($SF_HOME)"

# --- 2. virtual environment -------------------------------------------------
if [ ! -x "$REPO_DIR/.venv/bin/python" ]; then
    info "Creating virtual environment (.venv)…"
    "$PYTHON" -m venv "$REPO_DIR/.venv"
else
    info "Virtual environment already exists — reusing."
fi
VENV_PY="$REPO_DIR/.venv/bin/python"

# --- 3. dependencies --------------------------------------------------------
info "Installing dependencies (requirements.txt)…"
"$VENV_PY" -m pip install --upgrade pip -q
"$VENV_PY" -m pip install -q -r "$REPO_DIR/requirements.txt"
"$VENV_PY" -m pip install -q -e "$REPO_DIR" 2>/dev/null \
    || "$VENV_PY" -m pip install -q "$REPO_DIR"
info "Dependencies installed."

# --- 4. Playwright browser (screen recording of real GitHub pages) ----------
if [ "$IS_TERMUX" = 1 ]; then
    warn "Termux: Chromium cannot run natively on Android — skipping download."
    warn "  Use CAPTURE_BACKEND=cdp + PLAYWRIGHT_CDP_ENDPOINT=http://<pc>:9222"
    warn "  to record through a browser on your LAN (docs/termux.md)."
elif ! "$VENV_PY" -c "import playwright" >/dev/null 2>&1; then
    warn "playwright module missing — screen recording will be unavailable."
else
    if [ ! -d "${PLAYWRIGHT_BROWSERS_PATH:-$HOME/.cache/ms-playwright}" ] \
       || [ -z "$(ls -A "${PLAYWRIGHT_BROWSERS_PATH:-$HOME/.cache/ms-playwright}" 2>/dev/null)" ]; then
        info "Downloading Chromium for Playwright (one-time, ~150 MB)…"
        "$VENV_PY" -m playwright install chromium \
            || warn "Chromium download failed — run later: .venv/bin/python -m playwright install chromium"
    else
        info "Playwright browsers already present."
    fi
fi

# --- 5. ffmpeg / ffprobe ----------------------------------------------------
if command -v ffmpeg >/dev/null 2>&1 && command -v ffprobe >/dev/null 2>&1; then
    info "ffmpeg/ffprobe found."
else
    warn "ffmpeg/ffprobe not on PATH."
    if [ "$IS_TERMUX" = 1 ]; then
        warn "  Termux: pkg install ffmpeg"
    else
        warn "  Kali/Debian: sudo apt install ffmpeg"
    fi
    warn "  (required for editing and validation)"
fi

# --- 6. Ollama --------------------------------------------------------------
if command -v ollama >/dev/null 2>&1; then
    info "ollama found."
else
    warn "ollama not found — required for analysis/script/SEO."
    if [ "$IS_TERMUX" = 1 ]; then
        warn "  Termux has no native Ollama — point OLLAMA_BASE_URL at"
        warn "  your PC's Ollama (http://<pc>:11434), see docs/termux.md."
    else
        warn "  Install: https://ollama.com/download  then: ollama pull qwen2.5:3b"
    fi
fi

# --- 7. Piper voice model ---------------------------------------------------
PIPER_DIR="${PIPER_VOICE_DIR:-$HOME/.local/share/piper/voices}"
if ls "$PIPER_DIR"/*.onnx >/dev/null 2>&1; then
    info "Piper voice model found in $PIPER_DIR"
else
    warn "No Piper voice model found (looked in $PIPER_DIR)."
    warn "  shortforge test-voice prints exact download commands."
    if [ "$IS_TERMUX" = 1 ]; then
        warn "  Termux: Piper's phonemizer wheels are glibc-only — use"
        warn "  TTS_ENGINE=espeak (pkg install espeak-ng) or TTS_COMMAND"
        warn "  pointing at Piper on your PC (docs/termux.md)."
    fi
fi

# --- 8. .env ----------------------------------------------------------------
if [ ! -f "$REPO_DIR/.env" ]; then
    cp "$REPO_DIR/.env.example" "$REPO_DIR/.env"
    chmod 600 "$REPO_DIR/.env"
    info "Seeded $REPO_DIR/.env from .env.example — EDIT IT before running."
else
    info ".env already exists — left untouched."
fi

# --- 9. console shim --------------------------------------------------------
BIN_DIR="${SHORTFORGE_BIN_DIR:-$HOME/.local/bin}"
mkdir -p "$BIN_DIR"
SHIM="$BIN_DIR/shortforge"
cat > "$SHIM" <<SHIM_EOF
#!/usr/bin/env bash
# ShortForge stable launcher shim (generated by install.sh)
# Runs the launcher under the project venv so the update gate can
# import the application; falls back to system python3 if needed.
VENV_PY="$REPO_DIR/.venv/bin/python"
if [ -x "\$VENV_PY" ]; then
    exec "\$VENV_PY" "$REPO_DIR/shortforge_launcher.py" "\$@"
fi
exec "$REPO_DIR/shortforge_launcher.py" "\$@"
SHIM_EOF
chmod +x "$SHIM"
info "Command installed: $SHIM"
case ":$PATH:" in
    *":$BIN_DIR:"*) ;;
    *)
        if [ "$IS_TERMUX" = 1 ] && [ -f "$HOME/.bashrc" ]; then
            grep -Fq "$BIN_DIR" "$HOME/.bashrc" 2>/dev/null \
                || { echo "export PATH=\"\$PATH:$BIN_DIR\"" >> "$HOME/.bashrc"
                     info "Added $BIN_DIR to ~/.bashrc"; }
        else
            warn "Add $BIN_DIR to PATH:  export PATH=\"\$PATH:$BIN_DIR\""
        fi
        ;;
esac

# --- 10. scheduler service (systemd, or termux-services on Android) ---------
if command -v systemctl >/dev/null 2>&1 && [ -d "${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user" ]; then
    UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
    mkdir -p "$UNIT_DIR"
    for unit in shortforge.service shortforge.timer; do
        if [ -f "$REPO_DIR/systemd/$unit" ]; then
            sed "s|@REPO_DIR@|$REPO_DIR|g" "$REPO_DIR/systemd/$unit" \
                > "$UNIT_DIR/$unit"
        fi
    done
    systemctl --user daemon-reload 2>/dev/null || true
    systemctl --user enable --now shortforge.timer 2>/dev/null \
        && info "systemd user timer enabled (shortforge.timer)." \
        || warn "Could not enable systemd timer (non-fatal)."
elif [ "$IS_TERMUX" = 1 ]; then
    if command -v sv >/dev/null 2>&1; then
        SV_DIR="$PREFIX/etc/sv/shortforge"
        mkdir -p "$SV_DIR"
        sed "s|@REPO_DIR@|$REPO_DIR|g" "$REPO_DIR/termux/shortforge.run" \
            > "$SV_DIR/run"
        chmod +x "$SV_DIR/run"
        if command -v sv-enable >/dev/null 2>&1; then
            sv-enable shortforge 2>/dev/null \
                && info "termux-services unit installed + enabled." \
                || warn "Installed; enable with: sv-enable shortforge"
        else
            sv up shortforge 2>/dev/null \
                && info "termux-services unit installed (sv up shortforge)." \
                || warn "Start later with: sv up shortforge"
        fi
    else
        warn "termux-services not installed — boot persistence unavailable."
        warn "  pkg install termux-services   (then re-run ./install.sh)"
        warn "  Manual start: shortforge start  (hold termux-wake-lock!)"
    fi
else
    info "systemd user session not available — skip timer install."
fi

# --- 10b. Android watchdog (periodic liveness probe) ------------------------
# termux-job-scheduler takes a script (no arguments), so install a
# wrapper. Every 15 min (Android's minimum) it revives `shortforge
# start` if an OEM task-killer or Doze stopped it.
if [ "$IS_TERMUX" = 1 ]; then
    WD_SCRIPT="$BIN_DIR/shortforge-watchdog"
    cat > "$WD_SCRIPT" <<WD_EOF
#!/data/data/com.termux/files/usr/bin/sh
# ShortForge watchdog wrapper (generated by install.sh)
export PATH="\$HOME/.local/bin:\$PATH"
exec shortforge watchdog
WD_EOF
    chmod +x "$WD_SCRIPT"
    if command -v termux-job-scheduler >/dev/null 2>&1; then
        termux-job-scheduler --script "$WD_SCRIPT" --job-id 4242 \
            --period-ms 900000 --persisted true --network none \
            --battery-not-low false >/dev/null 2>&1 \
            && info "Watchdog registered: every 15 min, survives reboot." \
            || warn "Watchdog registration failed — run manually:
  termux-job-scheduler --script $WD_SCRIPT --job-id 4242 --period-ms 900000 --persisted true"
    else
        warn "termux-job-scheduler not found (pkg install termux-api)"
        warn "  — watchdog not registered; run 'shortforge watchdog' manually."
    fi
fi

# --- 11. legacy compatibility ----------------------------------------------
if [ ! -e "$REPO_DIR/.venv/bin/python" ]; then
    die "venv creation failed"
fi
info "Legacy entry point available: $REPO_DIR/.venv/bin/python short.py --send"

# --- 12. verify -------------------------------------------------------------
info "Running doctor…"
"$VENV_PY" "$REPO_DIR/shortforge_launcher.py" doctor || warn "doctor reported issues (see above)."

info "Install complete."
info "Next steps:"
info "  1. edit $REPO_DIR/.env   (Telegram + GitHub keys)"
info "  2. shortforge setup        (voices, browser, connectivity)"
info "  3. shortforge doctor       (full health check)"
info "  4. shortforge start        (24/7 scheduler)"
if [ "$IS_TERMUX" = 1 ]; then
    info "Termux extras:"
    info "  termux-wake-lock              before starting (anti-Doze)"
    info "  unrestricted battery for Termux app (Android settings)"
    info "  full Android guide: docs/termux.md"
    if [ -d "${PREFIX:-}/var/lib/proot-distro/instances/ubuntu" ]; then
        info "  proot Ubuntu detected — full parity: proot-distro login ubuntu"
    else
        info "  full parity (piper + chromium, no PC): termux/proot-setup.sh"
    fi
fi
