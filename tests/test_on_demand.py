"""v2.8.0 on-demand mode: prompt, per-run quota; v2.8.5 one-by-one sends.

The user-facing contract: `run` asks "How many videos do you want?"
(interactively) or takes `--count N` (scripts), and every video is
sent to Telegram the moment it reaches READY — one by one, each
message carrying the title + GitHub link (never one combined batch).
Background auto-run and the fixed-times schedule are gone.
"""

from __future__ import annotations

import json
import sys
from argparse import Namespace
from pathlib import Path

from shortforge import cli
from shortforge.config import load_config
from shortforge.db import Database, local_date_for
from shortforge.models import Stage


def _ns(**kw) -> Namespace:
    base = dict(count=None, send=False, once=False, interval=30.0,
                force=False, url=None, category=None, max_stars=None,
                min_stars=None)
    base.update(kw)
    return Namespace(**base)


def _db_env(tmp_path, monkeypatch) -> Database:
    """Isolated DB (load_config reads SHORTFORGE_DB, not HOME)."""
    path = tmp_path / "ondemand.db"
    monkeypatch.setenv("SHORTFORGE_DB", str(path))
    return Database(str(path))


# ------------------------------------------------------------- the prompt

def test_prompt_accepts_a_number(monkeypatch):
    monkeypatch.setattr("builtins.input", lambda _p: "5")
    assert cli._prompt_video_count() == 5


def test_prompt_retries_until_valid(monkeypatch):
    answers = iter(["abc", "0", "7"])   # three tries is the limit
    monkeypatch.setattr("builtins.input", lambda _p: next(answers))
    assert cli._prompt_video_count() == 7


def test_prompt_eof_cancels(monkeypatch):
    def boom(_p=""):
        raise EOFError
    monkeypatch.setattr("builtins.input", boom)
    assert cli._prompt_video_count() is None


# --------------------------------------------------- labels & session quota

def test_slot_labels_are_valid_ascending_times():
    labels = cli._slot_labels(5)
    assert labels == ("00:00", "00:01", "00:02", "00:03", "00:04")
    assert len(set(labels)) == 5
    assert list(labels) == sorted(labels)


def test_session_cfg_quota_is_confirmed_plus_request(tmp_home, tmp_path,
                                                     monkeypatch):
    db = _db_env(tmp_path, monkeypatch)
    cfg = load_config()
    today = local_date_for(cfg.tz)
    db.ensure_day_slots(today, ("12:00", "15:00", "18:00"))
    jid = db.create_job(github_id=4242, full_name="x/y",
                        slot_date=today, slot_no=0)
    db.record_upload(jid, today, 0, "msg-1")   # one video already sent

    session = cli._session_cfg(cfg, db, 3)
    # quota = today's confirmed (1) + requested (3); validation inside
    # replace() also proves upload_times length matches the limit.
    assert session.daily_video_limit == 4
    assert len(session.upload_times) == 4
    assert list(session.upload_times) == sorted(set(session.upload_times))
    # unrelated config is preserved
    assert session.tz is not None


# ------------------------------------------------------------ run gating

def test_run_noninteractive_without_count_errors(tmp_home, capsys):
    # pytest's stdin/stdout are not TTYs → must refuse cleanly,
    # never generate or send anything.
    rc = cli.cmd_run(_ns())
    assert rc == cli.EXIT_ERROR
    out = capsys.readouterr().out
    assert "Background auto-run was removed" in out
    assert "--count" in out


def test_run_count_out_of_range_rejected(tmp_home, capsys):
    rc = cli.cmd_run(_ns(count=21))
    assert rc == cli.EXIT_ERROR
    assert "between 1 and 20" in capsys.readouterr().out


# ------------------------------------------------- interactive happy path

def test_run_asks_interactively_then_sends_one_by_one(
        tmp_home, tmp_path, monkeypatch, capsys):
    _db_env(tmp_path, monkeypatch)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    def fake_input(prompt=""):
        print(prompt, end="")
        return "3"

    monkeypatch.setattr("builtins.input", fake_input)

    calls: list[tuple] = []

    def fake_gen(cfg, db, args, count, *, on_ready=None):
        calls.append(("generate", count, cfg.daily_video_limit))
        # the real _generate_batch fires on_ready per job the moment
        # it reaches READY — mimic that contract here
        for jid in (11, 12, 13):
            if on_ready is not None:
                on_ready(jid)
        return [11, 12, 13], 0

    def fake_deliver(cfg, db, jobs):
        calls.append(("deliver", list(jobs)))
        return len(jobs), []

    monkeypatch.setattr(cli, "_generate_batch", fake_gen)
    monkeypatch.setattr(cli, "_batch_deliver", fake_deliver)

    rc = cli.cmd_run(_ns())
    assert rc == cli.EXIT_OK
    out = capsys.readouterr().out
    # the tool really asked the question…
    assert "How many videos do you want?" in out
    # …and EVERY job was delivered individually, right when ready:
    assert calls[0] == ("generate", 3, 3)   # quota = confirmed 0 + 3
    assert calls[1:] == [("deliver", [11]), ("deliver", [12]),
                         ("deliver", [13])]
    assert "one batch" not in out          # batch wording is gone
    assert "Sent #11 ✓" in out
    assert "Delivered 3/3" in out


def test_generate_batch_fires_on_ready_per_job_in_order(
        tmp_home, tmp_path, monkeypatch):
    """Order contract of the real _generate_batch: gen → send, per job."""
    db = _db_env(tmp_path, monkeypatch)
    cfg = load_config()
    ids = iter([101, 102])
    monkeypatch.setattr(cli, "_select_and_reserve",
                        lambda *a, **k: next(ids))
    order: list[tuple[str, int]] = []

    class FakePipeline:
        def __init__(self, cfg, db, progress=None):
            pass

        def run_job(self, job_id, force=False):
            order.append(("gen", job_id))

    monkeypatch.setattr("shortforge.pipeline.Pipeline", FakePipeline)
    jobs, failures = cli._generate_batch(
        cfg, db, _ns(count=2), 2,
        on_ready=lambda jid: order.append(("send", jid)))
    assert jobs == [101, 102]
    assert failures == 0
    assert order == [("gen", 101), ("send", 101),
                     ("gen", 102), ("send", 102)]


def test_run_count_skips_prompt(tmp_home, tmp_path, monkeypatch, capsys):
    _db_env(tmp_path, monkeypatch)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    def no_prompt(_p=""):
        raise AssertionError("prompt must not appear with --count")

    monkeypatch.setattr("builtins.input", no_prompt)

    def fake_gen(cfg, db, args, count, *, on_ready=None):
        if on_ready is not None:
            on_ready(1)          # sent the moment it is READY
        return [1], 0

    monkeypatch.setattr(cli, "_generate_batch", fake_gen)
    delivered: list[list[int]] = []
    monkeypatch.setattr(
        cli, "_batch_deliver",
        lambda cfg, db, jobs: (delivered.append(list(jobs)) or len(jobs), []))

    rc = cli.cmd_run(_ns(count=1))
    assert rc == cli.EXIT_OK
    assert delivered == [[1]]


def test_run_send_delivers_ready_without_generating(
        tmp_home, tmp_path, monkeypatch, capsys):
    db = _db_env(tmp_path, monkeypatch)
    cfg = load_config()
    today = local_date_for(cfg.tz)
    db.ensure_day_slots(today, ("12:00",))
    jid = db.create_job(github_id=7, full_name="a/b",
                        slot_date=today, slot_no=0)
    db.set_stage(jid, Stage.READY)

    def must_not_generate(*_a, **_k):
        raise AssertionError("--send must not generate")

    monkeypatch.setattr(cli, "_generate_batch", must_not_generate)
    monkeypatch.setattr(cli, "_batch_deliver",
                        lambda c, d, jobs: (len(jobs), []))

    rc = cli.cmd_run(_ns(send=True))
    assert rc == cli.EXIT_OK
    assert "generated video(s)" in capsys.readouterr().out


# ---------------------------------------------------------- batch delivery

def test_batch_deliver_continues_past_failure(tmp_home, tmp_path,
                                              monkeypatch):
    db = _db_env(tmp_path, monkeypatch)
    cfg = load_config()
    today = local_date_for(cfg.tz)
    db.ensure_day_slots(today, ("00:00", "00:01"))
    jid1 = db.create_job(github_id=1, full_name="a/one",
                         slot_date=today, slot_no=0)
    jid2 = db.create_job(github_id=2, full_name="b/two",
                         slot_date=today, slot_no=1)
    db.set_stage(jid1, Stage.READY)
    db.set_stage(jid2, Stage.READY)
    # link job → slot exactly like production reservation does
    assert db.reserve_slot(today, 0, job_id=jid1, github_id=1)
    assert db.reserve_slot(today, 1, job_id=jid2, github_id=2)

    from shortforge.scheduler.runner import SchedulerRunner
    attempted: list[int] = []

    def fake_deliver(self, slot):
        job_id = int(slot["job_id"])
        attempted.append(job_id)
        if job_id == jid1:
            raise RuntimeError("upload exploded")

    monkeypatch.setattr(SchedulerRunner, "_deliver_slot", fake_deliver)
    session = cli._session_cfg(cfg, db, 2)
    delivered, errors = cli._batch_deliver(session, db, [jid1, jid2])

    # first failure must NOT abort the batch…
    assert attempted == [jid1, jid2]
    assert delivered == 1
    assert len(errors) == 1
    assert str(jid1) in errors[0]


# ------------------------------------------------------ status & schedule

def test_status_json_declares_on_demand(tmp_home, tmp_path, monkeypatch,
                                        capsys):
    _db_env(tmp_path, monkeypatch)
    from shortforge.cli import cmd_status

    rc = cmd_status(Namespace(json=True, clear_pending=False))
    assert rc == cli.EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["mode"] == "on-demand"
    assert payload["next_delivery"] is None   # key kept, always null


def test_status_display_has_no_schedule_advertising(tmp_home, tmp_path,
                                                    monkeypatch, capsys):
    _db_env(tmp_path, monkeypatch)
    from shortforge.cli import cmd_status

    rc = cmd_status(Namespace(json=False, clear_pending=False))
    assert rc == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "On-demand mode" in out
    assert "Next delivery" not in out
    assert "Auto-send" not in out


def test_schedule_json_marks_on_demand(tmp_home, tmp_path, monkeypatch,
                                       capsys):
    _db_env(tmp_path, monkeypatch)
    from shortforge.cli import cmd_schedule

    rc = cmd_schedule(Namespace(json=True))
    assert rc == cli.EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["mode"] == "on-demand"
    # bookkeeping rows still exist for status/history consumers
    assert len(payload["slots"]) == 3


# ------------------------------------------------------------ start cleanup

def test_start_removes_legacy_service_and_prints_guidance(
        tmp_home, monkeypatch, capsys):
    home = Path(tmp_home)
    monkeypatch.setenv("HOME", str(home))   # Path.home() honours HOME
    unit_dir = home / ".config/systemd/user"
    unit_dir.mkdir(parents=True)
    unit = unit_dir / "shortforge.service"
    unit.write_text("[Unit]\n", encoding="utf-8")

    def no_systemctl(*_a, **_k):
        raise FileNotFoundError("systemctl")

    monkeypatch.setattr(cli.subprocess, "run", no_systemctl)

    rc = cli.cmd_start(_ns())
    assert rc == cli.EXIT_OK
    assert not unit.exists()          # legacy unit removed
    out = capsys.readouterr().out
    assert "on-demand" in out
    assert "shortforge run" in out


def test_start_fresh_install_writes_no_unit(tmp_home, monkeypatch, capsys):
    home = Path(tmp_home)
    monkeypatch.setenv("HOME", str(home))

    def no_systemctl(*_a, **_k):
        raise FileNotFoundError("systemctl")

    monkeypatch.setattr(cli.subprocess, "run", no_systemctl)

    rc = cli.cmd_start(_ns())
    assert rc == cli.EXIT_OK
    unit_dir = home / ".config/systemd/user"
    assert not (unit_dir / "shortforge.service").exists()
    assert not (unit_dir / "shortforge.timer").exists()
    assert "on-demand" in capsys.readouterr().out


# ------------------------------------------------------------- doc guard

def test_readme_no_longer_advertises_fixed_times():
    text = Path("README.md").read_text(encoding="utf-8")
    assert "12:00 / 15:00 / 18:00" not in text
    assert "three Shorts a day" not in text
    assert "24/7 scheduler" not in text
    assert "shortforge run" in text   # on-demand entry point documented


def test_pick_candidate_skips_live_and_processed_repos(
        tmp_home, tmp_path, monkeypatch):
    """Same-session dedup: never pick a repo that already holds a job.

    Regression: `run` asked for 3 videos, slot 0 reserved repo X,
    slot 1 re-picked X (processed flag not set until delivery) and
    reserve returned None → 'taken or duplicate' → only 1 video.
    """
    from types import SimpleNamespace

    db = _db_env(tmp_path, monkeypatch)
    for gid, name in ((1, "a/free"), (2, "b/live"), (3, "c/done")):
        db.upsert_repository(
            {"github_id": gid, "full_name": name,
             "html_url": f"https://github.com/{name}"},
            discovered_at="2026-12-23T00:00:00",
        )
    db.create_job(github_id=2, full_name="b/live")   # live (DISCOVERED)
    db.mark_processed(3)                             # already delivered

    ranked = [
        SimpleNamespace(github_id=2, full_name="b/live"),
        SimpleNamespace(github_id=3, full_name="c/done"),
        SimpleNamespace(github_id=1, full_name="a/free"),
    ]
    # skips the live-job repo AND the processed one → picks the free one
    assert cli._pick_candidate(ranked, db).github_id == 1
    # --force bypasses both guards (matches reserve_slot_with_repo)
    assert cli._pick_candidate(ranked, db, force=True).github_id == 2
    # nothing free → None (caller reports 'already in use')
    assert cli._pick_candidate(ranked[:2], db) is None
