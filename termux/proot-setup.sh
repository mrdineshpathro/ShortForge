#!/data/data/com.termux/files/usr/bin/bash
# ============================================================
# ShortForge proot full-parity bootstrap (docs/termux.md §8)
#
# Creates an Ubuntu (glibc) environment inside proot where EVERY
# component runs locally on the phone — no PC/LAN needed:
#   * Piper TTS (manylinux wheels install on glibc)
#   * Playwright Chromium (arm64 build, when Playwright ships one)
#   * optional Ollama (linux-arm64) — see the commented block below
#
# Idempotent: safe to re-run. Run it FROM Termux, not from proot.
# ============================================================
set -euo pipefail

info()  { printf '[proot] %s\n' "$*"; }
warn()  { printf '[proot] WARNING: %s\n' "$*" >&2; }
die()   { printf '[proot] ERROR: %s\n' "$*" >&2; exit 1; }

command -v proot-distro >/dev/null 2>&1 \
    || die "proot-distro not found — run: pkg install proot-distro"

INSTANCE_DIR="${PREFIX:-/data/data/com.termux/files/usr}/var/lib/proot-distro/instances/ubuntu"
if [ ! -d "$INSTANCE_DIR" ]; then
    info "Installing Ubuntu instance (first run, ~300 MB)…"
    proot-distro install ubuntu
else
    info "Ubuntu instance already present — reusing."
fi

info "Bootstrapping ShortForge inside proot (this takes a few minutes)…"
proot-distro login ubuntu -- bash -s <<'INPROOT'
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

echo "[in-proot] apt dependencies…"
apt-get update -qq
apt-get install -y -qq --no-install-recommends \
    git ca-certificates curl \
    python3 python3-venv python3-pip \
    ffmpeg fonts-dejavu-core espeak-ng >/dev/null

echo "[in-proot] ShortForge checkout…"
cd /root
if [ ! -d ShortForge/.git ]; then
    git clone --depth 1 https://github.com/mrdineshpathro/ShortForge.git
else
    (cd ShortForge && git pull --ff-only || true)
fi
cd ShortForge

echo "[in-proot] Python environment…"
if [ ! -x .venv/bin/python ]; then
    python3 -m venv .venv
fi
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.txt
.venv/bin/pip install -q -e . 2>/dev/null || .venv/bin/pip install -q .

echo "[in-proot] Piper TTS (glibc wheels work here)…"
.venv/bin/pip install -q piper-tts \
    || echo "[in-proot] piper install failed — use TTS_ENGINE=espeak"

echo "[in-proot] Playwright Chromium (arm64 availability varies)…"
.venv/bin/python -m playwright install --with-deps chromium \
    || {
        echo "[in-proot] Chromium unavailable on this architecture —"
        echo "           use CAPTURE_BACKEND=card (offline) or CDP."
    }

# ------------------------------------------------------------
# OPTIONAL — Ollama inside proot (fully local analysis):
#   curl -fL -o /tmp/ollama.tgz \
#     https://github.com/ollama/ollama/releases/latest/download/ollama-linux-arm64.tgz
#   tar -xzf /tmp/ollama.tgz -C /usr/local
#   ollama serve &   # then set OLLAMA_BASE_URL=http://127.0.0.1:11434
# ------------------------------------------------------------

echo "[in-proot] done — launch with:"
echo "    proot-distro login ubuntu"
echo "    cd /root/ShortForge && .venv/bin/python shortforge_launcher.py doctor"
INPROOT

info "Full-parity environment ready."
info "Use it:  proot-distro login ubuntu"
info "          cd /root/ShortForge && .venv/bin/python shortforge_launcher.py start"
info "Inside proot you can drop the LAN offloads (.env):"
info "  - OLLAMA_BASE_URL=http://127.0.0.1:11434  (if Ollama installed)"
info "  - TTS_ENGINE=piper                         (piper installed here)"
info "  - CAPTURE_BACKEND=local                    (chromium installed here)"
