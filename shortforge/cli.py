"""ShortForge command-line interface (section 15).

Rich-powered terminal UI with progress bars, status indicators and
useful errors. All job commands acquire the shared process lock and
run behind the stable launcher's update gate when invoked through it.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from rich.console import Console
from rich.panel import Panel
from rich.progress import (
    BarColumn, Progress, SpinnerColumn, TaskProgressColumn, TextColumn,
    TimeElapsedColumn,
)
from rich.table import Table
from rich.text import Text

from . import __version__
from .config import Config, ConfigError, load_config, load_env_file
from .logging_setup import setup_logging

console = Console()
log = logging.getLogger("shortforge.cli")

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_PENDING = 75


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _cfg(*, require_env: bool = False) -> Config:
    try:
        return load_config(require_env_file=require_env)
    except ConfigError as exc:
        console.print(f"[red]Configuration error:[/] {exc}")
        raise SystemExit(EXIT_ERROR) from exc


def _progress() -> Progress:
    return Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TaskProgressColumn(),
        TimeElapsedColumn(),
        console=console,
        transient=True,
    )


def _msg(text: str, style: str = "") -> None:
    console.print(f"[{style}]{text}[/]" if style else text)


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------
def cmd_setup(args: argparse.Namespace) -> int:
    """First-run setup: .env, directories, database, dependencies."""
    show_banner_if_tty()
    root = Path(__file__).resolve().parent.parent
    env_path = root / ".env"
    example = root / ".env.example"

    if not env_path.exists():
        if example.exists():
            shutil.copy(example, env_path)
            try:
                env_path.chmod(0o600)
            except OSError:
                pass
            _msg("Created .env from .env.example (permissions 600).",
                 "yellow")
        else:
            env_path.write_text("", encoding="utf-8")
            env_path.chmod(0o600)

    cfg = _cfg()

    table = Table(title="ShortForge setup", border_style="blue")
    table.add_column("Check")
    table.add_column("Result")
    ok = True

    def row(name: str, good: bool, detail: str = "") -> None:
        nonlocal ok
        table.add_row(name,
                      f"[green]OK[/]" if good else f"[red]{detail or 'FAIL'}[/]")
        if not good:
            ok = False

    row(".env file", env_path.exists())
    row("Output directory", cfg.output_dir.exists(), "cannot create")
    row("Log directory", cfg.log_dir.exists(), "cannot create")

    from .db import Database
    try:
        Database(cfg.db_path)
        row("SQLite database", True)
    except Exception as exc:  # noqa: BLE001
        row("SQLite database", False, str(exc))

    from .hardware import detect_hardware
    hw = detect_hardware(cfg)
    row("ffmpeg", bool(hw.ffmpeg_path),
        "install: sudo apt install ffmpeg")
    row("ffprobe", bool(hw.ffprobe_path),
        "install: sudo apt install ffmpeg")
    row("Encoder", True, "")
    table.add_row("Encoder selection", f"[cyan]{hw.encoder[1]}[/]")
    row("RAM", True, "")
    table.add_row(
        "Memory profile",
        f"[cyan]{hw.ram_total_mb} MB total"
        + (" (low-memory mode)" if hw.low_memory else "") + "[/]",
    )

    try:
        from .ai.ollama import OllamaClient
        oc = OllamaClient(cfg)
        if oc.ping():
            try:
                oc.ensure_ready()
                row("Ollama", True)
            except Exception as exc:  # noqa: BLE001
                row("Ollama", False, str(exc).splitlines()[0])
        else:
            row("Ollama", False, "not running (start ollama service)")
            ok = ok or True   # not fatal for setup itself
    except Exception as exc:  # noqa: BLE001
        row("Ollama", False, str(exc)[:80])

    try:
        from .tts.piper_voice import PiperVoice
        pv = PiperVoice(cfg)
        row("Piper TTS", pv.available,
            "pip install piper-tts + voice model" if not pv.available else "")
    except Exception as exc:  # noqa: BLE001
        row("Piper TTS", False, str(exc)[:80])

    try:
        from .capture.recorder import GitHubRecorder
        avail, msg = GitHubRecorder.available()
        if not avail:
            row("Playwright", False, msg.splitlines()[0])
        else:
            # package present ≠ browser present (stale cache after a
            # playwright upgrade killed runs — probe the binary too)
            b_ok, b_msg = GitHubRecorder.browser_installed()
            row("Playwright", b_ok, b_msg if not b_ok else "")
    except Exception as exc:  # noqa: BLE001
        row("Playwright", False, str(exc)[:80])

    console.print(table)
    if cfg.telegram_bot_token and cfg.telegram_chat_id:
        _msg("Telegram credentials present. Verify with: "
             "shortforge test-telegram", "green")
    else:
        _msg("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env "
             "(see .env.example).", "yellow")

    _msg("Setup complete. Next: shortforge doctor", "bold green")
    return EXIT_OK


def _github_rate_probe() -> tuple[str, str, str, bool]:
    """Live GitHub API reachability row for ``doctor --online``.

    Unauthenticated /rate_limit only — no token involved, nothing
    secret printed. Returns (name, status, detail, bad).
    """
    import urllib.request

    try:
        with urllib.request.urlopen(
                "https://api.github.com/rate_limit",
                timeout=5) as resp:  # noqa: S310 (fixed trusted host)
            payload = json.loads(resp.read().decode("utf-8"))
        remaining = (payload.get("resources", {})
                          .get("core", {})
                          .get("remaining"))
        return ("GitHub API", "OK",
                f"reachable, rate limit remaining: {remaining}", False)
    except Exception as exc:  # noqa: BLE001
        return ("GitHub API", "FAIL",
                f"unreachable ({str(exc)[:70]})", True)


def cmd_doctor(args: argparse.Namespace) -> int:
    """Deep health check — works offline for local components."""
    cfg = _cfg()
    table = Table(title=f"ShortForge doctor (v{__version__})",
                  border_style="blue")
    table.add_column("Component")
    table.add_column("Status")
    table.add_column("Detail")
    failures = 0

    def add(name: str, status: str, detail: str = "", bad: bool = False):
        nonlocal failures
        color = "red" if bad else "green"
        table.add_row(name, f"[{color}]{status}[/]", detail)
        if bad:
            failures += 1

    # Python
    py_ok = sys.version_info >= (3, 10)
    add("Python", "OK" if py_ok else "FAIL",
        sys.version.split()[0], bad=not py_ok)

    # Platform (Termux needs extra care — Doze, LAN offload)
    from .config import is_termux
    if is_termux():
        add("Platform", "Termux",
            "hold termux-wake-lock + unrestricted battery "
            "(docs/termux.md)")

    # ffmpeg / ffprobe / encoder
    from .hardware import detect_hardware
    hw = detect_hardware(cfg, force=True)
    add("ffmpeg", "OK" if hw.ffmpeg_path else "MISSING",
        hw.ffmpeg_path or "sudo apt install ffmpeg",
        bad=not hw.ffmpeg_path)
    add("ffprobe", "OK" if hw.ffprobe_path else "MISSING",
        hw.ffprobe_path or "sudo apt install ffmpeg",
        bad=not hw.ffprobe_path)
    add("Encoder", hw.encoder[1], "", bad=False)
    add("GPU", hw.gpu_name or "none (CPU mode)",
        f"{hw.gpu_vram_mb} MB VRAM" if hw.has_nvidia else "")

    # caption/brand font (auto-detected; Termux + Android paths included)
    font_ok = Path(cfg.font_file).exists()
    add("Font", "OK" if font_ok else "MISSING",
        cfg.font_file if font_ok else
        "set FONT_FILE or: pkg install fontconfig (Termux)",
        bad=not font_ok)

    # disk
    from .hardware import disk_free_gb
    free = disk_free_gb(cfg.output_dir)
    add("Disk space", f"{free:.1f} GB",
        "low (<2 GB)" if free < 2 else "", bad=free < 2)

    # database
    from .db import Database
    try:
        db = Database(cfg.db_path)
        n = len(db.all_jobs())
        add("SQLite", "OK", f"{n} job(s) in {cfg.db_path.name}")
        db.close()
    except Exception as exc:  # noqa: BLE001
        add("SQLite", "FAIL", str(exc)[:100], bad=True)

    # Ollama
    try:
        from .ai.ollama import OllamaClient, OllamaError
        oc = OllamaClient(cfg)
        oc.ensure_ready()
        add("Ollama", "OK", f"model {cfg.ollama_model}")
    except Exception as exc:  # noqa: BLE001
        add("Ollama", "FAIL", str(exc).splitlines()[0][:110], bad=True)

    # TTS (piper default; espeak/custom command on Termux or LAN setups)
    try:
        if cfg.tts_command.strip():
            add("TTS", "OK", f"custom: {cfg.tts_command[:70]}")
        elif cfg.tts_engine == "espeak":
            from .tts.alt_voice import AltVoice
            av = AltVoice(cfg)
            add("TTS", "OK" if av.available else "FAIL",
                "espeak-ng" if av.available else
                "espeak-ng missing (pkg install espeak-ng)",
                bad=not av.available)
        else:
            from .tts.piper_voice import PiperVoice
            pv = PiperVoice(cfg)
            add("Piper TTS", "OK" if pv.available else "FAIL",
                Path(pv.voice).name if pv.available else
                "voice model missing",
                bad=not pv.available)
    except Exception as exc:  # noqa: BLE001
        add("TTS", "FAIL", str(exc)[:100], bad=True)

    # narration language (v2.6.0, β) — engine voice must match LANGUAGE
    from .ai.script_gen import language_name
    lang = cfg.language
    lang_label = f"{lang.upper()} · {language_name(cfg)}"
    lang_bad = False
    if cfg.tts_command.strip():
        lang_detail = "custom TTS_COMMAND (voice set externally)"
    elif cfg.tts_engine == "piper":
        voice = Path(cfg.piper_voice).name if cfg.piper_voice else ""
        if voice and lang != "en" and not voice.startswith(lang + "_"):
            lang_detail = (f"MISMATCH: voice {voice} does not match "
                           f"LANGUAGE={lang}")
            lang_bad = True
        elif not voice:
            hint = {"hi": "hi_IN-pratham-medium",
                    "ta": "ta_IN-rasa_female-medium"}.get(lang, "")
            lang_detail = (f"{lang_label} · set PIPER_VOICE"
                           + (f" (python3 -m piper.download_voices "
                              f"{hint})" if hint else ""))
        else:
            lang_detail = f"{lang_label} · voice {voice}"
    else:  # espeak — voice code is derived from LANGUAGE itself
        lang_detail = f"{lang_label} · espeak -v {lang}"
    add("Narration language", "MISMATCH" if lang_bad else "OK",
        lang_detail, bad=lang_bad)

    # Playwright
    try:
        from .capture.recorder import GitHubRecorder
        avail, msg = GitHubRecorder.available()
        add("Playwright", "OK" if avail else "FAIL",
            "" if avail else msg.splitlines()[0], bad=not avail)
    except Exception as exc:  # noqa: BLE001
        add("Playwright", "FAIL", str(exc)[:100], bad=True)

    # capture backend (local browser vs CDP endpoint on the LAN)
    from .config import resolve_capture_backend
    if resolve_capture_backend(cfg) == "cdp":
        endpoint = cfg.playwright_cdp_endpoint.rstrip("/")
        cdp_ok = False
        try:
            import urllib.request
            with urllib.request.urlopen(
                    endpoint + "/json/version", timeout=3) as resp:
                cdp_ok = resp.status == 200
        except Exception:  # noqa: BLE001
            cdp_ok = False
        add("Capture backend", "OK" if cdp_ok else "FAIL",
            f"cdp {endpoint}" if cdp_ok else
            f"cdp unreachable: {endpoint} (start Chrome with "
            "--remote-debugging-port=9222)",
            bad=not cdp_ok)
    else:
        add("Capture backend", "OK", "local chromium")

    # Telegram config presence (live check only with --online)
    if cfg.telegram_bot_token and cfg.telegram_chat_id:
        add("Telegram config", "OK", "token + chat id set")
        if getattr(args, "online", False):
            try:
                from .delivery.telegram import TelegramClient
                info = TelegramClient(cfg).validate_setup()
                add("Telegram live", "OK",
                    f"@{info['bot']} -> {info['chat_title'] or info['chat_id']}")
            except Exception as exc:  # noqa: BLE001
                add("Telegram live", "FAIL", str(exc)[:110], bad=True)
    else:
        add("Telegram config", "MISSING",
            "set TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID", bad=True)

    # live network probes — strictly opt-in (default doctor is offline)
    if getattr(args, "online", False):
        add(*_github_rate_probe())

    # update source
    if cfg.update_repo:
        add("Update source", "OK", cfg.update_repo)
    else:
        add("Update source", "OFF", "updates disabled")

    console.print(table)
    if failures:
        _msg(f"{failures} problem(s) found. See docs/troubleshooting.md.",
             "red")
        return EXIT_ERROR
    _msg("All checks passed.", "bold green")
    return EXIT_OK


def cmd_search(args: argparse.Namespace) -> int:
    """Run discovery and show the ranked candidates."""
    cfg = _cfg()
    from .db import Database
    from .github.client import GitHubClient
    from .github.discovery import RepositoryDiscovery, resolve_category
    from .github.ranking import rank_candidates

    db = Database(cfg.db_path)
    client = GitHubClient(cfg)
    discovery = RepositoryDiscovery(
        cfg, client, is_processed=lambda gid: db.is_processed(gid),
    )

    with _progress() as progress:
        task = progress.add_task("Discovering repositories…", total=None)
        result = discovery.discover(
            category=resolve_category(args.category),
            min_stars=args.min_stars,
            max_stars=args.max_stars,
        )
        progress.update(task, description=f"{len(result.candidates)} candidate(s)")

    if result.is_empty:
        _msg("No eligible repositories found. Check GitHub connectivity "
             "or widen --max-stars / REPO_AGE_DAYS.", "red")
        for err in result.errors[:3]:
            _msg(f"  {err}", "dim")
        return EXIT_ERROR

    discovery.discover_with_readme(result, check_top=8)
    ranked = rank_candidates(result.candidates, growth_lookup=db.star_growth)

    table = Table(title=f"Discovery ({cfg.discovery_mode} mode, "
                        f"{result.age_days_used}d window)",
                  border_style="green")
    table.add_column("#", style="dim")
    table.add_column("Repository")
    table.add_column("Stars", justify="right")
    table.add_column("Age", style="dim")
    table.add_column("Score", justify="right", style="cyan")
    table.add_column("Why", style="dim")

    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    for i, c in enumerate(ranked[:15], 1):
        try:
            created = datetime.fromisoformat(c.created_at.replace("Z", "+00:00"))
            age = f"{(now - created).days}d"
        except (ValueError, AttributeError):
            age = "?"
        top_reasons = sorted(
            ((k, v) for k, v in c.score_breakdown.items() if k != "star_prior"),
            key=lambda kv: -kv[1],
        )[:2]
        why = ", ".join(f"{k}={v:.2f}" for k, v in top_reasons)
        table.add_row(str(i), c.full_name, str(c.stars), age,
                      f"{c.score:.3f}", why)
    console.print(table)

    if args.json:
        payload = [c.to_dict() for c in ranked]
        console.print_json(json.dumps(payload))
    return EXIT_OK


def _pick_candidate(ranked, db, *, force: bool = False):
    """First ranked repo that is free right now.

    Skips repos that are already processed OR hold a live (non-
    terminal) job — within one multi-video run the same top-ranked
    repo would otherwise be picked again and the slot reservation
    would fail with 'taken or duplicate'.
    """
    for cand in ranked:
        if force or not (db.is_processed(cand.github_id)
                         or db.has_live_job(cand.github_id)):
            return cand
    return None


def _select_and_reserve(cfg: Config, db, args) -> int | None:
    """Discovery -> ranking -> atomic slot reservation. Returns job id."""
    from .github.client import GitHubClient
    from .github.discovery import RepositoryDiscovery, resolve_category
    from .github.ranking import rank_candidates
    from .scheduler.clock import SystemClock
    from .scheduler.slots import SlotManager

    clock = SystemClock(cfg.tz)
    slots = SlotManager(cfg, db, clock)
    slots.ensure_today()
    today = slots.local_date

    open_slots = [
        s for s in db.slots_for_day(today) if s["state"] == "open"
    ]
    if not open_slots:
        _msg(f"All slots for {today} are already filled.", "yellow")
        return None
    if db.confirmed_uploads_today(today) >= cfg.daily_video_limit:
        _msg("Daily video limit already reached.", "yellow")
        return None

    client = GitHubClient(cfg)
    discovery = RepositoryDiscovery(
        cfg, client,
        # skip repos already processed OR reserved earlier this session
        is_processed=lambda gid: (db.is_processed(gid)
                                  or db.has_live_job(gid)),
    )

    if args.url:
        full_name = args.url.rstrip("/").split("github.com/")[-1]
        raw = client.get_repo(full_name)
        from .pipeline import Pipeline
        cand = Pipeline._candidate_from_api(raw)
        if not args.force and (db.is_processed(cand.github_id)
                               or db.has_live_job(cand.github_id)):
            _msg(f"{full_name} already processed or in use — "
                 "use --force to redo.", "yellow")
            return None
        db.upsert_repository(cand.to_dict(),
                             discovered_at=time.strftime("%Y-%m-%dT%H:%M:%S"))
        candidate = cand
    else:
        with _progress() as progress:
            progress.add_task("Discovering repositories…", total=None)
            result = discovery.discover(
                category=resolve_category(args.category),
                min_stars=args.min_stars,
                max_stars=args.max_stars,
            )
        if result.is_empty:
            _msg("No eligible repositories found.", "red")
            return None
        discovery.discover_with_readme(result, check_top=6)
        ranked = rank_candidates(result.candidates,
                                 growth_lookup=db.star_growth)
        # Persist observations for future growth calculations
        for c in result.candidates:
            db.upsert_repository(c.to_dict(),
                                 discovered_at=time.strftime("%Y-%m-%dT%H:%M:%S"))
        candidate = _pick_candidate(ranked, db, force=args.force)
        if candidate is None:
            _msg("Every discovered repository is already in use — "
                 "try again later or use --force.", "yellow")
            return None

    slot_no = int(open_slots[0]["slot_no"])
    job_id = slots.reserve(slot_no, candidate.github_id,
                           candidate.full_name, force=args.force)
    if job_id is None:
        _msg("Could not reserve slot (duplicate or race).", "red")
        return None
    _msg(f"Reserved slot #{slot_no} ({today}) for {candidate.full_name} "
         f"[score={candidate.score}]", "green")
    return job_id


def _prompt_video_count(max_tries: int = 3) -> int | None:
    """Ask the user how many videos they want (interactive runs)."""
    for _ in range(max_tries):
        try:
            raw = input("How many videos do you want? (1-20): ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            _msg("Cancelled.", "yellow")
            return None
        if raw.isdigit() and 1 <= int(raw) <= 20:
            return int(raw)
        _msg("Please enter a number between 1 and 20.", "yellow")
    _msg("Cancelled.", "yellow")
    return None


def _slot_labels(n: int) -> tuple[str, ...]:
    """Ascending HH:MM labels for on-demand bookkeeping slots."""
    return tuple(f"{(i // 60):02d}:{(i % 60):02d}" for i in range(n))


def _session_cfg(cfg: Config, db, count: int) -> Config:
    """Session quota = today's confirmed + requested count.

    Each run gets its own quota (the old fixed daily limit no longer
    bounds on-demand requests). ``upload_times`` must stay valid,
    ascending HH:MM labels of matching length (Config validation).
    """
    from dataclasses import replace

    from .db import local_date_for

    today = local_date_for(cfg.tz)
    confirmed = db.confirmed_uploads_today(today)
    limit = confirmed + count
    return replace(cfg, daily_video_limit=limit,
                   upload_times=_slot_labels(limit))


def _generate_batch(cfg: Config, db, args, count: int, *,
                    on_ready=None) -> tuple[list[int], int]:
    """Reserve *count* slots and run the pipeline for each.

    Returns ``(job ids, pipeline failures)``. Shared by ``generate``
    and the on-demand ``run`` flow. When *on_ready* is given it is
    called with each job id immediately after that job reaches READY
    — videos are then sent to Telegram one by one, right after they
    are made (never as one combined batch).
    """
    from .pipeline import Pipeline

    jobs: list[int] = []
    for _i in range(count):
        job_id = _select_and_reserve(cfg, db, args)
        if job_id is None:
            break
        jobs.append(job_id)

    failures = 0
    pipeline = Pipeline(cfg, db, progress=lambda m: _msg(m, "dim"))
    for job_id in jobs:
        try:
            with _progress() as progress:
                task = progress.add_task(f"Job #{job_id}", total=7)
                last = {"n": 0}

                def tick(msg: str, _t=task, _p=progress, _l=last):
                    _l["n"] += 1
                    _p.update(_t, description=msg,
                              completed=min(_l["n"], 7))

                pipeline.progress = tick
                pipeline.run_job(job_id,
                                 force=getattr(args, "force", False))
            _msg(f"Job #{job_id} is READY.", "bold green")
            if on_ready is not None:
                # Send this video NOW — one by one, never batched.
                # A send failure must not abort the remaining jobs.
                try:
                    on_ready(job_id)
                except Exception as exc:  # noqa: BLE001
                    _msg(f"Job #{job_id} not sent: {exc}", "red")
                    log.exception("send failed")
        except Exception as exc:  # noqa: BLE001
            failures += 1
            _msg(f"Job #{job_id} failed: {exc}", "red")
            log.exception("generate failed")
    return jobs, failures


def _batch_deliver(cfg: Config, db, job_ids: list[int]
                   ) -> tuple[int, list[str]]:
    """Deliver generated videos as ONE batch (generation already done).

    Per-slot rules are unchanged: atomic claim, cap recheck, uncertain
    uploads block the slot (operator reconciles with ``resend``).
    """
    from .models import Stage as _Stage
    from .scheduler.clock import SystemClock
    from .scheduler.runner import SchedulerRunner

    runner = SchedulerRunner(cfg, db, SystemClock(cfg.tz),
                             progress=lambda m: _msg(m, "dim"))
    delivered = 0
    errors: list[str] = []
    for job_id in job_ids:
        job = db.get_job(int(job_id))
        if job is None:
            errors.append(f"#{job_id}: job missing")
            continue
        if job["stage"] == _Stage.DELIVERED:
            delivered += 1
            continue
        if job["stage"] not in (_Stage.READY, _Stage.UPLOADING):
            errors.append(f"#{job_id}: stage {job['stage']} — not sent")
            continue
        slot = db.get_slot(job["slot_date"], job["slot_no"]) \
            if job["slot_date"] is not None else None
        if slot is None:
            errors.append(f"#{job_id}: slot missing")
            continue
        try:
            runner._deliver_slot(slot)
            delivered += 1
        except Exception as exc:  # noqa: BLE001 - keep the batch going
            errors.append(f"#{job_id}: {exc}")
    return delivered, errors


def cmd_generate(args: argparse.Namespace) -> int:
    """Generate one or more Shorts (fills unprepared slots only)."""
    cfg = _cfg()
    from .db import Database

    db = Database(cfg.db_path)
    count = max(1, args.count)
    want_send = bool(getattr(args, "send", False))
    session = _session_cfg(cfg, db, count) if want_send else None
    send_state = {"delivered": 0}
    send_errors: list[str] = []

    def _send_one(job_id: int) -> None:
        """Sent immediately after the job reaches READY (one by one)."""
        n, errs = _batch_deliver(session, db, [job_id])
        send_state["delivered"] += n
        send_errors.extend(errs)
        if n:
            _msg(f"Sent #{job_id} ✓", "bold green")

    jobs, failures = _generate_batch(
        cfg, db, args, count,
        on_ready=_send_one if want_send else None)
    if not jobs:
        return EXIT_ERROR
    if want_send:
        # Each video already went out the moment it was READY.
        for err in send_errors:
            _msg(f"  {err}", "red")
        _msg(f"Delivered {send_state['delivered']}/{len(jobs)} "
             "video(s).",
             "bold green" if send_state["delivered"] == len(jobs)
             else "yellow")
        if send_errors:
            return EXIT_ERROR
    return EXIT_ERROR if failures else EXIT_OK


def cmd_run(args: argparse.Namespace) -> int:
    """On-demand: ask how many videos you want, make them, send each
    one to Telegram as soon as it is ready (never as one batch).

    Background auto-run was removed (v2.8.0): ShortForge only produces
    videos when the user asks for them — no fixed schedule, no
    auto-sending services.
    """
    cfg = _cfg()
    failures = 0
    from .db import Database, local_date_for

    count = getattr(args, "count", None)
    if count is None and getattr(args, "once", False):
        count = 1
    deliver_only = bool(getattr(args, "send", False))

    if count is None and not deliver_only:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            _msg("Background auto-run was removed. Run 'shortforge run' "
                 "in a terminal — it asks how many videos you want — "
                 "or pass --count N.", "red")
            return EXIT_ERROR
        count = _prompt_video_count()
        if count is None:
            return EXIT_OK  # user cancelled at the prompt

    if count is not None and not (1 <= int(count) <= 20):
        _msg("--count must be between 1 and 20.", "red")
        return EXIT_ERROR

    db = Database(cfg.db_path)
    today = local_date_for(cfg.tz)

    if deliver_only:
        # Legacy `--send`: ship already-generated videos, no new work.
        jobs = [
            int(j["id"]) for j in db.all_jobs()
            if j["stage"] in ("READY", "UPLOADING")
            and j["slot_date"] == today
        ]
        if not jobs:
            _msg("No generated (READY) videos to send today.", "yellow")
            return EXIT_OK
        _msg(f"Sending {len(jobs)} generated video(s) one by one…",
             "bold")
        session = _session_cfg(cfg, db, len(jobs))
        # _batch_deliver walks the list strictly in order — one video
        # message at a time, never a combined batch.
        delivered, errors = _batch_deliver(session, db, jobs)
    else:
        count = int(count)
        session = _session_cfg(cfg, db, count)
        # Bookkeeping slots: today's existing ones plus N fresh
        # on-demand requests (INSERT OR IGNORE keeps the old rows).
        existing = len(db.slots_for_day(today))
        db.ensure_day_slots(today, _slot_labels(existing + count))
        _msg(f"Generating {count} video(s)…", "bold")
        run_args = argparse.Namespace(
            count=count, url=None, category=None, max_stars=None,
            min_stars=None, force=bool(getattr(args, "force", False)),
        )
        send_state = {"delivered": 0}
        send_errors: list[str] = []

        def _send_one(job_id: int) -> None:
            """Send ONE video as soon as it is READY (title + link)."""
            job = db.get_job(job_id) or {}
            name = str(job.get("full_name") or "")
            title = ""
            try:
                titles = Path(job["output_dir"]) / "titles.txt"
                if titles.is_file():
                    lines = titles.read_text(
                        encoding="utf-8").splitlines()
                    title = lines[0].strip() if lines else ""
            except Exception:  # noqa: BLE001 - title is cosmetic
                title = ""
            label = f"{title} — " if title else ""
            _msg(f"Sending #{job_id}: {label}https://github.com/{name}",
                 "dim")
            n, errs = _batch_deliver(session, db, [job_id])
            send_state["delivered"] += n
            send_errors.extend(errs)
            if n:
                _msg(f"Sent #{job_id} ✓", "bold green")

        jobs, failures = _generate_batch(session, db, run_args, count,
                                         on_ready=_send_one)
        if not jobs:
            _msg("No videos could be generated — nothing to send.", "red")
            return EXIT_ERROR
        if len(jobs) < count:
            _msg(f"Generated {len(jobs)}/{count} (fewer eligible "
                 "repositories or slots).", "yellow")
        delivered = send_state["delivered"]
        errors = send_errors

    for err in errors:
        _msg(f"  {err}", "red")
    _msg(f"Delivered {delivered}/{len(jobs)} video(s).",
         "bold green" if delivered and not errors else
         ("yellow" if delivered else "red"))
    if errors or failures:
        return EXIT_ERROR
    return EXIT_OK


def cmd_test_telegram(args: argparse.Namespace) -> int:
    cfg = _cfg()
    from .delivery.telegram import TelegramClient, TelegramError

    try:
        with _progress() as p:
            p.add_task("Validating credentials…", total=None)
            info = TelegramClient(cfg).validate_setup()
        table = Table(title="Telegram diagnostics", border_style="green")
        table.add_column("Field")
        table.add_column("Value")
        table.add_row("Bot", f"@{info['bot']}")
        table.add_row("Chat id", info["chat_id"])
        table.add_row("Chat type", info["chat_type"])
        table.add_row("Chat title", info["chat_title"] or "-")
        table.add_row("Posting rights", str(info.get("detail")))
        console.print(table)
        _msg("Telegram is ready for delivery.", "bold green")
        return EXIT_OK
    except TelegramError as exc:
        _msg(f"Telegram check failed: {exc}", "red")
        return EXIT_ERROR


def cmd_test_ollama(args: argparse.Namespace) -> int:
    cfg = _cfg()
    from .ai.ollama import OllamaClient, OllamaError, SETUP_INSTRUCTIONS

    client = OllamaClient(cfg)
    try:
        with _progress() as p:
            p.add_task("Checking Ollama…", total=None)
            client.ensure_ready()
        _msg(f"Ollama OK — model '{cfg.ollama_model}' at "
             f"{cfg.ollama_base_url}", "bold green")
        # smoke-test a tiny structured response
        data = client.generate_json(
            'Return JSON {"pong": true, "n": 1}',
            schema={"pong": "str", "n": "int"},
            system="Answer the JSON request exactly.",
            num_predict=50, temperature=0.0,
        )
        _msg(f"Structured generation OK: {data}", "green")
        return EXIT_OK
    except OllamaError as exc:
        _msg(str(exc), "red")
        return EXIT_ERROR


def cmd_test_voice(args: argparse.Namespace) -> int:
    cfg = _cfg()
    from .models import GeneratedScript
    from .tts.piper_voice import PiperVoice

    try:
        voice = PiperVoice(cfg)
        if not voice.available:
            _msg(voice.setup_instructions(), "red")
            return EXIT_ERROR
        script = GeneratedScript(
            text=("This is a ShortForge voice test. GitHub makes "
                  "building in public incredibly rewarding."),
            word_count=16, duration_target=5,
        )
        out = cfg.tmp_dir / "voice-test"
        with _progress() as p:
            task = p.add_task("Synthesizing test…", total=None)
            result = voice.synthesize(script, out,
                                      progress=lambda m: p.update(
                                          task, description=m))
        _msg(f"Voice OK — {result.duration:.1f}s -> {result.mp3_path}",
             "bold green")
        return EXIT_OK
    except Exception as exc:  # noqa: BLE001
        _msg(f"Voice test failed: {exc}", "red")
        return EXIT_ERROR


def cmd_retry_failed(args: argparse.Namespace) -> int:
    cfg = _cfg()
    from .db import Database
    from .delivery.telegram import DeliveryManager, TelegramClient
    from .models import Stage
    from .pipeline import Pipeline

    db = Database(cfg.db_path)
    retried = 0

    # 1. failed jobs -> resume pipeline
    for job in db.jobs_due_for_retry(max_retries=args.max_retries):
        _msg(f"Retrying job #{job['id']} ({job['full_name']}) "
             f"from {job['stage']}…", "yellow")
        try:
            pipeline = Pipeline(cfg, db, progress=lambda m: _msg(m, "dim"))
            pipeline.run_job(job["id"], force=True)
            retried += 1
        except Exception as exc:  # noqa: BLE001
            _msg(f"  still failing: {exc}", "red")

    # 2. incomplete deliveries -> retry missing messages only
    delivery = DeliveryManager(cfg, db, TelegramClient(cfg))
    for row in db.pending_deliveries():
        job = db.get_job(int(row["job_id"]))
        if not job or job["stage"] not in (Stage.READY, Stage.UPLOADING,
                                           Stage.DELIVERED):
            continue
        _msg(f"Retrying {row['message_kind']} for {job['full_name']}…",
             "yellow")
        results = delivery.retry_missing(job,
                                         progress=lambda m: _msg(m, "dim"))
        retried += 1
        _msg(f"  {results}", "dim")

    if not retried:
        _msg("Nothing to retry.", "dim")
    else:
        _msg(f"Retried {retried} item(s).", "bold green")
    return EXIT_OK


def cmd_resend(args: argparse.Namespace) -> int:
    cfg = _cfg()
    from .db import Database
    from .delivery.telegram import DeliveryManager, TelegramClient
    from .models import Stage

    db = Database(cfg.db_path)
    job = db.get_job(args.job_id)
    if job is None:
        _msg(f"No job with id {args.job_id}. See `shortforge history`.",
             "red")
        return EXIT_ERROR
    if job["stage"] not in (Stage.READY, Stage.UPLOADING, Stage.DELIVERED):
        _msg(f"Job #{args.job_id} is {job['stage']} — not deliverable. "
             "Run retry-failed instead.", "red")
        return EXIT_ERROR

    # Daily cap still applies to a resend of an undelivered video.
    if job.get("slot_date") and job["stage"] != Stage.DELIVERED:
        from .db import local_date_for
        today = local_date_for(cfg.tz)
        if job["slot_date"] == today and \
                db.confirmed_uploads_today(today) >= cfg.daily_video_limit:
            _msg("Daily limit reached — resend blocked until tomorrow.",
                 "yellow")
            return EXIT_ERROR

    delivery = DeliveryManager(cfg, db, TelegramClient(cfg))
    try:
        # `resend` is the operator's explicit reconciliation action for
        # uncertain uploads (they have verified the channel state).
        results = delivery.retry_missing(
            job, progress=lambda m: _msg(m, "dim"),
            reconcile_uncertain=True,
        )
        _msg(f"Resend results: {results}", "bold green")
        # If the video went out, finish the state machine.
        if results.get("video") == "sent":
            db.set_stage(args.job_id, Stage.DELIVERED)
            if job.get("slot_date"):
                db.set_slot_state(job["slot_date"], int(job["slot_no"]),
                                  "delivered")
        return EXIT_OK if all(v == "sent" for v in results.values()) \
            else EXIT_ERROR
    except Exception as exc:  # noqa: BLE001
        _msg(f"Resend failed: {exc}", "red")
        return EXIT_ERROR


def cmd_history(args: argparse.Namespace) -> int:
    cfg = _cfg()
    from .db import Database

    db = Database(cfg.db_path)
    rows = db.history(limit=args.limit)
    if getattr(args, "json", False):
        print(json.dumps(rows, indent=2))
        return EXIT_OK
    if not rows:
        _msg("No jobs yet.", "dim")
        return EXIT_OK
    table = Table(title="Job history", border_style="blue")
    table.add_column("ID", style="dim")
    table.add_column("Repository")
    table.add_column("Stage")
    table.add_column("Slot")
    table.add_column("Retries", justify="right")
    table.add_column("Updated", style="dim")
    for r in rows:
        stage_style = {
            "DELIVERED": "green", "FAILED": "red", "READY": "cyan",
        }.get(r["stage"], "white")
        slot = f"{r['slot_date']} #{r['slot_no']}" \
            if r["slot_date"] else "-"
        table.add_row(
            str(r["id"]), r["full_name"],
            f"[{stage_style}]{r['stage']}[/]",
            slot, str(r["retry_count"]),
            (r["updated_at"] or "")[:16],
        )
    console.print(table)
    return EXIT_OK


def _pending_command(pending: dict) -> str:
    """Shell form of a pended job's argv ('' when unavailable)."""
    argv = pending.get("argv") or []
    if not isinstance(argv, list) or not argv:
        return ""
    return "shortforge " + " ".join(str(a) for a in argv)


def cmd_status(args: argparse.Namespace) -> int:
    """Today's progress: delivered count + slot states (on-demand)."""
    cfg = _cfg()
    from .db import Database, local_date_for
    from .scheduler.clock import SystemClock
    from .scheduler.slots import SlotManager

    db = Database(cfg.db_path)
    clock = SystemClock(cfg.tz)
    slots = SlotManager(cfg, db, clock)
    slots.ensure_today()
    today = slots.local_date
    summary = db.daily_summary(today)
    confirmed = summary["confirmed"]
    limit = cfg.daily_video_limit
    shortfalls = [
        s for s in summary["slots"]
        if s["state"] in ("missed", "blocked", "open")
    ]

    # pending launcher marker: view, optionally clear, expose in --json
    home = Path(os.environ.get("SHORTFORGE_HOME",
                               Path.home() / ".shortforge"))
    pending_file = home / "pending-job.json"
    pending = None
    if pending_file.exists():
        try:
            pending = json.loads(pending_file.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            pending = None
    clear = bool(getattr(args, "clear_pending", False))
    cleared = False
    if clear and pending_file.exists():
        try:
            pending_file.unlink()
        except OSError:
            pass
        cleared = True

    if bool(getattr(args, "json", False)):
        payload = {
            "date": today,
            "timezone": cfg.timezone_name,
            "confirmed": confirmed,
            "limit": limit,
            # no fixed schedule — on-demand mode (key kept for
            # script compatibility, always null now)
            "next_delivery": None,
            "mode": "on-demand",
            "slots": [
                {
                    "slot_no": s["slot_no"],
                    "time": s["slot_time"],
                    "state": s["state"],
                    "repository": s.get("full_name"),
                    "job_stage": s.get("job_stage"),
                }
                for s in summary["slots"]
            ],
            "shortfall": (
                [f"#{s['slot_no']}={s['state']}" for s in shortfalls]
                if confirmed < limit else []
            ),
            "pending": (
                None if cleared else (
                    {
                        "since": pending.get("since"),
                        "reason": pending.get("reason"),
                        "command": _pending_command(pending),
                    }
                    if pending else None
                )
            ),
            "pending_cleared": cleared,
        }
        print(json.dumps(payload, indent=2))
        return EXIT_OK

    color = "green" if confirmed >= limit else "yellow"
    header = Text.assemble(
        ("Today: ", "white"),
        (f"{confirmed}/{limit}", f"bold {color}"),
        (f" confirmed — {today} ({cfg.timezone_name})", "white"),
    )
    console.print(Panel(header, border_style=color, title="ShortForge status"))

    table = Table(show_header=True, border_style="blue")
    table.add_column("Slot")
    table.add_column("Time")
    table.add_column("State")
    table.add_column("Repository")
    state_style = {
        "delivered": "green", "blocked": "red", "missed": "red",
        "ready": "cyan", "uploading": "yellow", "preparing": "yellow",
        "reserved": "white", "open": "dim",
    }
    for s in summary["slots"]:
        st = s["state"]
        label = f"[{state_style.get(st, 'white')}]{st}[/]"
        stage = s.get("job_stage")
        if st in ("reserved", "preparing", "uploading") and stage:
            # why a slot is not progressing, at a glance
            label += f" [dim](job {stage})[/]"
        table.add_row(
            f"#{s['slot_no']}", s["slot_time"], label,
            s.get("full_name") or "-",
        )
    console.print(table)

    _msg("On-demand mode — run 'shortforge run' and enter how many "
         "videos you want.", "cyan")

    # shortfall causes
    if shortfalls and confirmed < limit:
        causes = ", ".join(
            f"#{s['slot_no']}={s['state']}" for s in shortfalls
        )
        _msg(f"Shortfall: {causes}", "yellow")

    # pending launcher job: show it WITH the exact re-run command
    if pending:
        _msg(f"Pending job (since {pending.get('since')}): "
             f"{pending.get('reason')}", "yellow")
        cmd = _pending_command(pending)
        if cmd:
            _msg(f"  re-run: {cmd}", "dim")
        if "cannot load app" in str(pending.get("reason") or ""):
            _msg("  fix: run ./install.sh, then re-run the command above",
                 "dim")
    if cleared:
        _msg("Pending marker cleared.", "green")
    return EXIT_OK


def cmd_schedule(args: argparse.Namespace) -> int:
    cfg = _cfg()
    from .db import Database, local_date_for
    from .scheduler.clock import SystemClock
    from .scheduler.slots import SlotManager

    db = Database(cfg.db_path)
    clock = SystemClock(cfg.tz)
    slots = SlotManager(cfg, db, clock)
    slots.ensure_today()

    today = slots.local_date
    rows = []
    for i, t in enumerate(cfg.upload_times):
        prep = slots.prepare_datetime(today, i).strftime("%H:%M")
        slot = db.get_slot(today, i)
        rows.append({
            "slot_no": i,
            "upload_time": t,
            "prepare_from": prep,
            "state": slot["state"] if slot else "open",
        })

    if getattr(args, "json", False):
        print(json.dumps({
            "mode": "on-demand",
            "date": today,
            "timezone": cfg.timezone_name,
            "limit": cfg.daily_video_limit,
            "slots": rows,
        }, indent=2))
        return EXIT_OK

    table = Table(title="Slots (on-demand bookkeeping — no fixed "
                        f"schedule, {cfg.timezone_name})",
                  border_style="magenta")
    table.add_column("Slot")
    table.add_column("Upload")
    table.add_column("Prepare from")
    table.add_column("State")
    for r in rows:
        table.add_row(f"#{r['slot_no']}", r["upload_time"],
                      r["prepare_from"], r["state"])
    console.print(table)
    _msg("On-demand mode — these are bookkeeping slots, not a "
         "schedule. Run 'shortforge run' and enter how many videos "
         "you want.", "dim")
    return EXIT_OK


def cmd_start(args: argparse.Namespace) -> int:
    """Legacy entry point — background auto-run was removed (v2.8.0).

    Now: disables any leftover auto-start service (systemd) and points
    the user at the on-demand flow. Videos are only produced when the
    user runs ``shortforge run`` and answers the prompt.
    """
    cfg = _cfg()  # noqa: F841 - config load still validates .env
    unit_dir = Path.home() / ".config/systemd/user"
    removed = False
    for name in ("shortforge.service", "shortforge.timer"):
        unit = unit_dir / name
        if unit.exists():
            try:
                subprocess.run(["systemctl", "--user", "disable", "--now",
                                name],
                               check=False, capture_output=True,
                               timeout=30)
            except (FileNotFoundError, OSError):
                pass
            try:
                unit.unlink()
                removed = True
            except OSError:
                pass
    if removed:
        try:
            subprocess.run(["systemctl", "--user", "daemon-reload"],
                           check=False, capture_output=True, timeout=30)
        except (FileNotFoundError, OSError):
            pass

    _msg("Background scheduling was removed — ShortForge is "
         "on-demand now.", "yellow")
    _msg("Run: shortforge run   (it asks how many videos you want, "
         "then sends each one as it finishes)", "bold")
    if removed:
        _msg("Legacy auto-start services disabled and removed.", "green")
    else:
        _msg("No auto-start service found (nothing to disable).", "dim")
    return EXIT_OK


def cmd_stop(args: argparse.Namespace) -> int:
    cfg = _cfg()
    stopped = False
    try:
        subprocess.run(["systemctl", "--user", "stop", "shortforge.service"],
                       check=True, capture_output=True, timeout=30)
        subprocess.run(["systemctl", "--user", "disable",
                        "shortforge.service"],
                       check=True, capture_output=True, timeout=30)
        _msg("systemd service stopped and disabled.", "green")
        stopped = True
    except (subprocess.CalledProcessError, FileNotFoundError, OSError):
        pass

    pid_file = cfg.log_dir / "scheduler.pid"
    if pid_file.exists():
        try:
            pid = int(pid_file.read_text(encoding="utf-8").strip())
            os.kill(pid, 15)
            time.sleep(1)
            try:
                os.kill(pid, 0)
                os.kill(pid, 9)
            except ProcessLookupError:
                pass
            _msg(f"Stopped scheduler pid {pid}.", "green")
            stopped = True
        except (ValueError, ProcessLookupError, PermissionError) as exc:
            _msg(f"Could not stop background scheduler: {exc}", "yellow")
        pid_file.unlink(missing_ok=True)

    if not stopped:
        _msg("No running scheduler found.", "dim")
    return EXIT_OK


# ---------------------------------------------------------------------------
# Watchdog: revive the scheduler if an OEM task-killer / Doze got it.
# Registered as a periodic termux-job-scheduler entry (install.sh) and
# usable from cron/systemd timers on desktops. Probe-only with respect
# to jobs/slots/the daily cap — it never touches pipeline state.
# ---------------------------------------------------------------------------
def _scheduler_running() -> bool:
    """True when the shared process lock is held (a live `start` run)."""
    from .update.updater import ProcessLock

    lock = ProcessLock()
    if lock.acquire():
        lock.release()
        return False
    return True


def _restart_scheduler(cfg) -> bool:
    """Best-effort restart: termux-services > systemd > detached spawn."""
    # 1) termux-services (runit): `sv up` is idempotent — starts when
    #    down, no-op when already running.
    if shutil.which("sv"):
        try:
            proc = subprocess.run(["sv", "up", "shortforge"],
                                  capture_output=True, timeout=30)
            if proc.returncode == 0:
                return True
        except (OSError, subprocess.TimeoutExpired):
            pass
    # 2) systemd user session
    if shutil.which("systemctl"):
        try:
            proc = subprocess.run(
                ["systemctl", "--user", "start", "shortforge.service"],
                capture_output=True, timeout=30)
            if proc.returncode == 0:
                return True
        except (OSError, subprocess.TimeoutExpired):
            pass
    # 3) detached spawn through the launcher (full update gate)
    try:
        cfg.log_dir.mkdir(parents=True, exist_ok=True)
        log_fh = open(cfg.log_dir / "watchdog.log", "a",
                      encoding="utf-8")
        launcher = Path(__file__).resolve().parent.parent / \
            "shortforge_launcher.py"
        subprocess.Popen(
            [sys.executable, str(launcher), "start"],
            stdout=log_fh, stderr=log_fh, stdin=subprocess.DEVNULL,
            start_new_session=True, cwd=str(launcher.parent),
        )
        log_fh.close()
        return True
    except OSError as exc:
        log.warning("Watchdog could not spawn scheduler: %s", exc)
        return False


def cmd_watchdog(args: argparse.Namespace) -> int:
    """Check scheduler liveness; restart it when it is down.

    Exit codes: 0 = running (or restarted), 3 = not running (--check),
    1 = restart failed.
    """
    cfg = _cfg()
    running = _scheduler_running()

    if getattr(args, "check", False):
        if running:
            _msg("scheduler: running", "green")
            return EXIT_OK
        _msg("scheduler: NOT running", "yellow")
        return 3

    if running:
        return EXIT_OK  # quiet — the common case for periodic ticks

    _msg("Scheduler not running — restarting", "yellow")
    if _restart_scheduler(cfg):
        _msg("Restart requested.", "green")
        return EXIT_OK
    _msg("Could not restart the scheduler — check logs/watchdog.log",
         "red")
    return 1


def cmd_logs(args: argparse.Namespace) -> int:
    cfg = _cfg()
    log_file = cfg.log_dir / "shortforge.log"
    if not log_file.exists():
        _msg("No log file yet.", "dim")
        return EXIT_OK
    try:
        if args.follow:
            proc = subprocess.Popen(
                ["tail", "-n", str(args.lines), "-f", str(log_file)],
            )
            try:
                proc.wait()
            except KeyboardInterrupt:
                proc.terminate()
            return EXIT_OK
        result = subprocess.run(
            ["tail", "-n", str(args.lines), str(log_file)],
            capture_output=True, text=True, timeout=15,
        )
        console.print(result.stdout)
        return EXIT_OK
    except FileNotFoundError:
        # no tail on minimal systems
        lines = log_file.read_text(encoding="utf-8").splitlines()
        console.print("\n".join(lines[-args.lines:]))
        return EXIT_OK


def cmd_stats(args: argparse.Namespace) -> int:
    """Lifetime (or windowed) pipeline metrics — fully offline."""
    cfg = _cfg()
    from datetime import date, timedelta

    from .db import Database

    since = None
    if getattr(args, "days", 0) and args.days > 0:
        since = (date.today() - timedelta(days=args.days)).isoformat()

    db = Database(cfg.db_path)
    try:
        data = db.stats(since=since, daily_cap=cfg.daily_video_limit)
    finally:
        db.close()

    if getattr(args, "send", False):
        # manual digest — does NOT consume the weekly auto-send claim
        from .delivery.telegram import TelegramClient, TelegramError
        from .digest import build_digest_text

        try:
            TelegramClient(cfg).send_text(
                build_digest_text(data, days=args.days))
        except TelegramError as exc:
            _msg(f"Digest send failed: {exc}", "red")
            return EXIT_ERROR
        _msg("Digest sent to Telegram.", "green")
        return EXIT_OK

    if getattr(args, "json", False):
        print(json.dumps(data, indent=2))
        return EXIT_OK

    window = f"last {args.days} days" if since else "all time"
    table = Table(title=f"ShortForge stats ({window})",
                  border_style="blue")
    table.add_column("Metric")
    table.add_column("Value", justify="right")

    def row(label: str, value: object) -> None:
        table.add_row(label, str(value))

    r = data["repositories"]
    row("Repos discovered", r["discovered"])
    row("Repos processed (video made)", r["processed"])
    row("Current stars (sum)", r["current_stars"])
    row("Star growth", r["star_growth"])
    row("Star observations", r["star_observations"])

    j = data["jobs"]
    row("Jobs total", j["total"])
    row("Videos delivered", j["delivered"])
    row("Jobs failed", j["failed"])
    row("Jobs in progress", j["in_progress"])
    rate = j["success_rate_pct"]
    row("Success rate", f"{rate}%" if rate is not None else "n/a")

    s = data["slots"]
    row("Slots delivered / missed / blocked",
        f"{s['delivered']} / {s['missed']} / {s['blocked']}")
    row("Days at full cap",
        f"{s['full_cap_days']} (of {s['active_days']} active day(s))")

    u = data["uploads"]
    span = f"  {u['first'][:10]} → {u['last'][:10]}" if u["first"] else ""
    row("Confirmed uploads", f"{u['confirmed']}{span}")

    t = data["telegram"]
    kinds = ", ".join(f"{k}={n}" for k, n in
                      sorted(t["sent_by_kind"].items())) or "none yet"
    row("Telegram sent", f"{t['sent_total']} ({kinds})")

    console.print(table)
    return EXIT_OK


def cmd_clean(args: argparse.Namespace) -> int:
    cfg = _cfg()
    from .hardware import cleanup_temp

    items = cleanup_temp(cfg, max_age_hours=args.older_than,
                         dry_run=args.dry_run)
    freed = sum(size for _path, size in items)

    completed_count = 0
    if args.completed:
        # remove intermediates of delivered jobs (keep final + assets)
        from .db import Database, Stage as _S
        db = Database(cfg.db_path)
        for job in db.all_jobs():
            if job["stage"] != _S.DELIVERED or not job["output_dir"]:
                continue
            f = Path(job["output_dir"]) / "recording_norm.mp4"
            if f.exists():
                if not args.dry_run:
                    f.unlink()
                completed_count += 1
        db.close()

    completed_hint = (f", {completed_count} completed-job intermediate(s)"
                      if args.completed else "")

    def fmt(n: int) -> str:
        if n >= 1024 ** 3:
            return f"{n / 1024 ** 3:.1f} GB"
        if n >= 1024 ** 2:
            return f"{n / 1024 ** 2:.1f} MB"
        return f"{n / 1024:.1f} KB"

    if args.dry_run:
        _msg(f"Dry run: would remove {len(items)} temp file(s) "
             f"({fmt(freed)}){completed_hint} — "
             "nothing was deleted.", "yellow")
        for path, size in items[:20]:
            try:
                shown = path.relative_to(cfg.tmp_dir)
            except ValueError:
                shown = path
            _msg(f"  {shown}  ({fmt(size)})", "dim")
        if len(items) > 20:
            _msg(f"  … and {len(items) - 20} more", "dim")
        return EXIT_OK

    _msg(f"Cleaned {len(items)} temp file(s) "
         f"({fmt(freed)}){completed_hint}.", "green")
    _msg("Pending/failed uploads are never deleted automatically.",
         "dim")
    return EXIT_OK


def cmd_update(args: argparse.Namespace) -> int:
    """Manual update: install latest release, or --check only."""
    cfg = _cfg()
    from .update import UpdateError, UpdatePending, Updater

    updater = Updater(cfg)
    if not updater.enabled:
        _msg("Updates disabled (SHORTFORGE_UPDATE_REPO is empty).", "yellow")
        return EXIT_OK
    try:
        release = updater.check_latest()
    except UpdatePending as exc:
        _msg(f"Update check unavailable: {exc}", "red")
        return EXIT_PENDING
    except UpdateError as exc:
        _msg(f"Update check failed: {exc}", "red")
        return EXIT_ERROR

    if release is None:
        _msg(f"Up to date (running {updater.current_version()}).",
             "bold green")
        return EXIT_OK
    if args.check:
        _msg(f"Update available: {release.version} "
             f"(current {updater.current_version()})", "yellow")
        if release.notes:
            console.print(Panel(release.notes, title="Release notes",
                                border_style="yellow"))
        return EXIT_OK

    _msg(f"Installing {release.version}…", "yellow")
    try:
        notes: list = []
        new_dir = updater.install_release(release, notes_shown=notes)
        updater.health_check(new_dir)
        updater.backup_data()
        updater.switch(new_dir)
        _msg(f"Updated to {release.version}. New runs use the new "
             "release.", "bold green")
        return EXIT_OK
    except Exception as exc:  # noqa: BLE001
        rolled = updater.rollback(str(exc))
        _msg(f"Update failed ({exc}); rolled back to {rolled or 'previous'}.",
             "red")
        return EXIT_ERROR


def show_banner_if_tty() -> None:
    if sys.stdout.isatty():
        from .banner import show_banner
        show_banner(console)


# ---------------------------------------------------------------------------
# parser
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    from .banner import BANNER_SUB

    parser = argparse.ArgumentParser(
        prog="shortforge",
        description="ShortForge — AI-powered YouTube Shorts automation "
                    "(GitHub -> Ollama -> Piper -> FFmpeg -> Telegram)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=BANNER_SUB,
    )
    parser.add_argument("--version", action="version",
                        version=f"ShortForge v{__version__}")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")

    sub.add_parser("setup", help="first-run configuration and checks"
                   ).set_defaults(func=cmd_setup)

    p = sub.add_parser("doctor", help="health check everything")
    p.add_argument("--online", action="store_true",
                   help="also run live network probes "
                        "(Telegram, GitHub API)")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser(
        "stats",
        help="lifetime pipeline metrics (offline)")
    p.add_argument("--days", type=int, default=0, metavar="N",
                   help="only count the last N days (0 = all time)")
    p.add_argument("--json", action="store_true",
                   help="machine-readable output")
    p.add_argument("--send", action="store_true",
                   help="send this report to Telegram (manual digest)")
    p.set_defaults(func=cmd_stats)

    p = sub.add_parser("search", help="discover and rank repositories")
    p.add_argument("--category", choices=[
        "ai", "cybersecurity", "hardware", "linux", "developer-tools",
    ])
    p.add_argument("--max-stars", type=int, default=None)
    p.add_argument("--min-stars", type=int, default=None)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_search)

    p = sub.add_parser("generate", help="generate Shorts for open slots")
    p.add_argument("--url", help="use a specific GitHub repository URL")
    p.add_argument("--category", choices=[
        "ai", "cybersecurity", "hardware", "linux", "developer-tools",
    ])
    p.add_argument("--max-stars", type=int, default=None,
                   help="hidden-gems upper bound (default 999)")
    p.add_argument("--min-stars", type=int, default=None,
                   help="popular lower bound (default 1000)")
    p.add_argument("--count", type=int, default=1,
                   help="how many unprepared slots to fill")
    p.add_argument("--force", action="store_true",
                   help="allow re-processing an already used repository "
                        "(daily cap still applies)")
    p.add_argument("--send", action="store_true",
                   help="deliver due slots after generating")
    p.set_defaults(func=cmd_generate)

    p = sub.add_parser(
        "run",
        help="ask how many videos you want, generate them, "
             "send each to Telegram one by one")
    p.add_argument("--count", type=int, default=None, metavar="N",
                   help="how many videos to generate now (1-20); "
                        "skips the interactive prompt")
    p.add_argument("--send", action="store_true",
                   help="deliver already-generated (READY) videos "
                        "only, without generating new ones")
    p.add_argument("--once", action="store_true",
                   help="same as --count 1 (legacy flag)")
    p.add_argument("--interval", type=float, default=30.0,
                   help="(ignored — background scheduling was removed)")
    p.set_defaults(func=cmd_run)

    sub.add_parser("test-telegram",
                   help="validate bot token, chat and posting rights"
                   ).set_defaults(func=cmd_test_telegram)
    sub.add_parser("test-ollama",
                   help="verify Ollama and the configured model"
                   ).set_defaults(func=cmd_test_ollama)
    sub.add_parser("test-voice",
                   help="synthesize a short Piper test phrase"
                   ).set_defaults(func=cmd_test_voice)

    p = sub.add_parser("retry-failed", help="retry failed jobs/messages")
    p.add_argument("--max-retries", type=int, default=5)
    p.set_defaults(func=cmd_retry_failed)

    p = sub.add_parser("resend", help="re-deliver a specific job id")
    p.add_argument("job_id", type=int)
    p.set_defaults(func=cmd_resend)

    p = sub.add_parser("history", help="recent jobs")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--json", action="store_true",
                   help="machine-readable output")
    p.set_defaults(func=cmd_history)

    status_p = sub.add_parser(
        "status",
        help="today's progress (x/3, slot states, next send)")
    status_p.add_argument("--json", action="store_true",
                          help="machine-readable status (for scripts)")
    status_p.add_argument("--clear-pending", action="store_true",
                          help="dismiss a stale pending-job marker")
    status_p.set_defaults(func=cmd_status)

    schedule_p = sub.add_parser("schedule",
                                help="show the upload schedule")
    schedule_p.add_argument("--json", action="store_true",
                            help="machine-readable output")
    schedule_p.set_defaults(func=cmd_schedule)

    sub.add_parser("start",
                   help="start the background scheduler (systemd)"
                   ).set_defaults(func=cmd_start)
    sub.add_parser("stop", help="stop the background scheduler"
                   ).set_defaults(func=cmd_stop)
    watchdog_p = sub.add_parser(
        "watchdog",
        help="revive the scheduler if it was killed (periodic safe)")
    watchdog_p.add_argument(
        "--check", action="store_true",
        help="report liveness only (exit 3 when not running)")
    watchdog_p.set_defaults(func=cmd_watchdog)

    p = sub.add_parser("logs", help="show scheduler logs")
    p.add_argument("-f", "--follow", action="store_true")
    p.add_argument("-n", "--lines", type=int, default=50)
    p.set_defaults(func=cmd_logs)

    p = sub.add_parser("clean", help="remove stale temp files")
    p.add_argument("--older-than", type=int, default=24,
                   help="hours before a temp file is removed")
    p.add_argument("--completed", action="store_true",
                   help="also remove intermediates of delivered jobs")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_clean)

    p = sub.add_parser("update", help="update ShortForge to the latest "
                                      "release")
    p.add_argument("--check", action="store_true",
                   help="report availability without installing")
    p.set_defaults(func=cmd_update)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if not getattr(args, "command", None):
        show_banner_if_tty()
        parser.print_help()
        return EXIT_OK

    if args.command in ("run", "generate", "retry-failed", "resend"):
        load_env_file()
    setup_logging(_cfg_silent())

    try:
        return args.func(args)
    except ConfigError as exc:
        console.print(f"[red]Configuration error:[/] {exc}")
        return EXIT_ERROR
    except KeyboardInterrupt:
        console.print("\n[yellow]Interrupted.[/]")
        return 130
    except Exception as exc:  # noqa: BLE001
        log.exception("command %s failed", args.command)
        console.print(f"[red]Error:[/] {exc}")
        if os.environ.get("SHORTFORGE_DEBUG"):
            raise
        return EXIT_ERROR


def _cfg_silent() -> Config:
    try:
        return load_config()
    except Exception:  # noqa: BLE001 - logging must never block CLI
        from .config import Config as _C
        return _C()


if __name__ == "__main__":
    sys.exit(main())
