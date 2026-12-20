"""Phase 4 (v2.5.0): themes, weekly digest, history/schedule --json."""

from __future__ import annotations

import dataclasses
import json
import subprocess
from argparse import Namespace
from pathlib import Path

import pytest

from shortforge.config import Config, ConfigError
from shortforge.theme import palette, validate_theme

FFMPEG = bool(__import__("shutil").which("ffmpeg"))


# ---------------------------------------------------------------------------
# 4B themes
# ---------------------------------------------------------------------------
def test_theme_validation_ok_and_bad():
    validate_theme("dark")
    validate_theme("light", "#123456")
    with pytest.raises(ValueError, match="THEME"):
        validate_theme("neon")
    with pytest.raises(ValueError, match="ACCENT_COLOR"):
        validate_theme("dark", "red")
    with pytest.raises(ConfigError, match="THEME"):
        Config(theme="neon")
    with pytest.raises(ConfigError, match="ACCENT_COLOR"):
        Config(accent_color="#GGHHII")


def test_palette_defaults_and_accent_override():
    dark = palette("dark")
    # default output must stay byte-identical to the pre-theme card
    assert dark["bg"] == "0x0d1117"
    assert dark["accent"] == "0x3fb950"
    assert palette("light")["bg"] == "0xffffff"
    # unknown theme falls back to dark (never crashes a render)
    assert palette("neon")["bg"] == "0x0d1117"
    # accent override normalises to 0xRRGGBB
    assert palette("ocean", "#AABBCC")["accent"] == "0xaabbcc"
    assert palette("dark", "#0d1117")["accent"] == "0x0d1117"


def test_build_ass_default_and_themed():
    from shortforge.video.captions import build_ass

    default = build_ass([])
    assert "Style: Caption,DejaVu Sans,72,&H00FFFFFF,&H00FFFFFF," \
           "&H00000000," in default

    light = palette("light")
    themed = build_ass([], primary_color=light["ass_primary"],
                       outline_color=light["ass_outline"])
    assert "Style: Caption,DejaVu Sans,72,&H00000000,&H00000000," \
           "&H00FFFFFF," in themed


@pytest.mark.skipif(not FFMPEG, reason="ffmpeg not available")
def test_card_e2e_light_theme(tmp_path):
    from shortforge.capture.card_renderer import build_card
    from shortforge.config import detect_font_file
    from shortforge.models import RepoAnalysis, RepoCandidate

    cand = RepoCandidate(
        github_id=7, full_name="example/light-tool",
        html_url="https://github.com/example/light-tool",
        description="A bright tool for testing themed cards.",
        stars=99, language="Python",
    )
    out = tmp_path / "light.webm"
    result = build_card(cand, None, out, duration=3.0,
                        font_file=detect_font_file(),
                        colors=palette("light"))
    assert result == out
    assert out.stat().st_size > 1024


# ---------------------------------------------------------------------------
# 4A weekly digest
# ---------------------------------------------------------------------------
def test_digest_off_by_default(cfg, db):
    from shortforge.digest import send_weekly_digest

    sent: list[str] = []
    assert send_weekly_digest(cfg, db, send=sent.append) is False
    assert sent == []
    # no claim written while disabled
    assert db.meta_get("digest:__none__") is None


def test_digest_sends_once_per_week(cfg, db):
    from shortforge.digest import send_weekly_digest, week_key

    on = dataclasses.replace(cfg, weekly_digest=True)
    sent: list[str] = []

    assert send_weekly_digest(on, db, send=sent.append) is True
    assert len(sent) == 1
    assert "ShortForge digest" in sent[0]
    assert "last 7 days" in sent[0]
    assert db.meta_get(f"digest:{week_key()}") is not None

    # second tick in the same ISO week: silent no-op
    assert send_weekly_digest(on, db, send=sent.append) is False
    assert len(sent) == 1


def test_digest_failure_still_claims_week(cfg, db):
    """Claim-before-send: an uncertain outcome must never retry into
    a duplicate (same discipline as video delivery)."""
    from shortforge.digest import send_weekly_digest, week_key

    on = dataclasses.replace(cfg, weekly_digest=True)
    attempts: list[str] = []

    def _boom(text: str) -> None:
        attempts.append(text)
        raise RuntimeError("network down")

    assert send_weekly_digest(on, db, send=_boom) is False
    assert len(attempts) == 1
    assert db.meta_get(f"digest:{week_key()}") is not None

    # already claimed — no second attempt
    assert send_weekly_digest(on, db, send=_boom) is False
    assert len(attempts) == 1


def test_stats_send_manual_does_not_claim_week(cfg, tmp_path,
                                               monkeypatch, capsys):
    from shortforge.cli import cmd_stats

    monkeypatch.setenv("SHORTFORGE_DB", str(tmp_path / "m.db"))
    sent: list[str] = []

    class _FakeTG:
        def __init__(self, _cfg):
            pass

        def send_text(self, text):
            sent.append(text)
            return None

    monkeypatch.setattr("shortforge.delivery.telegram.TelegramClient",
                        _FakeTG)
    rc = cmd_stats(Namespace(days=0, json=False, send=True))
    assert rc == 0
    assert len(sent) == 1
    assert "ShortForge digest" in sent[0]
    assert "sent to Telegram" in capsys.readouterr().out

    # manual send must NOT consume the weekly auto claim
    from shortforge.db import Database
    from shortforge.digest import week_key
    db = Database(tmp_path / "m.db")
    assert db.meta_get(f"digest:{week_key()}") is None
    db.close()


# ---------------------------------------------------------------------------
# 4C history/schedule --json
# ---------------------------------------------------------------------------
def test_history_json(cfg, tmp_path, monkeypatch, capsys):
    from shortforge.cli import cmd_history
    from shortforge.db import Database

    db_file = tmp_path / "h.db"
    monkeypatch.setenv("SHORTFORGE_DB", str(db_file))
    db = Database(db_file)
    jid = db.create_job(1, "a/b")
    db.save_script(jid, "hello")
    db.close()

    rc = cmd_history(Namespace(limit=20, json=True))
    assert rc == 0
    rows = json.loads(capsys.readouterr().out)
    assert len(rows) == 1
    assert rows[0]["full_name"] == "a/b"
    assert rows[0]["stage"] == "DISCOVERED"


def test_schedule_json(cfg, tmp_path, monkeypatch, capsys):
    from shortforge.cli import cmd_schedule

    monkeypatch.setenv("SHORTFORGE_DB", str(tmp_path / "s.db"))
    rc = cmd_schedule(Namespace(json=True))
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["timezone"] == "Asia/Kolkata"
    assert payload["limit"] == 3
    assert len(payload["slots"]) == 3
    assert payload["slots"][0]["upload_time"] == "12:00"
    assert payload["slots"][0]["state"] in {"open", "reserved"}
    assert payload["slots"][0]["prepare_from"] == "11:15"


# ---------------------------------------------------------------------------
# 4A scheduler-loop hook
# ---------------------------------------------------------------------------
def test_run_loop_checks_weekly_digest(cfg, db, monkeypatch):
    from shortforge.scheduler.clock import SystemClock
    from shortforge.scheduler.runner import SchedulerRunner

    runner = SchedulerRunner(cfg, db, SystemClock(cfg.tz),
                             progress=lambda m: None)
    # isolate: no slot work, no sleeping
    monkeypatch.setattr(runner, "tick",
                        lambda **kw: {"prepared": 0, "delivered": 0,
                                      "errors": []})
    monkeypatch.setattr(runner, "catch_up",
                        lambda: {"processed": 0, "errors": []})
    monkeypatch.setattr(runner.clock, "sleep", lambda s: None)

    calls: list[int] = []
    monkeypatch.setattr(
        "shortforge.digest.send_weekly_digest",
        lambda c, d: calls.append(1))
    runner.run_forever(max_iterations=1)
    assert calls == [1]
