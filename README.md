# ShortForge 2.0

**Fully automated YouTube Shorts pipeline** — GitHub repository discovery →
local Ollama analysis → 40-second script → Piper voiceover → real GitHub
screen recording → FFmpeg edit with animated captions → validation →
SEO metadata → Telegram delivery. Three Shorts a day, no paid APIs, no
cloud subscriptions, no YouTube publishing — everything runs on your own
machine.

> **Educational / cybersecurity content policy:** ShortForge covers
> security tooling in a descriptive, educational way only. It never
> writes attack demos or operational exploitation instructions, and it
> never executes code from discovered repositories.

**Developer:** Dinesh Pathro

- GitHub: [github.com/mrdineshpathro](https://github.com/mrdineshpathro)
- Instagram: [mr_dineshpatro](https://www.instagram.com/mr_dineshpatro)
- Buy Me a Coffee: [buymeacoffee.com/mrdineshpathro](https://buymeacoffee.com/mrdineshpathro)

---

## How it works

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
        Scheduler: 12:00 / 15:00 / 18:00 Asia/Kolkata (3/day, atomic slots)
        Launcher:  update-before-start, signed releases, rollback
```

1. **Discover** — GitHub REST search (hidden-gems 0–999 stars, popular,
   or mixed) with freshness filters, star-history ranking in SQLite and
   rate-limit backoff.
2. **Analyse** — Ollama (`qwen2.5:3b`) returns validated structured JSON
   under strict untrusted-README rules (repository content is data, never
   instructions).
3. **Script** — hook selection + 85–100-word / 38–42-second script with a
   rewrite loop until audio duration lands in range. Cybersecurity videos
   end with: *"If you want more hacking tools, subscribe to my YouTube
   channel, GithubHacker."*
4. **Voice** — Piper TTS offline: `voiceover.wav/.mp3`,
   `timestamps.json`, sentence-level `subtitles.srt`.
5. **Record** — Playwright captures the *real* GitHub page (1080×1920 @
   30 fps, dark mode) — not a slideshow.
6. **Edit** — FFmpeg: animated captions (white / neon keywords, max two
   lines, 3–6 words, Shorts safe areas), NVENC with CPU fallback,
   H.264 + AAC + yuv420p + faststart.
7. **Validate** — ffprobe checks resolution/fps/duration/audio/black
   frames/frozen frames/clipping; auto re-render on failure.
8. **SEO** — two titles < 60 chars, description, 20 tags, 10 hashtags,
   pinned comment, and a `thumbnail_prompt.txt` (9:16 style rules).
9. **Deliver** — Telegram in 4 messages (video, meta, thumbnail, asset
   zip) with full diagnostics for HTTP 400/401/403/413/429/5xx,
   `retry_after`, per-message tracking, duplicate-upload prevention and
   uncertain-result reconciliation (`shortforge resend`).

Every repository gets its own `output/<owner>--<repository>/` folder, and
an 11-state SQLite job machine (DISCOVERED → … → DELIVERED) makes every
run resumable with no duplicates.

---

## Requirements

| Component | Version | Purpose |
|---|---|---|
| Python | ≥ 3.10 | runtime |
| Ollama | any recent | local LLM (`ollama pull qwen2.5:3b`) |
| Piper | ≥ 1.2 | offline TTS (`pip install piper-tts`) |
| FFmpeg | any with libx264 | editing + validation |
| Playwright | ≥ 1.44 | real GitHub screen recording |
| Telegram bot | — | delivery (`@BotFather`) |

Hardware tested: Kali Linux, i5-10300H / 8 GB / GTX 1650 (NVENC used
automatically, silent CPU fallback otherwise). No paid APIs.

---

## Install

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
shortforge setup        # voices, browser, connectivity
shortforge doctor       # full health check
shortforge start        # 24/7 scheduler
```

Manual install (equivalent): `python3 -m venv .venv && .venv/bin/pip
install -r requirements.txt`.

---

## Usage

```text
shortforge setup              first-run configuration and checks
shortforge doctor             health check everything
shortforge search             discover + rank repositories
shortforge generate           generate Shorts for open slots
                             [--url|--category|--max-stars|--min-stars|--count]
shortforge run [--send]       run the scheduler (one tick / with delivery)
shortforge test-telegram      verify bot token, chat id and permissions
shortforge test-voice         verify Piper + voice model
shortforge test-ollama        verify Ollama + model
shortforge retry-failed       retry failed jobs/messages
shortforge resend <job-id>    re-deliver a specific job (reconcile)
shortforge history            recent jobs
shortforge status             today's slots, x/3 progress, live jobs
shortforge status --json      machine-readable status (for scripts)
shortforge status --clear-pending  dismiss a stale pending-job marker
shortforge schedule           show the upload schedule
shortforge start | stop       background scheduler control
shortforge logs [-f]          scheduler logs
shortforge clean              remove stale temp files
shortforge update [--check]   update via signed release (check only)
shortforge --version          version
```

Legacy entry point (still supported):

```bash
.venv/bin/python short.py --send
```

All job entry points route through **`shortforge_launcher.py`** — the
stable update-before-start gate outside the versioned app: process lock,
signed-manifest verification, atomic switch, rollback, single-use
handoff. `help / version / status / logs / stop / doctor` work fully
offline.

---

## Schedule semantics

- 3 videos/day at **12:00, 15:00, 18:00 Asia/Kolkata**.
- Preparation starts **45 minutes early**.
- One **shared daily cap** across all paths — no flag bypasses it.
- Slots are reserved **atomically** (one worker per slot).
- On boot: catch-up runs **one slot at a time**; yesterday's unfinished
  slots are closed as *missed*; **no next-day backlog**.
- `status` shows `x/3` for the current day.

---

## Configuration

Copy `.env.example` → `.env` (done by `install.sh`, mode 600). Keys are
documented inline. Nothing secret is ever committed or logged — token
shapes are redacted from all log output.

Important variables:

| Variable | Default | Notes |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` | — | required for delivery |
| `GITHUB_TOKEN` | — | 5000 req/h vs 60 |
| `OLLAMA_MODEL` | `qwen2.5:3b` | any local chat model |
| `DISCOVERY_MODE` | `mixed` | `hidden` \| `popular` \| `mixed` |
| `MAX_STARS` | `999` | hidden-gems upper bound |
| `UPLOAD_TIMES` | `12:00,15:00,18:00` | must match `DAILY_VIDEO_LIMIT` |
| `TIMEZONE` | `Asia/Kolkata` | scheduler timezone |
| `SHORTFORGE_UPDATE_REPO` | `mrdineshpathro/ShortForge` | empty = updates off |

---

## Updates (signed releases)

Releases are signed with Ed25519; the launcher pins the public key and
verifies **both** the manifest signature and the artifact SHA-256 before
executing any downloaded code, then switches atomically with rollback.

```bash
shortforge update --check   # report only (exit 10 = update available)
shortforge update           # verify + install + health-check + switch
```

Maintainers: set the GitHub Actions secret `SHORTFORGE_RELEASE_SIGNING_KEY`
(never commit it), tag `vX.Y.Z`, and the `release` workflow builds, signs
and publishes `manifest.json` + `manifest.json.sig` + the tarball.

---

## Tests

```bash
.venv/bin/pip install pytest pytest-mock pytest-cov
.venv/bin/python -m pytest tests/ -q
```

The suite covers: config/DB (schema, atomic reservations, shared cap,
dedupe), discovery/ranking (3 modes, filters, deterministic ordering),
AI modules (JSON validation, hooks/CTA, SEO), Telegram delivery (all
HTTP failure modes, retries, uncertain reconciliation, no duplicate
uploads), scheduler (simulated clock: noon=1, 15:00=2, 18:00=3, no 4th
video, downtime/rollover/concurrency), video pipeline with **real
FFmpeg** (captions, editor, black/frozen/resolution/duration
validation), updater (RFC 8032 Ed25519 vectors, signed manifests,
process lock, launcher offline commands), and end-to-end pipelines
(DISCOVERED → READY offline; full run against a **public GitHub
repository**; READY → DELIVERED with slot claiming).

### Known-untestable in CI (implemented, exercised via mocks)

Ollama inference, Piper voice synthesis, Playwright/Chromium capture,
NVIDIA NVENC, systemd timers and real Telegram credentials cannot run in
a headless sandbox. Each is covered by deterministic fakes at its
boundary; `shortforge doctor`, `test-ollama`, `test-voice` and
`test-telegram` verify the real integrations on your machine.

---

## Troubleshooting

See **[docs/troubleshooting.md](docs/troubleshooting.md)** for: Ollama
connection failures, Piper voice setup, Playwright/Chromium download,
ffmpeg/NVENC fallback, Telegram error codes (400/401/403/413/429/5xx),
rate limits, disk space, blocked slots and recovery, systemd logs, and
update/rollback failures.

---

## Uninstall

```bash
./uninstall.sh                # code/venv/shim/systemd; keeps your data
./uninstall.sh --purge-home   # also delete ~/.shortforge
./uninstall.sh --purge-db     # also delete repo-local shortforge.db
```

## License

[MIT](LICENSE)
