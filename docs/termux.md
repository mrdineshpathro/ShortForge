# 📱 ShortForge on Termux (Android)

ShortForge runs natively on [Termux](https://termux.dev) with three
LAN/offload swaps for the components that cannot run on Android.
This guide is the full setup; also see `docs/troubleshooting.md`.

> [!NOTE]
> **What works natively:** scheduler, discovery, analysis client,
> FFmpeg editing (CPU `libx264`), validation, SEO, Telegram delivery,
> SQLite resume, signed updates, launcher.
> **What is offloaded:** Ollama (PC), Piper (PC or `espeak-ng`
> locally), Chromium capture (PC via CDP).

---

## 1. Install packages

```bash
pkg update && pkg install python ffmpeg fontconfig espeak-ng openssh
pkg install termux-services      # optional: boot persistence
```

| Package | Why |
|---|---|
| `python` | ≥ 3.10 runtime |
| `ffmpeg` | editing + validation (libx264, CPU) |
| `fontconfig` | DejaVu fonts for captions |
| `espeak-ng` | offline fallback voice (`TTS_ENGINE=espeak`) |
| `openssh` | `TTS_COMMAND`/ssh to your PC for Piper |
| `termux-services` | keep `shortforge start` alive across reboots |

Then clone and run the installer (it detects Termux automatically):

```bash
git clone https://github.com/mrdineshpathro/ShortForge.git
cd ShortForge
./install.sh
```

---

## 2. Configure `.env` for Android

```bash
$EDITOR .env
```

Minimum additions compared to a desktop install:

```dotenv
# 🧠 analysis: your PC's Ollama (Termux has no native Ollama)
OLLAMA_BASE_URL=http://192.168.1.10:11434

# 🎙️ voice: pick ONE
TTS_ENGINE=espeak                    # local, offline, robotic voice …
# … or Piper running on the PC over ssh (natural voice):
# TTS_COMMAND=ssh user@pc piper --output-file {wav} < {txt}

# 🎬 capture: record through Chrome on the PC
CAPTURE_BACKEND=cdp
PLAYWRIGHT_CDP_ENDPOINT=http://192.168.1.10:9222
```

Then:

```bash
shortforge setup      # voices, browser, connectivity
shortforge doctor     # now shows Platform/Font/Capture backend/TTS rows
```

---

## 3. Screen recording over CDP (real GitHub footage)

Chromium cannot run on Android, so the phone **drives** a browser on
your PC and captures it with the Chrome DevTools Protocol — still a
genuine recording of the live GitHub page (1080×1920, dark mode).

On the PC (same LAN), start Chrome/Chromium with remote debugging:

```bash
google-chrome --remote-debugging-port=9222 --headless=new \
  --window-size=1080,1920
# or any Chromium build; only port 9222 on the LAN is needed
```

Verify from the phone:

```bash
curl http://192.168.1.10:9222/json/version   # should return JSON
shortforge doctor                            # Capture backend: OK
```

> [!WARNING]
> `--remote-debugging-port` must not be exposed beyond your LAN
> (it is a full-control port). Use a trusted home/office network.

---

## 4. Background survival (Android Doze)

Android kills background work aggressively. Without this, jobs die
mid-run (the scheduler closes them safely as *missed*, but you want
videos, not tombstones):

```bash
termux-wake-lock                 # before starting the scheduler
```

Also: **Settings → Apps → Termux → Battery → Unrestricted**
(may read "Allow background activity" depending on the vendor).

With `termux-services` installed, `./install.sh` creates
`$PREFIX/etc/sv/shortforge/run`, which holds the wake-lock and runs
`shortforge start` with auto-restart:

```bash
sv up shortforge        # start now
sv-enable shortforge    # start on boot (if sv-enable exists)
sv status shortforge
```

Manual alternative (no termux-services):

```bash
termux-wake-lock && shortforge start
```

---

## 5. Device checklist (manual — CI cannot run Android)

- [ ] `./install.sh` completes; `shortforge doctor` shows
      `Platform: Termux`
- [ ] `Font` row OK (DejaVu from `fontconfig`, or Android Roboto)
- [ ] `Ollama` row OK against `OLLAMA_BASE_URL` (PC reachable)
- [ ] `TTS` row OK (`espeak-ng` or custom `TTS_COMMAND`)
- [ ] `Capture backend: cdp … OK` with Chrome running on the PC
- [ ] `shortforge test-telegram` passes
- [ ] `shortforge generate` produces `voiceover.wav` +
      `recording.webm` + `final_short.mp4` (CPU render, minutes)
- [ ] One scheduled delivery arrives in Telegram at slot time
- [ ] Phone sleeps 1 h with `termux-wake-lock` held → scheduler alive
      (`shortforge status` still advances)
- [ ] `shortforge update --check` reaches GitHub and verifies the
      signed manifest

---

## 6. Performance notes

- **Render time:** the phone's SoC encodes 40 s of 1080×1920 H.264
  in roughly 2–6 minutes — well inside the 45-minute prep window.
  Sustained load can thermal-throttle; keep the phone cool/charged.
- **Storage:** venv + fonts + models ≈ 1.5–2 GB under `~/ShortForge`
  and `~/.shortforge`.
- **RAM:** `qwen2.5:3b` runs on the *PC*; the phone only talks HTTP.
- **No NVENC:** expected — `hardware.py` falls back to `libx264`
  automatically (doctor shows `Encoder: CPU libx264`).

---

## 7. Troubleshooting

| Symptom | Fix |
|---|---|
| `Chromium cannot run natively` warning at install | Expected — set `CAPTURE_BACKEND=cdp` (§3) |
| `espeak failed` / no voice | `pkg install espeak-ng`, recheck `shortforge doctor` TTS row |
| Slots close as `missed` while charging | Wake-lock not held — §4 |
| `Cannot reach CDP endpoint` | Chrome not started with `--remote-debugging-port`, wrong IP, or LAN isolation (AP client isolation) |
| `pip` fails building `piper-phonemize` | Expected on Bionic — use `TTS_ENGINE=espeak` or `TTS_COMMAND` (§2) |
| Fonts missing for captions | `pkg install fontconfig` or set `FONT_FILE` |

More: [troubleshooting.md](troubleshooting.md).
