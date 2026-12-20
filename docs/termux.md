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
pkg install termux-services termux-api   # optional: persistence + watchdog
```

| Package | Why |
|---|---|
| `python` | ≥ 3.10 runtime |
| `ffmpeg` | editing + validation (libx264, CPU) |
| `fontconfig` | DejaVu fonts for captions |
| `espeak-ng` | offline fallback voice (`TTS_ENGINE=espeak`) |
| `openssh` | `TTS_COMMAND`/ssh to your PC for Piper |
| `termux-services` | keep `shortforge start` alive across reboots |
| `termux-api` | `termux-job-scheduler` for the 15-min watchdog |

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

# 🎬 capture — pick ONE:
CAPTURE_BACKEND=cdp                          # real recording via PC browser
PLAYWRIGHT_CDP_ENDPOINT=http://192.168.1.10:9222
# … or fully offline (no PC at all): a generated metadata card —
# CAPTURE_BACKEND=card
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

### 🎴 Offline card capture (`CAPTURE_BACKEND=card`)

No PC at all? Opt in to the **offline preview renderer** — FFmpeg
generates a real 1080×1920/30fps dark card from the repository's
metadata (name, stars, description, topics, analysis summary) and the
pipeline treats it exactly like a recording.

```dotenv
CAPTURE_BACKEND=card
```

> [!IMPORTANT]
> `auto` **never** silently substitutes a card for a live recording —
> this mode is strictly opt-in, and `shortforge doctor` labels it
> `card (offline preview — not a live recording)`. The card is honest
> metadata footage, not a capture of the GitHub page.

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

### Watchdog heartbeat (installed by `./install.sh`)

OEM task-killers still win sometimes. `./install.sh` registers a
**15-minute Android job** (Android's minimum period) that runs
`shortforge watchdog`: it probes the shared process lock and, if the
scheduler is gone, revives it (`sv up` → systemd → detached spawn, in
that order). The watchdog only restarts the *process* — it never
touches jobs, slots or the daily cap (v2.1.0 recovery handles any
interrupted work).

```bash
shortforge watchdog --check   # exit 0 = running, 3 = not running
termux-job-scheduler -p       # list registered Android jobs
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
- [ ] `shortforge watchdog --check` → exit 0 while scheduler runs;
      kill `shortforge start` → `shortforge watchdog` revives it
      (and `termux-job-scheduler -p` lists job 4242)
- [ ] `CAPTURE_BACKEND=card` renders `recording.webm` offline and the
      full pipeline delivers it
- [ ] (optional) `termux/proot-setup.sh` completes; `doctor` passes
      **inside** `proot-distro login ubuntu` with piper + chromium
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

## 6b. Hindi / Tamil narration (β)

```dotenv
LANGUAGE=hi        # or ta
TTS_ENGINE=espeak  # on-device: espeak-ng picks the voice via -v hi / -v ta
```

- **Piper (LAN PC or proot):** download the matching voice —
  `python3 -m piper.download_voices hi_IN-pratham-medium` (Tamil:
  `ta_IN-rasa_female-medium`) — with no `PIPER_VOICE` set, ShortForge
  now **auto-finds** `hi_IN*`/`ta_IN*` voices in the usual folders;
  `shortforge doctor` flags a **MISMATCH** for a manually set voice
  whose prefix doesn't match `LANGUAGE`.
- **Fonts:** DejaVu has no Devanagari/Tamil glyphs — install
  Noto Sans Devanagari/Tamil (or Lohit); ShortForge **auto-detects**
  them for `LANGUAGE=hi/ta`, else set `FONT_FILE` manually or
  captions will render as boxes.
- SEO metadata (titles/tags) stays **English on purpose** — GitHub
  key terms drive discoverability.

## 7. Full parity via proot (no PC at all)

Native Termux offloads Ollama/Piper/Chromium to a PC. If you want
**everything local on the phone**, bootstrap Ubuntu (glibc) inside
proot — Piper's wheels, Playwright's Chromium and Ollama's
linux-arm64 binary all install there:

```bash
./termux/proot-setup.sh          # from Termux (idempotent, ~2 GB)
proot-distro login ubuntu
cd /root/ShortForge
.venv/bin/python shortforge_launcher.py doctor
```

Inside proot you can relax the LAN offloads in `.env`
(`OLLAMA_BASE_URL=http://127.0.0.1:11434`, `TTS_ENGINE=piper`,
`CAPTURE_BACKEND=local`).

> [!NOTE]
> Playwright's Chromium arm64 build availability varies by release —
> if the download fails, the script says so and `CAPTURE_BACKEND=card`
> remains your offline fallback. Everything else (editing, delivery,
> scheduler) is identical to desktop.

## 8. Troubleshooting

| Symptom | Fix |
|---|---|
| `Chromium cannot run natively` warning at install | Expected — set `CAPTURE_BACKEND=cdp` (§3) or `card` (§3) |
| Scheduler dies overnight despite wake-lock | Watchdog not registered — `pkg install termux-api`, re-run `./install.sh`; check `termux-job-scheduler -p` |
| `espeak failed` / no voice | `pkg install espeak-ng`, recheck `shortforge doctor` TTS row |
| Slots close as `missed` while charging | Wake-lock not held — §4 |
| `Cannot reach CDP endpoint` | Chrome not started with `--remote-debugging-port`, wrong IP, or LAN isolation (AP client isolation) |
| `pip` fails building `piper-phonemize` | Expected on Bionic — use `TTS_ENGINE=espeak` or `TTS_COMMAND` (§2) |
| Fonts missing for captions | `pkg install fontconfig` or set `FONT_FILE` |

More: [troubleshooting.md](troubleshooting.md).
