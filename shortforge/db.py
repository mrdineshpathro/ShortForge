"""SQLite persistence: repositories, jobs, star history, daily slots.

Design goals (sections 13-14):
  * every repository is processed at most once (unless forced);
  * jobs resume from the last successful stage after a crash;
  * three daily slots are reserved atomically, keyed by local date;
  * one shared daily delivery cap across every code path;
  * Telegram message ids and per-message delivery state are tracked
    independently so retries never re-upload an already-sent video.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, date as date_cls
from pathlib import Path
from typing import Any, Iterator

from .models import Stage

log = logging.getLogger("shortforge.db")

_SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS repositories (
    github_id INTEGER PRIMARY KEY,
    full_name TEXT NOT NULL UNIQUE,
    html_url TEXT NOT NULL,
    description TEXT DEFAULT '',
    stars INTEGER DEFAULT 0,
    forks INTEGER DEFAULT 0,
    language TEXT DEFAULT '',
    license TEXT DEFAULT '',
    topics TEXT DEFAULT '[]',
    created_at TEXT DEFAULT '',
    updated_at TEXT DEFAULT '',
    pushed_at TEXT DEFAULT '',
    discovered_at TEXT NOT NULL,
    first_seen_stars INTEGER DEFAULT 0,
    processed INTEGER DEFAULT 0,
    force_count INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS star_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    github_id INTEGER NOT NULL,
    observed_at TEXT NOT NULL,
    stars INTEGER NOT NULL,
    UNIQUE(github_id, observed_at)
);
CREATE INDEX IF NOT EXISTS idx_star_history_repo ON star_history(github_id, observed_at);

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    github_id INTEGER NOT NULL,
    full_name TEXT NOT NULL,
    stage TEXT NOT NULL DEFAULT 'DISCOVERED',
    slot_date TEXT,                 -- local YYYY-MM-DD this job is reserved for
    slot_no INTEGER,                -- 0-based slot index within the day
    script TEXT DEFAULT '',
    video_path TEXT DEFAULT '',
    output_dir TEXT DEFAULT '',
    error TEXT DEFAULT '',
    error_history TEXT DEFAULT '[]',
    retry_count INTEGER DEFAULT 0,
    force INTEGER DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_slot
    ON jobs(slot_date, slot_no) WHERE slot_date IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_jobs_stage ON jobs(stage);
CREATE INDEX IF NOT EXISTS idx_jobs_github ON jobs(github_id);

CREATE TABLE IF NOT EXISTS deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    message_kind TEXT NOT NULL,      -- video|meta|thumbnail|zip
    state TEXT NOT NULL,             -- pending|sending|sent|failed|uncertain
    telegram_message_id TEXT DEFAULT '',
    attempts INTEGER DEFAULT 0,
    last_error TEXT DEFAULT '',
    updated_at TEXT NOT NULL,
    UNIQUE(job_id, message_kind)
);

CREATE TABLE IF NOT EXISTS daily_slots (
    slot_date TEXT NOT NULL,         -- local YYYY-MM-DD
    slot_no INTEGER NOT NULL,        -- 0-based
    slot_time TEXT NOT NULL,         -- HH:MM
    state TEXT NOT NULL,             -- open|reserved|preparing|ready|uploading|delivered|missed|blocked
    job_id INTEGER,
    repo_github_id INTEGER,
    reserved_at TEXT,
    delivered_at TEXT,
    claimed_at TEXT,                 -- atomic upload claim (concurrency guard)
    updated_at TEXT NOT NULL,
    PRIMARY KEY (slot_date, slot_no)
);

CREATE TABLE IF NOT EXISTS upload_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    slot_date TEXT NOT NULL,
    slot_no INTEGER NOT NULL,
    video_message_id TEXT DEFAULT '',
    uploaded_at TEXT NOT NULL,
    UNIQUE(job_id)
);
"""


class Database:
    """Thread-safe wrapper around a single SQLite file."""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        conn = self.connection
        conn.executescript(_SCHEMA)
        # lightweight migrations for databases created by older builds
        cols = [r["name"] for r in conn.execute(
            "PRAGMA table_info(daily_slots)").fetchall()]
        if "claimed_at" not in cols:
            conn.execute("ALTER TABLE daily_slots ADD COLUMN claimed_at TEXT")
        conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES('schema_version', ?)",
            (str(_SCHEMA_VERSION),),
        )
        conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES('created_at', ?)",
            (datetime.utcnow().isoformat(timespec="seconds"),),
        )

    # ------------------------------------------------------------------
    # connection handling
    # ------------------------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self.path, timeout=30, isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    @property
    def connection(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = self._connect()
            self._local.conn = conn
        return conn

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """Immediate transaction with automatic rollback on error."""
        conn = self.connection
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
            self._local.conn = None

    # ------------------------------------------------------------------
    # repositories & star history
    # ------------------------------------------------------------------
    def upsert_repository(self, repo: dict[str, Any], *, discovered_at: str) -> bool:
        """Insert or refresh a repository row. Returns True if newly inserted."""
        now_stars = int(repo.get("stars", 0))
        with self.tx() as conn:
            cur = conn.execute(
                """INSERT INTO repositories
                   (github_id, full_name, html_url, description, stars, forks,
                    language, license, topics, created_at, updated_at, pushed_at,
                    discovered_at, first_seen_stars)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(github_id) DO UPDATE SET
                     stars=excluded.stars,
                     forks=excluded.forks,
                     description=excluded.description,
                     updated_at=excluded.updated_at,
                     pushed_at=excluded.pushed_at""",
                (
                    repo["github_id"], repo["full_name"], repo["html_url"],
                    repo.get("description", ""), now_stars, repo.get("forks", 0),
                    repo.get("language", ""), repo.get("license", ""),
                    json.dumps(repo.get("topics", [])),
                    repo.get("created_at", ""), repo.get("updated_at", ""),
                    repo.get("pushed_at", ""), discovered_at, now_stars,
                ),
            )
            inserted = cur.rowcount == 1
            # Star observation with a unique timestamp (per second).
            conn.execute(
                """INSERT OR IGNORE INTO star_history(github_id, observed_at, stars)
                   VALUES (?,?,?)""",
                (repo["github_id"],
                 datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S"),
                 now_stars),
            )
        return inserted

    def get_repository(self, github_id: int) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM repositories WHERE github_id=?", (github_id,)
        ).fetchone()
        return dict(row) if row else None

    def get_repository_by_name(self, full_name: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM repositories WHERE full_name=?", (full_name,)
        ).fetchone()
        return dict(row) if row else None

    def star_growth(self, github_id: int) -> int | None:
        """Actual observed star growth (latest - earliest). None when <2 samples."""
        rows = self.connection.execute(
            """SELECT stars FROM star_history WHERE github_id=?
               ORDER BY observed_at ASC""",
            (github_id,),
        ).fetchall()
        if len(rows) < 2:
            return None
        return int(rows[-1]["stars"]) - int(rows[0]["stars"])

    def is_processed(self, github_id: int) -> bool:
        row = self.connection.execute(
            "SELECT processed FROM repositories WHERE github_id=?",
            (github_id,),
        ).fetchone()
        return bool(row and row["processed"])

    def has_live_job(self, github_id: int) -> bool:
        """True while a non-terminal job exists for this repository.

        Mirrors the duplicate rule inside reserve_slot_with_repo:
        ``repositories.processed`` only flips at delivery, so within a
        multi-video session a just-reserved repo would be discovered
        and re-picked again without this check (reserve then returns
        None → 'taken or duplicate').
        """
        row = self.connection.execute(
            """SELECT id FROM jobs
               WHERE github_id=? AND stage NOT IN (?,?)""",
            (github_id, Stage.DELIVERED, Stage.FAILED),
        ).fetchone()
        return row is not None

    def mark_processed(self, github_id: int) -> None:
        with self.tx() as conn:
            conn.execute(
                "UPDATE repositories SET processed=1 WHERE github_id=?",
                (github_id,),
            )

    def bump_force(self, github_id: int) -> None:
        with self.tx() as conn:
            conn.execute(
                "UPDATE repositories SET force_count=force_count+1 WHERE github_id=?",
                (github_id,),
            )

    def mark_processed_from_job(self, job_id: int) -> None:
        """Mark the job's repository as processed (duplicate prevention)."""
        job = self.get_job(job_id)
        if not job:
            return
        repo = self.get_repository_by_name(job["full_name"])
        if repo:
            self.mark_processed(repo["github_id"])

    # ------------------------------------------------------------------
    # jobs
    # ------------------------------------------------------------------
    def create_job(self, github_id: int, full_name: str, *,
                   slot_date: str | None = None,
                   slot_no: int | None = None,
                   force: bool = False) -> int:
        now = datetime.utcnow().isoformat(timespec="seconds")
        with self.tx() as conn:
            cur = conn.execute(
                """INSERT INTO jobs
                   (github_id, full_name, stage, slot_date, slot_no, force,
                    created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (github_id, full_name, Stage.DISCOVERED, slot_date, slot_no,
                 1 if force else 0, now, now),
            )
            return int(cur.lastrowid)

    def get_job(self, job_id: int) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM jobs WHERE id=?", (job_id,)
        ).fetchone()
        return dict(row) if row else None

    def latest_job_for_repo(self, github_id: int) -> dict[str, Any] | None:
        row = self.connection.execute(
            """SELECT * FROM jobs WHERE github_id=?
               ORDER BY id DESC LIMIT 1""",
            (github_id,),
        ).fetchone()
        return dict(row) if row else None

    def set_stage(self, job_id: int, stage: str, *,
                  script: str | None = None,
                  video_path: str | None = None,
                  output_dir: str | None = None,
                  error: str | None = None,
                  error_stage: str | None = None) -> None:
        now = datetime.utcnow().isoformat(timespec="seconds")
        fields, values = ["stage=?", "updated_at=?"], [stage, now]
        if script is not None:
            fields.append("script=?")
            values.append(script)
        if video_path is not None:
            fields.append("video_path=?")
            values.append(video_path)
        if output_dir is not None:
            fields.append("output_dir=?")
            values.append(output_dir)
        if error is not None:
            fields.append("error=?")
            values.append(error)
        if stage == Stage.FAILED:
            fields.append("retry_count=retry_count+1")
        if stage in (Stage.DELIVERED, Stage.FAILED):
            fields.append("completed_at=?")
            values.append(now if stage == Stage.DELIVERED else None)
        values.append(job_id)
        with self.tx() as conn:
            conn.execute(
                f"UPDATE jobs SET {', '.join(fields)} WHERE id=?", values
            )
            if error:
                row = conn.execute(
                    "SELECT error_history FROM jobs WHERE id=?", (job_id,)
                ).fetchone()
                history = json.loads(row["error_history"] or "[]") if row else []
                history.append({
                    "at": now,
                    "stage": error_stage or stage,
                    "error": error,
                })
                conn.execute(
                    "UPDATE jobs SET error_history=? WHERE id=?",
                    (json.dumps(history[-20:]), job_id),
                )

    def reset_for_retry(self, job_id: int) -> str:
        """After FAILED, restore the stage whose handler crashed so a
        forced retry resumes from the last successful milestone."""
        job = self.get_job(job_id)
        if not job:
            return Stage.DISCOVERED
        resume = Stage.DISCOVERED
        try:
            history = json.loads(job.get("error_history") or "[]")
            if history:
                last_stage = history[-1].get("stage") or Stage.DISCOVERED
                if last_stage in Stage.ORDER:
                    resume = last_stage
        except ValueError:
            resume = Stage.DISCOVERED
        self.set_stage(job_id, resume, error="")
        return resume

    def save_script(self, job_id: int, script: str) -> None:
        with self.tx() as conn:
            conn.execute(
                "UPDATE jobs SET script=?, updated_at=? WHERE id=?",
                (script, datetime.utcnow().isoformat(timespec="seconds"), job_id),
            )

    def resumable_jobs(self) -> list[dict[str, Any]]:
        """Jobs in non-terminal stages (crash recovery)."""
        rows = self.connection.execute(
            """SELECT * FROM jobs
               WHERE stage NOT IN (?, ?)
               ORDER BY id ASC""",
            (Stage.DELIVERED, Stage.FAILED),
        ).fetchall()
        return [dict(r) for r in rows]

    def jobs_due_for_retry(self, max_retries: int = 5) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            """SELECT * FROM jobs WHERE stage=? AND retry_count<? ORDER BY id""",
            (Stage.FAILED, max_retries),
        ).fetchall()
        return [dict(r) for r in rows]

    def history(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            """SELECT id, github_id, full_name, stage, slot_date, slot_no,
                      retry_count, created_at, updated_at, error
               FROM jobs ORDER BY id DESC LIMIT ?""",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # daily slots (section 14)
    # ------------------------------------------------------------------
    def ensure_day_slots(self, local_date: str, slot_times: list[str]) -> None:
        """Create the day's slots if missing (idempotent)."""
        now = datetime.utcnow().isoformat(timespec="seconds")
        with self.tx() as conn:
            for i, t in enumerate(slot_times):
                conn.execute(
                    """INSERT OR IGNORE INTO daily_slots
                       (slot_date, slot_no, slot_time, state, updated_at)
                       VALUES (?,?,?,?,?)""",
                    (local_date, i, t, "open", now),
                )

    def reserve_slot(self, local_date: str, slot_no: int, *,
                     job_id: int, github_id: int) -> bool:
        """Atomically reserve an open slot. False if already taken."""
        now = datetime.utcnow().isoformat(timespec="seconds")
        with self.tx() as conn:
            cur = conn.execute(
                """UPDATE daily_slots
                   SET state='reserved', job_id=?, repo_github_id=?,
                       reserved_at=?, updated_at=?
                   WHERE slot_date=? AND slot_no=? AND state='open'""",
                (job_id, github_id, now, now, local_date, slot_no),
            )
            return cur.rowcount == 1

    def set_slot_state(self, local_date: str, slot_no: int, state: str, *,
                       delivered_at: str | None = None) -> None:
        now = datetime.utcnow().isoformat(timespec="seconds")
        with self.tx() as conn:
            if delivered_at is not None:
                conn.execute(
                    """UPDATE daily_slots SET state=?, delivered_at=?, updated_at=?
                       WHERE slot_date=? AND slot_no=?""",
                    (state, delivered_at, now, local_date, slot_no),
                )
            else:
                conn.execute(
                    """UPDATE daily_slots SET state=?, updated_at=?
                       WHERE slot_date=? AND slot_no=?""",
                    (state, now, local_date, slot_no),
                )

    def claim_slot_for_upload(self, local_date: str, slot_no: int) -> bool:
        """Atomically claim a slot's upload right (concurrency guard).

        Exactly one caller can move a deliverable slot into 'uploading'.
        Returns False when another worker already holds the claim or the
        slot is not in a deliverable state.
        """
        now = datetime.utcnow().isoformat(timespec="seconds")
        with self.tx() as conn:
            cur = conn.execute(
                """UPDATE daily_slots
                   SET state='uploading', claimed_at=?, updated_at=?
                   WHERE slot_date=? AND slot_no=?
                     AND state IN ('ready','preparing','reserved')""",
                (now, now, local_date, slot_no),
            )
            if cur.rowcount == 1:
                return True
            # Resume path: previous claim went stale (crashed worker).
            row = conn.execute(
                """SELECT state, claimed_at FROM daily_slots
                   WHERE slot_date=? AND slot_no=?""",
                (local_date, slot_no),
            ).fetchone()
            if row is None or row["state"] != "uploading":
                return False
            claimed = row["claimed_at"] or ""
            # claim is stale when older than 10 minutes
            try:
                claimed_dt = datetime.fromisoformat(claimed)
                fresh = (datetime.utcnow() - claimed_dt).total_seconds() < 600
            except (ValueError, TypeError):
                fresh = False
            if fresh:
                return False
            conn.execute(
                """UPDATE daily_slots SET claimed_at=?, updated_at=?
                   WHERE slot_date=? AND slot_no=? AND state='uploading'""",
                (now, now, local_date, slot_no),
            )
            return True

    def release_slot_claim(self, local_date: str, slot_no: int,
                           state: str) -> None:
        """Release the claim by moving the slot to *state*."""
        self.set_slot_state(local_date, slot_no, state)

    def get_slot(self, local_date: str, slot_no: int) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM daily_slots WHERE slot_date=? AND slot_no=?",
            (local_date, slot_no),
        ).fetchone()
        return dict(row) if row else None

    def slots_for_day(self, local_date: str) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            """SELECT * FROM daily_slots WHERE slot_date=?
               ORDER BY slot_no ASC""",
            (local_date,),
        ).fetchall()
        return [dict(r) for r in rows]

    def reserve_slot_with_repo(self, local_date: str, slot_no: int, *,
                               github_id: int, full_name: str,
                               force: bool = False) -> int | None:
        """Reserve slot + create job + mark repo in one transaction.

        Returns the new job id, or None when the slot was already taken or
        the repository is already processed (duplicate prevention).
        """
        now = datetime.utcnow().isoformat(timespec="seconds")
        with self.tx() as conn:
            slot = conn.execute(
                """SELECT state FROM daily_slots
                   WHERE slot_date=? AND slot_no=?""",
                (local_date, slot_no),
            ).fetchone()
            if slot is None or slot["state"] != "open":
                return None

            repo = conn.execute(
                "SELECT processed FROM repositories WHERE github_id=?",
                (github_id,),
            ).fetchone()
            if repo is None:
                return None
            if repo["processed"] and not force:
                return None

            # One live job per repository at a time (unless forced).
            live = conn.execute(
                """SELECT id FROM jobs WHERE github_id=? AND stage NOT IN (?,?)""",
                (github_id, Stage.DELIVERED, Stage.FAILED),
            ).fetchone()
            if live is not None and not force:
                return None

            cur = conn.execute(
                """INSERT INTO jobs
                   (github_id, full_name, stage, slot_date, slot_no, force,
                    created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (github_id, full_name, Stage.DISCOVERED, local_date, slot_no,
                 1 if force else 0, now, now),
            )
            job_id = int(cur.lastrowid)
            conn.execute(
                """UPDATE daily_slots
                   SET state='reserved', job_id=?, repo_github_id=?,
                       reserved_at=?, updated_at=?
                   WHERE slot_date=? AND slot_no=? AND state='open'""",
                (job_id, github_id, now, now, local_date, slot_no),
            )
            if force:
                conn.execute(
                    "UPDATE repositories SET force_count=force_count+1 "
                    "WHERE github_id=?",
                    (github_id,),
                )
            return job_id

    # ------------------------------------------------------------------
    # daily delivery cap (shared by every code path)
    # ------------------------------------------------------------------
    def confirmed_uploads_today(self, local_date: str) -> int:
        """Videos Telegram confirmed (message id saved) for *local_date*."""
        row = self.connection.execute(
            "SELECT COUNT(*) AS c FROM upload_history WHERE slot_date=?",
            (local_date,),
        ).fetchone()
        return int(row["c"]) if row else 0

    def record_upload(self, job_id: int, local_date: str, slot_no: int,
                      message_id: str) -> bool:
        """Register a confirmed upload. False if already recorded (dedupe)."""
        # Microsecond precision keeps distinct upload moments distinct
        # even when tests (or fast catch-ups) send several in a row.
        now = datetime.utcnow().isoformat(timespec="microseconds")
        with self.tx() as conn:
            cur = conn.execute(
                """INSERT OR IGNORE INTO upload_history
                   (job_id, slot_date, slot_no, video_message_id, uploaded_at)
                   VALUES (?,?,?,?,?)""",
                (job_id, local_date, slot_no, message_id, now),
            )
            return cur.rowcount == 1

    def upload_times_today(self, local_date: str) -> list[str]:
        rows = self.connection.execute(
            """SELECT uploaded_at FROM upload_history
               WHERE slot_date=? ORDER BY uploaded_at""",
            (local_date,),
        ).fetchall()
        return [r["uploaded_at"] for r in rows]

    # ------------------------------------------------------------------
    # per-message delivery tracking (section 11)
    # ------------------------------------------------------------------
    def get_delivery(self, job_id: int, kind: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM deliveries WHERE job_id=? AND message_kind=?",
            (job_id, kind),
        ).fetchone()
        return dict(row) if row else None

    def upsert_delivery(self, job_id: int, kind: str, state: str, *,
                        message_id: str = "", error: str = "") -> None:
        now = datetime.utcnow().isoformat(timespec="seconds")
        with self.tx() as conn:
            conn.execute(
                """INSERT INTO deliveries
                   (job_id, message_kind, state, telegram_message_id,
                    attempts, last_error, updated_at)
                   VALUES (?,?,?,?,1,?,?)
                   ON CONFLICT(job_id, message_kind) DO UPDATE SET
                     state=excluded.state,
                     telegram_message_id=CASE
                        WHEN excluded.telegram_message_id != ''
                        THEN excluded.telegram_message_id
                        ELSE deliveries.telegram_message_id END,
                     attempts=deliveries.attempts + 1,
                     last_error=excluded.last_error,
                     updated_at=excluded.updated_at""",
                (job_id, kind, state, message_id, error, now),
            )

    def deliveries_for_job(self, job_id: int) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            "SELECT * FROM deliveries WHERE job_id=? ORDER BY message_kind",
            (job_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def pending_deliveries(self) -> list[dict[str, Any]]:
        """Deliveries that are failed/uncertain/pending — for retry-failed."""
        rows = self.connection.execute(
            """SELECT d.*, j.full_name, j.video_path, j.output_dir
               FROM deliveries d JOIN jobs j ON j.id = d.job_id
               WHERE d.state IN ('pending','failed','uncertain')
               ORDER BY d.job_id, d.message_kind"""
        ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # stats / status
    # ------------------------------------------------------------------
    def daily_summary(self, local_date: str) -> dict[str, Any]:
        slots = self.slots_for_day(local_date)
        confirmed = self.confirmed_uploads_today(local_date)
        return {
            "date": local_date,
            "confirmed": confirmed,
            "slots": [
                {
                    "slot_no": s["slot_no"],
                    "slot_time": s["slot_time"],
                    "state": s["state"],
                    "job_id": s["job_id"],
                    "job_stage": (job or {}).get("stage"),
                    "full_name": (job or {}).get("full_name") or "",
                }
                for s in slots
                for job in [self.get_job(s["job_id"])
                            if s["job_id"] else None]
            ],
        }

    def close_missed_slots(self, local_date: str) -> int:
        """Close slots from *local_date* that were never delivered (missed)."""
        now = datetime.utcnow().isoformat(timespec="seconds")
        with self.tx() as conn:
            cur = conn.execute(
                """UPDATE daily_slots SET state='missed', updated_at=?
                   WHERE slot_date=? AND state NOT IN
                         ('delivered','missed','blocked')""",
                (now, local_date),
            )
            return cur.rowcount

    def blocked_slots(self, local_date: str) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            "SELECT * FROM daily_slots WHERE slot_date=? AND state='blocked'",
            (local_date,),
        ).fetchall()
        return [dict(r) for r in rows]

    def all_jobs(self) -> list[dict[str, Any]]:
        rows = self.connection.execute("SELECT * FROM jobs ORDER BY id").fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ #
    # meta key/value (digest claims, one-shot flags — v2.5.0)
    # ------------------------------------------------------------------ #
    def meta_get(self, key: str) -> str | None:
        row = self.connection.execute(
            "SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def meta_set(self, key: str, value: str) -> None:
        with self.tx() as conn:
            conn.execute(
                """INSERT INTO meta(key, value) VALUES(?,?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                (key, value),
            )

    # ------------------------------------------------------------------ #
    # stats (shortforge stats — v2.4.0)
    # ------------------------------------------------------------------ #
    def stats(self, since: str | None = None, *,
              daily_cap: int = 3) -> dict[str, Any]:
        """Aggregate lifetime metrics for ``shortforge stats``.

        *since* is an ISO date/datetime lower bound; all timestamps in
        this schema are ISO strings, so lexicographic comparison is
        valid. ``since=None`` aggregates everything. *daily_cap* is the
        configured DAILY_VIDEO_LIMIT (used for full-cap day counts).
        """
        conn = self.connection

        def one(sql: str, params: tuple = ()) -> tuple:
            return tuple(conn.execute(sql, params).fetchone() or ())

        def many(sql: str, params: tuple = ()) -> list[tuple]:
            return [tuple(r) for r in conn.execute(sql, params).fetchall()]

        where = " WHERE discovered_at >= ?" if since else ""
        params: tuple = (since,) if since else ()
        repos_total, processed, stars_now = (
            one("SELECT COUNT(*), COALESCE(SUM(processed),0), "
                "COALESCE(SUM(stars),0) FROM repositories" + where,
                params)
            or (0, 0, 0)
        )

        # star history: observations + per-repo growth (first → last)
        star_rows = many(
            "SELECT github_id, observed_at, stars FROM star_history"
            + (" WHERE observed_at >= ?" if since else "")
            + " ORDER BY github_id, observed_at",
            params,
        )
        first_seen: dict[int, int] = {}
        last_seen: dict[int, int] = {}
        for gid, _obs, stars in star_rows:
            first_seen.setdefault(gid, stars)
            last_seen[gid] = stars
        star_growth = sum(last_seen[g] - first_seen[g] for g in last_seen)

        # jobs
        stage_rows = many(
            "SELECT stage, COUNT(*) FROM jobs"
            + (" WHERE created_at >= ?" if since else "")
            + " GROUP BY stage",
            params,
        )
        by_stage = {stage: n for stage, n in stage_rows}
        jobs_total = sum(by_stage.values())
        delivered = by_stage.get("DELIVERED", 0)
        failed = by_stage.get("FAILED", 0)
        in_progress = sum(n for stage, n in by_stage.items()
                          if stage not in ("DELIVERED", "FAILED"))
        decided = delivered + failed
        success_rate = round(100.0 * delivered / decided, 1) \
            if decided else None

        # slots / cap usage
        slot_rows = many(
            "SELECT state, COUNT(*) FROM daily_slots"
            + (" WHERE slot_date >= ?" if since else "")
            + " GROUP BY state",
            params,
        )
        slots_by_state = {state: n for state, n in slot_rows}
        cap_days = one(
            "SELECT COUNT(*) FROM (SELECT slot_date FROM daily_slots"
            " WHERE state = 'delivered'"
            + (" AND slot_date >= ?" if since else "")
            + " GROUP BY slot_date HAVING COUNT(*) >= ?)",
            (*params, daily_cap),
        )[0] or 0
        active_days = one(
            "SELECT COUNT(DISTINCT slot_date) FROM daily_slots"
            " WHERE state = 'delivered'"
            + (" AND slot_date >= ?" if since else ""),
            params,
        )[0] or 0

        # confirmed uploads
        up_total, up_first, up_last = (
            one("SELECT COUNT(*), MIN(uploaded_at), MAX(uploaded_at) "
                "FROM upload_history"
                + (" WHERE uploaded_at >= ?" if since else ""),
                params)
            or (0, None, None)
        )

        # telegram deliveries (sent only)
        kind_rows = many(
            "SELECT message_kind, COUNT(*) FROM deliveries"
            " WHERE state = 'sent'"
            + (" AND updated_at >= ?" if since else "")
            + " GROUP BY message_kind",
            params,
        )
        sent_by_kind = {kind: n for kind, n in kind_rows}

        return {
            "since": since or "all-time",
            "repositories": {
                "discovered": repos_total or 0,
                "processed": processed or 0,
                "current_stars": stars_now or 0,
                "star_observations": len(star_rows),
                "star_growth": star_growth,
            },
            "jobs": {
                "total": jobs_total,
                "delivered": delivered,
                "failed": failed,
                "in_progress": in_progress,
                "by_stage": by_stage,
                "success_rate_pct": success_rate,
            },
            "slots": {
                "delivered": slots_by_state.get("delivered", 0),
                "missed": slots_by_state.get("missed", 0),
                "blocked": slots_by_state.get("blocked", 0),
                "other": sum(n for state, n in slots_by_state.items()
                             if state not in
                             ("delivered", "missed", "blocked")),
                "full_cap_days": cap_days,
                "active_days": active_days,
            },
            "uploads": {
                "confirmed": up_total or 0,
                "first": up_first,
                "last": up_last,
            },
            "telegram": {
                "sent_total": sum(sent_by_kind.values()),
                "sent_by_kind": sent_by_kind,
            },
        }


def local_date_for(cfg_tz, when: datetime | None = None) -> str:
    """Local calendar date string for the configured timezone."""
    from datetime import timezone as tz_mod

    if when is None:
        when = datetime.now(cfg_tz)
    elif when.tzinfo is None:
        when = when.replace(tzinfo=tz_mod.utc).astimezone(cfg_tz)
    else:
        when = when.astimezone(cfg_tz)
    return when.strftime("%Y-%m-%d")
