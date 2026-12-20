"""Phase 3 (v2.4.0): `shortforge stats`, `doctor --online`,
`clean --dry-run` — plus launcher offline classification."""

from __future__ import annotations

import json
import os
import time
from argparse import Namespace
from pathlib import Path

import pytest

from shortforge.models import Stage


@pytest.fixture()
def stats_db(tmp_path, monkeypatch):
    """Isolated DB wired to the path load_config()/the CLI will use."""
    db_file = tmp_path / "stats.db"
    monkeypatch.setenv("SHORTFORGE_DB", str(db_file))
    from shortforge.db import Database

    database = Database(db_file)
    yield database
    database.close()


def _seed(db) -> None:
    """Two repos, three jobs, one full-cap day, uploads, deliveries."""
    db.upsert_repository(
        {"github_id": 1, "full_name": "a/one", "html_url": "u1",
         "stars": 100},
        discovered_at="2026-12-01T00:00:00")
    db.upsert_repository(
        {"github_id": 2, "full_name": "a/two", "html_url": "u2",
         "stars": 50},
        discovered_at="2026-12-19T00:00:00")
    # Replace the auto-stamped "now" observations with controlled
    # timestamps so windowed stats are deterministic.
    with db.tx() as conn:
        conn.execute("DELETE FROM star_history")
        conn.executemany(
            """INSERT INTO star_history
               (github_id, observed_at, stars) VALUES (?,?,?)""",
            [(1, "2026-12-01T00:00:00", 100),
             (1, "2026-12-02T00:00:01", 150),   # growth +50
             (2, "2026-12-19T00:00:00", 50)],
        )

    j1 = db.create_job(1, "a/one")
    db.set_stage(j1, Stage.DELIVERED)
    j2 = db.create_job(2, "a/two")
    db.set_stage(j2, Stage.FAILED)
    db.create_job(1, "a/one")  # still in progress (DISCOVERED)

    # one full-cap day (3 delivered) + one day with a missed slot
    db.ensure_day_slots("2026-12-18", ["12:00", "15:00", "18:00"])
    for n in range(3):
        db.set_slot_state("2026-12-18", n, "delivered",
                          delivered_at="2026-12-18T12:00:00")
    db.ensure_day_slots("2026-12-19", ["12:00", "15:00", "18:00"])
    db.set_slot_state("2026-12-19", 0, "missed")

    db.record_upload(j1, "2026-12-18", 0, "msg1")
    db.upsert_delivery(j1, "video", "sent", message_id="m1")
    db.upsert_delivery(j1, "meta", "sent", message_id="m2")
    db.upsert_delivery(j2, "video", "failed", error="boom")


def test_stats_empty_db(stats_db):
    s = stats_db.stats()
    assert s["since"] == "all-time"
    assert s["repositories"]["discovered"] == 0
    assert s["jobs"]["total"] == 0
    assert s["jobs"]["success_rate_pct"] is None
    assert s["slots"]["full_cap_days"] == 0
    assert s["slots"]["active_days"] == 0
    assert s["uploads"]["confirmed"] == 0
    assert s["telegram"]["sent_total"] == 0


def test_stats_seeded_aggregates(stats_db):
    _seed(stats_db)
    s = stats_db.stats(daily_cap=3)

    r = s["repositories"]
    assert r["discovered"] == 2
    assert r["current_stars"] == 150          # 100 + 50
    assert r["star_observations"] == 3
    assert r["star_growth"] == 50             # repo 1: 100 -> 150

    j = s["jobs"]
    assert j["total"] == 3
    assert j["delivered"] == 1
    assert j["failed"] == 1
    assert j["in_progress"] == 1
    assert j["success_rate_pct"] == 50.0

    sl = s["slots"]
    assert sl["delivered"] == 3
    assert sl["missed"] == 1
    assert sl["full_cap_days"] == 1
    assert sl["active_days"] == 1
    assert sl["other"] == 2                   # two still-open slots

    u = s["uploads"]
    assert u["confirmed"] == 1
    assert u["first"] and u["last"]

    t = s["telegram"]
    assert t["sent_total"] == 2
    assert t["sent_by_kind"] == {"video": 1, "meta": 1}


def test_stats_since_window_filters(stats_db):
    _seed(stats_db)
    s = stats_db.stats(since="2026-12-19", daily_cap=3)
    # only repo 2 was discovered on/after the cutoff
    assert s["repositories"]["discovered"] == 1
    # repo 1's older star observation falls outside the window
    assert s["repositories"]["star_observations"] == 1
    assert s["repositories"]["star_growth"] == 0
    # only the 12-19 slot day is in the window (nothing delivered)
    assert s["slots"]["delivered"] == 0
    assert s["slots"]["missed"] == 1
    assert s["slots"]["full_cap_days"] == 0
    # jobs were all created "now" by the fixture -> all in window
    assert s["jobs"]["total"] == 3


def test_stats_cli_json_and_table(stats_db, capsys):
    _seed(stats_db)
    from shortforge.cli import cmd_stats

    rc = cmd_stats(Namespace(days=0, json=True))
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["jobs"]["delivered"] == 1
    assert payload["telegram"]["sent_total"] == 2
    assert payload["since"] == "all-time"

    # windowed JSON carries a real date bound
    rc = cmd_stats(Namespace(days=7, json=True))
    assert rc == 0
    windowed = json.loads(capsys.readouterr().out)
    assert windowed["since"] != "all-time"
    assert len(windowed["since"]) == 10

    # human table renders without error
    rc = cmd_stats(Namespace(days=0, json=False))
    assert rc == 0
    assert "Success rate" in capsys.readouterr().out


def test_stats_is_launcher_offline_command():
    """stats must never take the launcher's update/lock path."""
    import shortforge_launcher as launcher

    assert "stats" in launcher.OFFLINE_COMMANDS
    command, is_job = launcher._classify(["stats", "--json"])
    assert command == "stats" and is_job is False


def test_cleanup_temp_dry_run_then_real(cfg):
    from shortforge.hardware import cleanup_temp

    stale = cfg.tmp_dir / "stale.txt"
    stale.write_text("x", encoding="utf-8")
    old = time.time() - 48 * 3600
    os.utime(stale, (old, old))
    fresh = cfg.tmp_dir / "fresh.txt"
    fresh.write_text("y", encoding="utf-8")

    # dry run: reports the stale file, deletes nothing
    items = cleanup_temp(cfg, max_age_hours=24, dry_run=True)
    assert [p for p, _size in items] == [stale]
    assert items[0][1] == 1
    assert stale.exists() and fresh.exists()

    # real run: removes only the stale file
    items = cleanup_temp(cfg, max_age_hours=24)
    assert [p for p, _size in items] == [stale]
    assert not stale.exists()
    assert fresh.exists()


def test_clean_cli_dry_run(cfg, tmp_path, monkeypatch, capsys):
    from shortforge.cli import cmd_clean

    cli_tmp = tmp_path / "cli-tmp"
    cli_tmp.mkdir()
    monkeypatch.setenv("SHORTFORGE_TMP", str(cli_tmp))
    stale = cli_tmp / "stale.bin"
    stale.write_bytes(b"x" * 100)
    old = time.time() - 48 * 3600
    os.utime(stale, (old, old))

    rc = cmd_clean(Namespace(dry_run=True, older_than=24,
                             completed=False))
    assert rc == 0
    out = capsys.readouterr().out
    assert "Dry run" in out
    assert "nothing was deleted" in out
    assert "stale.bin" in out
    assert stale.exists()                     # survived the dry run

    rc = cmd_clean(Namespace(dry_run=False, older_than=24,
                             completed=False))
    assert rc == 0
    assert not stale.exists()                 # real run removes it


def test_github_rate_probe_ok_and_fail(monkeypatch):
    import urllib.request

    import shortforge.cli as cli

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return json.dumps(
                {"resources": {"core": {"remaining": 42}}}
            ).encode("utf-8")

    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda *a, **k: _FakeResp())
    name, status, detail, bad = cli._github_rate_probe()
    assert (name, status, bad) == ("GitHub API", "OK", False)
    assert "42" in detail

    def _boom(*_a, **_k):
        raise OSError("no route to host")

    monkeypatch.setattr(urllib.request, "urlopen", _boom)
    name, status, detail, bad = cli._github_rate_probe()
    assert (name, status, bad) == ("GitHub API", "FAIL", True)
    assert "unreachable" in detail


def test_doctor_online_gates_the_network_probe(cfg, monkeypatch,
                                               capsys):
    """Default doctor stays offline; --online adds the GitHub row."""
    import shortforge.cli as cli

    calls: list[int] = []

    def _fake_probe():
        calls.append(1)
        return ("GitHub API", "OK", "fake probe", False)

    monkeypatch.setattr(cli, "_github_rate_probe", _fake_probe)

    cli.cmd_doctor(Namespace(online=False))
    assert calls == []                        # offline guarantee
    capsys.readouterr()

    cli.cmd_doctor(Namespace(online=True))
    assert calls == [1]
    out = capsys.readouterr().out
    assert "GitHub API" in out
    assert "fake probe" in out
