"""Tests for configuration validation and the SQLite layer."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from shortforge.config import Config, ConfigError, redact
from shortforge.db import Database, local_date_for
from shortforge.models import Stage


IST = ZoneInfo("Asia/Kolkata")


def make_cfg(**kw):
    base = dict(
        telegram_bot_token="123456789:AAAAsecretsecretsecretsecret12",
        telegram_chat_id="-1001",
        upload_times=("12:00", "15:00", "18:00"),
        daily_video_limit=3,
    )
    base.update(kw)
    return Config(**base)


# ---------------------------------------------------------------------------
# configuration
# ---------------------------------------------------------------------------
def test_defaults_are_sensible():
    cfg = make_cfg()
    assert cfg.discovery_mode == "mixed"
    assert cfg.max_stars == 999
    assert cfg.popular_min_stars == 1000
    assert cfg.repo_age_days == 7
    assert cfg.timezone_name == "Asia/Kolkata"
    assert cfg.channel_name == "GithubHacker"


def test_upload_times_must_match_limit():
    with pytest.raises(ConfigError, match="UPLOAD_TIMES"):
        make_cfg(upload_times=("12:00", "15:00"))  # limit is 3


def test_upload_times_must_be_ordered_and_unique():
    with pytest.raises(ConfigError):
        make_cfg(upload_times=("18:00", "12:00", "15:00"))
    with pytest.raises(ConfigError):
        make_cfg(upload_times=("12:00", "12:00", "15:00"))


def test_bad_timezone_rejected():
    with pytest.raises(ConfigError, match="TIMEZONE"):
        make_cfg(timezone_name="Mars/Olympus")


def test_bad_discovery_mode_rejected():
    with pytest.raises(ConfigError, match="DISCOVERY_MODE"):
        make_cfg(discovery_mode="everything")


def test_aspect_ratio_enforced():
    with pytest.raises(ConfigError, match="9:16"):
        make_cfg(video_width=1920, video_height=1080)


def test_redact_masks_tokens():
    text = "posting with bot 123456789:AAABCdefghijklmnopqrstuvwxyz123456 now"
    out = redact(text)
    assert "AAABCdefghijklmnopqrstuvwxyz123456" not in out
    assert "REDACTED" in out
    assert "ghp_" not in redact("token ghp_abcdefghijklmnopqrstuvwx123456")


def test_env_precedence(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("CHANNEL_NAME=FromEnvFile\n", encoding="utf-8")
    monkeypatch.setenv("SHORTFORGE_ENV_FILE", str(env_file))
    monkeypatch.delenv("CHANNEL_NAME", raising=False)
    from shortforge.config import load_env_file, load_config

    load_env_file()
    cfg = load_config()
    assert cfg.channel_name == "FromEnvFile"
    # real environment wins over the file
    monkeypatch.setenv("CHANNEL_NAME", "FromProcess")
    cfg2 = load_config()
    assert cfg2.channel_name == "FromProcess"


def test_env_file_permissions_tightened(tmp_path, monkeypatch):
    import stat as st

    env_file = tmp_path / ".env"
    env_file.write_text("X=1\n", encoding="utf-8")
    env_file.chmod(0o644)
    monkeypatch.setenv("SHORTFORGE_ENV_FILE", str(env_file))
    from shortforge.config import load_env_file

    load_env_file()
    mode = env_file.stat().st_mode
    assert not (mode & st.S_IRWXG), "group bits removed"
    assert not (mode & st.S_IRWXO), "other bits removed"


# ---------------------------------------------------------------------------
# database: states, duplicates, slots, cap
# ---------------------------------------------------------------------------
def test_schema_creates_idempotently(tmp_path):
    db = Database(tmp_path / "a.db")
    db2 = Database(tmp_path / "a.db")
    db.close()
    db2.close()


def test_duplicate_repo_processed_flag(tmp_path):
    db = Database(tmp_path / "d.db")
    repo = {"github_id": 1, "full_name": "a/b", "html_url": "u",
            "stars": 1}
    db.upsert_repository(repo, discovered_at="t")
    assert not db.is_processed(1)
    db.mark_processed(1)
    assert db.is_processed(1)
    # upsert refresh without resetting the flag
    db.upsert_repository(repo, discovered_at="t")
    assert db.is_processed(1)
    db.close()


def test_star_growth_requires_two_observations(tmp_path):
    db = Database(tmp_path / "s.db")
    repo = {"github_id": 7, "full_name": "a/g", "html_url": "u",
            "stars": 10}
    db.upsert_repository(repo, discovered_at="t")
    assert db.star_growth(7) is None          # single observation

    # Two explicit observations at distinct timestamps (growth is
    # computed ONLY from stored history — never invented). Replace the
    # auto-recorded row so ordering is deterministic.
    db.connection.execute("DELETE FROM star_history WHERE github_id=7")
    db.connection.execute(
        "INSERT INTO star_history(github_id, observed_at, stars)"
        " VALUES (?,?,?)", (7, "2026-12-01T00:00:00", 10))
    db.connection.execute(
        "INSERT INTO star_history(github_id, observed_at, stars)"
        " VALUES (?,?,?)", (7, "2026-12-20T00:00:00", 34))
    growth = db.star_growth(7)
    assert growth == 24
    db.close()


def test_slot_reservation_atomic(tmp_path):
    db = Database(tmp_path / "r.db")
    db.ensure_day_slots("2026-12-20", ["12:00", "15:00", "18:00"])
    db.upsert_repository({"github_id": 5, "full_name": "a/b",
                          "html_url": "u", "stars": 3},
                         discovered_at="t")
    j1 = db.reserve_slot_with_repo("2026-12-20", 0, github_id=5,
                                   full_name="a/b")
    j2 = db.reserve_slot_with_repo("2026-12-20", 0, github_id=5,
                                   full_name="a/b")
    assert j1 is not None
    assert j2 is None, "second reservation must lose"
    db.close()


def test_repo_with_live_job_not_reused(tmp_path):
    db = Database(tmp_path / "r2.db")
    db.ensure_day_slots("2026-12-20", ["12:00", "15:00", "18:00"])
    db.upsert_repository({"github_id": 5, "full_name": "a/b",
                          "html_url": "u", "stars": 3},
                         discovered_at="t")
    j1 = db.reserve_slot_with_repo("2026-12-20", 0, github_id=5,
                                   full_name="a/b")
    j2 = db.reserve_slot_with_repo("2026-12-20", 1, github_id=5,
                                   full_name="a/b")
    assert j1 is not None
    assert j2 is None, "repository with a live job cannot be reused"
    # after delivery the repo is processed -> still blocked (unless force)
    db.set_stage(j1, Stage.DELIVERED)
    db.mark_processed_from_job(j1)
    j3 = db.reserve_slot_with_repo("2026-12-20", 1, github_id=5,
                                   full_name="a/b")
    assert j3 is None
    j4 = db.reserve_slot_with_repo("2026-12-20", 1, github_id=5,
                                   full_name="a/b", force=True)
    assert j4 is not None, "force option allows re-processing"
    db.close()


def test_daily_cap_counting_and_dedupe(tmp_path):
    db = Database(tmp_path / "c.db")
    today = "2026-12-20"
    assert db.record_upload(1, today, 0, "111") is True
    assert db.record_upload(1, today, 0, "111") is False, "dedupe by job"
    assert db.record_upload(2, today, 1, "222") is True
    assert db.confirmed_uploads_today(today) == 2
    assert db.confirmed_uploads_today("2026-12-19") == 0
    db.close()


def test_delivery_tracking_states(tmp_path):
    db = Database(tmp_path / "dl.db")
    db.upsert_delivery(1, "video", "uncertain", error="timeout")
    rec = db.get_delivery(1, "video")
    assert rec["state"] == "uncertain"
    db.upsert_delivery(1, "video", "sent", message_id="55")
    rec = db.get_delivery(1, "video")
    assert rec["state"] == "sent"
    assert rec["telegram_message_id"] == "55"
    assert rec["attempts"] == 2
    # message id is not clobbered by later extra sends without id
    db.upsert_delivery(1, "video", "sent")
    assert db.get_delivery(1, "video")["telegram_message_id"] == "55"
    db.close()


def test_stage_resume_and_retry_history(tmp_path):
    db = Database(tmp_path / "st.db")
    jid = db.create_job(1, "a/b")
    db.set_stage(jid, Stage.ANALYZING)
    db.set_stage(jid, Stage.FAILED, error="boom",
                 error_stage=Stage.ANALYZING)
    job = db.get_job(jid)
    assert job["stage"] == Stage.FAILED
    assert job["retry_count"] == 1
    history = __import__("json").loads(job["error_history"])
    assert history[-1]["stage"] == Stage.ANALYZING
    resume = db.reset_for_retry(jid)
    assert resume == Stage.ANALYZING
    assert db.get_job(jid)["stage"] == Stage.ANALYZING
    db.close()


def test_close_missed_slots(tmp_path):
    db = Database(tmp_path / "m.db")
    db.ensure_day_slots("2026-12-19", ["12:00", "15:00", "18:00"])
    db.ensure_day_slots("2026-12-20", ["12:00", "15:00", "18:00"])
    closed = db.close_missed_slots("2026-12-19")
    assert closed == 3
    assert all(s["state"] == "missed"
               for s in db.slots_for_day("2026-12-19"))
    # delivered slots are untouched
    db.close_missed_slots("2026-12-20")
    db.set_slot_state("2026-12-20", 0, "delivered",
                      delivered_at="t")
    db.close_missed_slots("2026-12-20")
    assert db.get_slot("2026-12-20", 0)["state"] == "delivered"
    db.close()


def test_has_live_job_mirrors_reserve_duplicate_rule(db):
    """A just-reserved repo must count as 'in use' for later picks.

    repositories.processed only flips at delivery, so within one
    multi-video run has_live_job is what stops the same top-ranked
    repo being picked twice ('taken or duplicate' on slot 2+).
    """
    jid = db.create_job(github_id=555, full_name="x/live")
    assert db.has_live_job(555)

    db.set_stage(jid, Stage.FAILED)          # terminal → reusable
    assert not db.has_live_job(555)

    jid2 = db.create_job(github_id=556, full_name="x/done")
    db.set_stage(jid2, Stage.DELIVERED)      # terminal → reusable
    assert not db.has_live_job(556)

    assert not db.has_live_job(424242)       # unknown repo
