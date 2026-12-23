<div align="center">

# ⚡ ShortForge

### *On-demand YouTube Shorts pipeline — entirely on your own machine*

![Release](https://img.shields.io/github/v/release/mrdineshpathro/ShortForge?style=flat-square&label=release&color=blue)
![Python](https://img.shields.io/badge/python-%E2%89%A53.10-3776AB?style=flat-square&logo=python&logo=white)
![License: MIT](https://img.shields.io/badge/license-MIT-green?style=flat-square)
![CI](https://github.com/mrdineshpathro/ShortForge/actions/workflows/release.yml/badge.svg)
![Tests](https://github.com/mrdineshpathro/ShortForge/actions/workflows/test.yml/badge.svg)

🐙 GitHub discovery → 🧠 local Ollama analysis → ✍️ 40-second script →
🎙️ Piper voiceover → 🎬 real GitHub screen recording → 🎞️ FFmpeg edit
with animated captions → ✅ validation → 🏷️ SEO metadata → 📲 Telegram
delivery — **as many Shorts as you ask for, no paid APIs, no cloud
subscriptions, no YouTube publishing.**

**Developer:** Dinesh Pathro &nbsp;•&nbsp; 🐙
[github.com/mrdineshpathro](https://github.com/mrdineshpathro)
&nbsp;•&nbsp; 📸
[instagram/mr_dineshpatro](https://www.instagram.com/mr_dineshpatro)
&nbsp;•&nbsp; ☕
[buymeacoffee.com/mrdineshpathro](https://buymeacoffee.com/mrdineshpathro)

</div>

> [!IMPORTANT]
> **Educational / cybersecurity content policy:** ShortForge covers
> security tooling in a descriptive, educational way only. It never
> writes attack demos or operational exploitation instructions, and it
> never executes code from discovered repositories.

---

## ✨ Highlights

- 🆓 **100% free & open-source** — no paid APIs, no cloud subscriptions
- ▶️ **On demand** — run `shortforge run`, say how many videos you
  want (1–20) — each video is sent to Telegram as soon as it's ready
- 🧠 **Runs locally** — Ollama + Piper + FFmpeg + Playwright on your
  own hardware (NVENC when a GPU is present, silent CPU fallback)
- 🎬 **Real footage** — records the actual GitHub page at
  1080×1920 @ 30 fps in dark mode, never a slideshow
- 🔐 **Signed updates** — Ed25519 manifests, pinned public key,
  atomic switch with rollback
- 🛡️ **Safe by design** — repository content is data, never
  instructions; credentials are never committed or logged
- 📦 **Resumable** — 11-state SQLite job machine, atomic slots,
  zero duplicates, no next-day backlog
- 🎨 **Themes & digest** — `THEME=dark|light|ocean` (+`ACCENT_COLOR`)
  restyles cards, captions and watermark; opt-in weekly Telegram
  digest, manual any time with `stats --send`
- 🌐 **Localization β** — `LANGUAGE=en|hi|ta`: Hindi/Tamil scripts,
  CTAs and TTS routing (espeak `-v`, Piper `hi_IN`/`ta_IN` voices
  auto-found, Indic fonts auto-detected); Unicode captions
- 🖼️ **Real thumbnails** — a themed 1080×1920 JPG rendered locally
  from repo metadata + hook (the AI-prompt flow stays as fallback)

---

## 🗺️ How it works

```
┌──────────────┐   ┌──────────────┐   ┌──────────────┐   ┌──────────────┐
│  Discovery   │──▶│   Ollama     │──▶│ Script 40s   │──▶│ Piper TTS    │
│ REST search  │   │ qwen2.5:3b   │   │ 85-100 words │   │ voice + SRT  │
│ 3 modes      │   │ analysis     │   │ hooks + CTA  │   │ timestamps   │
└──────────────┘   └──────────────┘   └──────────────┘   └──────────────┘
                                                                 │
┌──────────────┐   ┌──────────────┐   ┌──────────────┐           ▼
│  Telegram    │◀──│ Validation   │◀──│  FFmpeg edit │   ┌──────────────┐
│ 4 messages   │   │ ffprobe +    │   │ captions,    │   │  Playwright  │
│ diagnostics  │   │ auto-retry   │   │ NVENC/x264   │◀──│ real GitHub  │
└──────────────┘   └──────────────┘   └──────────────┘   │ screen rec.  │
                                                         └──────────────┘
        On demand: run asks how many videos (atomic slots, batch send)
        Launcher:  update-before-start, signed releases, rollback
```

1. 🔍 **Discover** — GitHub REST search (hidden-gems 0–999 stars,
   popular, or mixed) with freshness filters, star-history ranking in
   SQLite and rate-limit backoff.
2. 🧠 **Analyse** — Ollama (`qwen2.5:3b`) returns validated structured
   JSON under strict untrusted-README rules (repository content is
   data, never instructions).
3. ✍️ **Script** — hook selection + 85–100-word / 38–42-second script
   with a rewrite loop until audio duration lands in range.
   Cybersecurity videos end with: *"If you want more hacking tools,
   subscribe to my YouTube channel, GithubHacker."*
4. 🎙️ **Voice** — Piper TTS offline: `voiceover.wav/.mp3`,
   `timestamps.json`, sentence-level `subtitles.srt`.
5. 🎬 **Record** — Playwright captures the *real* GitHub page
   (1080×1920 @ 30 fps, dark mode) — not a slideshow.
6. 🎞️ **Edit** — FFmpeg: animated captions (white / neon keywords,
   max two lines, 3–6 words, Shorts safe areas), NVENC with CPU
   fallback, H.264 + AAC + yuv420p + faststart.
7. ✅ **Validate** — ffprobe checks resolution/fps/duration/audio/black
   frames/frozen frames/clipping; auto re-render on failure.
8. 🏷️ **SEO** — two titles < 60 chars, description, 20 tags, 10
   hashtags, pinned comment, and a `thumbnail_prompt.txt` (9:16 style
   rules).
9. 📲 **Deliver** — Telegram in 4 messages (video, meta, thumbnail,
   asset zip) with full diagnostics for HTTP 400/401/403/413/429/5xx,
   `retry_after`, per-message tracking, duplicate-upload prevention and
   uncertain-result reconciliation (`shortforge resend`).

Every repository gets its own `output/<owner>--<repository>/` folder,
and an 11-state SQLite job machine (DISCOVERED → … → DELIVERED) makes
every run resumable with no duplicates.

---

## 🛠️ Requirements

| Component | Version | Purpose |
|---|---|---|
| 🐍 Python | ≥ 3.10 | runtime |
| 🧠 Ollama | any recent | local LLM (`ollama pull qwen2.5:3b`) |
| 🎙️ Piper | ≥ 1.2 | offline TTS (`pip install piper-tts`) |
| 🎞️ FFmpeg | any with libx264 | editing + validation |
| 🎭 Playwright | ≥ 1.44 | real GitHub screen recording |
| 📲 Telegram bot | — | delivery (`@BotFather`) |

> [!NOTE]
> **Hardware tested:** Kali Linux, i5-10300H / 8 GB / GTX 1650 —
> NVENC is used automatically when a real GPU is present, with a silent
> CPU (`libx264`) fallback otherwise. **No paid APIs, ever.**

---

## 📦 Install

```bash
git clone https://github.com/mrdineshpathro/ShortForge.git
cd ShortForge
./install.sh
```

`install.sh` creates `.venv`, installs dependencies + Playwright
Chromium, seeds `.env`, installs the `shortforge` command, and enables
the systemd user timer when available.

Then:

```bash
$EDITOR .env            # TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, GITHUB_TOKEN
shortforge setup        # 🧰 voices, browser, connectivity
shortforge doctor       # 🩺 full health check
shortforge run          # ▶️ asks how many videos you want
```

> [!TIP]
> Manual install (equivalent): `python3 -m venv .venv &&
> .venv/bin/pip install -r requirements.txt`. Re-running
> `./install.sh` any time is safe — it is fully idempotent.

### 📱 Termux (Android)

ShortForge runs natively on Termux — FFmpeg editing and the full
pipeline on your phone, with Ollama / Piper / Chromium offloaded to
your PC over the LAN (`OLLAMA_BASE_URL`, `TTS_COMMAND`,
`CAPTURE_BACKEND=cdp`), an **offline card renderer**
(`CAPTURE_BACKEND=card`), and **proot full-parity**
(`termux/proot-setup.sh` — everything local, no PC). See
**[docs/termux.md](docs/termux.md)** for the Android setup guide,
Doze/wake-lock handling and the device checklist.

---

## 🎮 Usage

<details>
<summary><b>🧰 Setup & health checks</b></summary>

- `shortforge setup` — first-run configuration and checks
- `shortforge doctor` — health check everything
- `shortforge test-telegram` — verify bot token, chat id and permissions
- `shortforge test-voice` — verify Piper + voice model
- `shortforge test-ollama` — verify Ollama + model

</details>

<details>
<summary><b>🔍 Discovery & generation</b></summary>

- `shortforge search` — discover + rank repositories
- `shortforge generate` — generate Shorts for open slots
  (`--url` / `--category` / `--max-stars` / `--min-stars` / `--count`)
- `shortforge run [--count N]` — asks how many videos you want (or
  takes `--count`), generates them and sends each one by one, with
  the title + GitHub link in every message
  (`--send` = deliver already-generated READY videos only)

</details>

<details>
<summary><b>📺 Status & history</b></summary>

- `shortforge status` — today's delivered count + slot states, live
  jobs (add `--json` for scripts, `--clear-pending` to dismiss a
  stale pending-job marker)
- `shortforge schedule` — slot bookkeeping (on-demand mode, no fixed
  times)
- `shortforge history` — recent jobs
- `shortforge stats [--days N] [--json] [--send]` — lifetime metrics:
  repos, star growth, success rate, cap usage, uploads, Telegram
  sends; `--send` pushes the report to Telegram
- `shortforge logs [-f]` — app logs

</details>

<details>
<summary><b>🔁 Recovery & delivery</b></summary>

- `shortforge retry-failed` — retry failed jobs/messages
- `shortforge resend <job-id>` — re-deliver a specific job (reconcile)
- `shortforge clean` — remove stale temp files
- `shortforge start | stop` — legacy: `start` disables old auto-start
  services (on-demand mode), `stop` stops leftovers

</details>

<details>
<summary><b>⬆️ Updates & meta</b></summary>

- `shortforge update [--check]` — update via signed release
- `shortforge --version` — version

</details>

**Legacy entry point (still supported):**

```bash
.venv/bin/python short.py --send
```

> [!IMPORTANT]
> All job entry points route through **`shortforge_launcher.py`** — the
> stable update-before-start gate outside the versioned app: process
> lock, signed-manifest verification, atomic switch, rollback,
> single-use handoff. `help / version / status / logs / stop / doctor`
> work fully **offline**.

---

## 🎯 On-demand semantics

- ▶️ **You ask, it makes** — `shortforge run` asks how many videos
  you want (1–20, or `--count N`); nothing is generated or sent
  unless you run it
- 📦 **One batch** — all N videos are generated first, then sent to
  Telegram together (video + meta + thumbnail + zip per video)
- 🎯 **Per-run quota** — the number you type is that run's quota,
  on top of anything already delivered today
- 🔒 Every video still goes through **atomic slot reservation** (one
  worker per slot — no duplicates)
- 🩹 Failed jobs can be re-run with `retry-failed`; interrupted
  prepares recover automatically — never a stuck slot
- 📊 `status` shows today's delivered count and slot states

---

## ⚙️ Configuration

Copy `.env.example` → `.env` (done by `install.sh`, mode 600). Keys
are documented inline. Nothing secret is ever committed or logged —
token shapes are redacted from all log output.

| Variable | Default | Notes |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` | — | required for delivery |
| `GITHUB_TOKEN` | — | 5000 req/h vs 60 |
| `OLLAMA_MODEL` | `qwen2.5:3b` | any local chat model |
| `DISCOVERY_MODE` | `mixed` | `hidden` \| `popular` \| `mixed` |
| `MAX_STARS` | `999` | hidden-gems upper bound |
| `UPLOAD_TIMES` | `12:00,15:00,18:00` | internal slot labels (legacy; must match `DAILY_VIDEO_LIMIT`) |
| `TIMEZONE` | `Asia/Kolkata` | date/timezone bookkeeping |
| `SHORTFORGE_UPDATE_REPO` | `mrdineshpathro/ShortForge` | empty = updates off |

---

## 🔐 Updates (signed releases)

Releases are signed with **Ed25519**; the launcher pins the public key
and verifies **both** the manifest signature and the artifact SHA-256
before executing any downloaded code, then switches atomically with
rollback.

```bash
shortforge update --check   # 📡 report only (exit 10 = update available)
shortforge update           # 🔐 verify + install + health-check + switch
```

> [!WARNING]
> Maintainers: set the GitHub Actions secret
> `SHORTFORGE_RELEASE_SIGNING_KEY` (**never commit it**). The
> `release` workflow then builds, signs and publishes
> `manifest.json` + `manifest.json.sig` + the tarball for
> `vX.Y.Z`.

Latest release: **[📥 Download the latest release](https://github.com/mrdineshpathro/ShortForge/releases/latest)**

---

## 🧪 Tests

```bash
.venv/bin/pip install pytest pytest-mock pytest-cov
.venv/bin/python -m pytest tests/ -q
```

The suite (141 tests) covers:

- 🗄️ **config/DB** — schema, atomic reservations, shared cap, dedupe
- 🔍 **discovery/ranking** — 3 modes, filters, deterministic ordering
- 🧠 **AI modules** — JSON validation, hooks/CTA, SEO
- 📲 **Telegram delivery** — all HTTP failure modes, retries,
  uncertain reconciliation, no duplicate uploads
- ⏰ **scheduler** — simulated clock: noon=1, 15:00=2, 18:00=3,
  no 4th video, downtime/rollover/concurrency
- 🎞️ **video pipeline** — with **real FFmpeg**: captions, editor,
  black/frozen/resolution/duration validation
- 🔐 **updater** — RFC 8032 Ed25519 vectors, signed manifests,
  process lock, launcher offline commands
- 🧬 **end-to-end** — DISCOVERED → READY offline; full run against a
  **public GitHub repository**; READY → DELIVERED with slot claiming

> [!NOTE]
> **Known-untestable in CI** (implemented, exercised via mocks):
> Ollama inference, Piper voice synthesis, Playwright/Chromium
> capture, NVIDIA NVENC, systemd timers and real Telegram credentials
> cannot run in a headless sandbox. Each is covered by deterministic
> fakes at its boundary; `shortforge doctor`, `test-ollama`,
> `test-voice` and `test-telegram` verify the **real** integrations
> on your machine.

---

## 🩺 Troubleshooting

See **[docs/troubleshooting.md](docs/troubleshooting.md)** for:
Ollama connection failures, Piper voice setup, Playwright/Chromium
download, ffmpeg/NVENC fallback, Telegram error codes
(400/401/403/413/429/5xx), rate limits, disk space, stuck or blocked
slots and recovery, systemd logs, and update/rollback failures.

---

## 🗑️ Uninstall

```bash
./uninstall.sh                # code/venv/shim/systemd; keeps your data
./uninstall.sh --purge-home   # also delete ~/.shortforge
./uninstall.sh --purge-db     # also delete repo-local shortforge.db
```

---

## 📄 License

[MIT](LICENSE) — made with ❤️ by
[Dinesh Pathro](https://github.com/mrdineshpathro)
