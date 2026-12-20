# ShortForge troubleshooting

Quick diagnostics first:

```bash
shortforge doctor          # checks everything and prints fixes
shortforge status          # today's slots, live jobs, blocked slots
shortforge logs -f         # follow the scheduler log
```

Logs live in `logs/` (repo) and `~/.shortforge/logs/`. Tokens are
redacted automatically — never paste a raw token into an issue.

---

## `cannot load application (No module named 'dotenv')`

**Cause:** the `shortforge` command (or `shortforge_launcher.py`
directly) ran under **system python3**, which does not have the
application's dependencies — they live in the project `.venv`. Typical
after cloning without installing, or with an old launcher shim.

**Fix:**

```bash
cd ShortForge
./install.sh        # creates .venv, installs deps, regenerates the shim
shortforge setup
```

`./install.sh` is idempotent — re-running it is always safe. Once the
underlying cause is fixed, re-running the pended command clears the
marker automatically; `shortforge status --clear-pending` dismisses a
stale marker manually (the status output shows the exact re-run
command). If you invoke the launcher by hand, use the venv
interpreter:

```bash
.venv/bin/python shortforge_launcher.py setup
```

The launcher itself now falls back to `.venv` automatically (with a
warning that the update check was skipped for that one run); shims and
systemd units created by `install.sh` run the launcher **under** the
venv so update-before-start always applies.

---

## Ollama (analysis / script / SEO)

**Symptom:** `test-ollama` fails, jobs fail at ANALYZING with
connection refused.

1. Is the daemon running? `systemctl status ollama` / `ollama serve`.
2. Is the model pulled? `ollama pull qwen2.5:3b` (or the model named in
   `.env` → `OLLAMA_MODEL`).
3. Wrong URL? Default is `http://localhost:11434` (`OLLAMA_BASE_URL`).
4. Out of RAM? On 8 GB machines enable `RELEASE_OLLAMA_MEMORY=true` so
   models unload before rendering; or pick a smaller model
   (`qwen2.5:1.5b`).
5. Structured-output retries exhausted → the job fails with the raw
   model error in `error_history`. Re-run `shortforge generate` after
   fixing the model.

## Piper (voiceover)

**Symptom:** `test-voice` says binary or voice model missing.

```bash
pip install piper-tts                      # inside .venv
mkdir -p ~/.local/share/piper/voices
# exact wget commands are printed by: shortforge test-voice
```

- Point `PIPER_BIN` / `PIPER_VOICE` in `.env` if auto-detect fails.
- Voice lands outside 38–42 s → ShortForge rewrites the script up to 3
  times automatically; persistent misses are logged with the measured
  duration (`shortforge logs | grep duration`).

## Playwright / screen recording

**Symptom:** RECORDING stage fails with “Playwright is not installed” or
browser missing.

```bash
.venv/bin/python -m playwright install chromium
# Kali may also need:
.venv/bin/python -m playwright install-deps chromium
```

- Downloads are blocked? Set `PLAYWRIGHT_BROWSERS_PATH` to a pre-seeded
  browser directory.
- Headless environments need the usual shared libs
  (`libnss3`, `libatk1.0-0`, …) — `install-deps` handles apt systems.
- The recorder is a **real browser capture** of the GitHub page (dark
  mode, 1080×1920@30); it is not a slideshow, so it needs a working
  display stack (Xvfb on servers: `xvfb-run`).

## FFmpeg / encoding

**Symptom:** “ffmpeg not found” or slow renders.

```bash
sudo apt install ffmpeg        # Kali/Debian
ffmpeg -encoders | grep nvenc  # NVIDIA check
```

- GTX 1650: NVENC is used automatically; if the driver lacks NVENC the
  editor **falls back to libx264** transparently (log line
  “Hardware encode failed — falling back to libx264”).
- Force CPU: `FORCE_SOFTWARE_ENCODER=true`.
- Validation failures (black frames, frozen recording, wrong duration)
  trigger one automatic re-render; repeated failures store every problem
  in `error_history` — see `shortforge history`.

## Telegram delivery

Run `shortforge test-telegram` — it prints exact diagnostics for
getMe/getChat/posting-rights.

| Error | Meaning | Fix |
|---|---|---|
| 401 Unauthorized | bad bot token | recreate via @BotFather, update `.env` |
| 400 chat not found | wrong chat id | send the bot a message, read id via `@userinfobot`, set `TELEGRAM_CHAT_ID` |
| 403 Forbidden / kicked | bot removed from channel | re-add the bot as **administrator** with post permission |
| 413 Payload Too Large | video > 50 MB | ShortForge auto-compresses; if it still fails, lower `VIDEO_FPS`/CRF or free the 40 s budget |
| 429 retry_after | rate limit | automatic; waits respect `retry_after` (bounded ≤ 60 s per attempt) |
| 5xx | Telegram outage | automatic retries with backoff; after exhaustion the job stays pending |
| timeout during upload | uncertain result | slot is **blocked** (never auto-resent). Verify in Telegram, then `shortforge resend <job-id>` reconciles; `retry-failed` refuses uncertain videos |

Messages are tracked individually (video/meta/thumbnail/zip): a failed
extra message never re-uploads a confirmed video.

## GitHub discovery / rate limits

- `GitHub rate limited` → waits for reset automatically; add
  `GITHUB_TOKEN` for 5000 req/h.
- 401 → token invalid; 404 → repository renamed/removed.
- Too few results → widen `REPO_AGE_DAYS` (auto-expands 7 → 30 days),
  switch `DISCOVERY_MODE`, or raise `MAX_STARS` for hidden gems.

## Scheduler / slots

**Symptom:** status shows `0/3` or a slot stuck.

- `blocked` slot → uncertain upload; reconcile with `shortforge resend`.
- `missed` → the day's window passed during downtime (closed
  intentionally; **no next-day backlog** by design).
- `preparing (job FAILED)` → the prepare failed (Ollama down, etc.).
  Since v2.1.0 the scheduler recovers automatically: it re-arms the
  job for its delivery time and closes the slot as `missed` if it
  still fails — just keep `shortforge start` running. `shortforge
  status --json` shows the exact `job_stage` per slot.
- Boot after downtime → catch-up runs **one slot at a time**;
  re-running is safe (process lock + atomic reservation).
- Two processes fighting → the launcher's `~/.shortforge/shortforge.lock`
  prevents overlap; `shortforge status` shows who holds it.
- Manual `--force` still respects the daily cap of 3.

## systemd

```bash
systemctl --user status shortforge.timer shortforge.service
journalctl --user -u shortforge.service -n 100 --no-pager
shortforge logs -f
```

- Timer not firing → `systemctl --user list-timers | grep shortforge`.
- Reinstall units after moving the repo: re-run `./install.sh`.

## Updates / rollback

- `update --check` exits **10** when a newer stable release exists
  (drafts/prereleases/downgrades ignored).
- Install failures **roll back** to the previous release automatically
  and leave the job **pending (exit 75)** — nothing is silently skipped.
- “signature verification FAILED” → the artifact or manifest was tampered
  with or the wrong key signed it. Do **not** bypass; download from the
  official releases page.
- Interrupted install → recovered on next start
  (`~/.shortforge/install-in-progress.json`).
- Offline commands (`help`, `version`, `status`, `logs`, `stop`,
  `doctor`) never require the update service.

## Disk space

The pipeline requires ≥ 2 GB free on the output volume before starting
a job (`Insufficient disk space` error). Clean up with:

```bash
shortforge clean             # stale temp files
rm -rf output/*--*/recording_norm.mp4   # intermediates, if needed
```

## Getting help

```bash
shortforge doctor --verbose   # full report
shortforge history            # job list with error_history
```

Open an issue at [github.com/mrdineshpathro/ShortForge](https://github.com/mrdineshpathro/ShortForge)
with the `doctor` output (it is credential-safe).
