"""Daily slot management (section 14).

Three persistent SQLite slots per Asia/Kolkata calendar day, keyed by
(local date, slot number). Reservation of slot + repository id happens
atomically so restarts and concurrent triggers never double-book.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from ..config import Config
from ..db import Database, local_date_for
from ..models import Stage

log = logging.getLogger("shortforge.slots")


class SlotManager:
    def __init__(self, cfg: Config, db: Database, clock):
        self.cfg = cfg
        self.db = db
        self.clock = clock

    # ------------------------------------------------------------------
    @property
    def local_date(self) -> str:
        return local_date_for(self.cfg.tz, self.clock.now())

    def slot_datetime(self, local_date: str, slot_no: int) -> datetime:
        hh, mm = (int(x) for x in self.cfg.upload_times[slot_no].split(":"))
        y, m, d = (int(x) for x in local_date.split("-"))
        from datetime import timezone as tz_mod
        naive = datetime(y, m, d, hh, mm)
        return naive.replace(tzinfo=self.cfg.tz)

    def prepare_datetime(self, local_date: str, slot_no: int) -> datetime:
        return self.slot_datetime(local_date, slot_no) - timedelta(
            minutes=self.cfg.prepare_minutes_before
        )

    # ------------------------------------------------------------------
    def ensure_today(self) -> None:
        """Create today's slots; close yesterday's unfilled slots as missed."""
        today = self.local_date
        self.db.ensure_day_slots(today, list(self.cfg.upload_times))

        # Close any earlier dates that were never delivered.
        yesterday = (
            self.clock.now() - timedelta(days=1)
        ).strftime("%Y-%m-%d")
        # Also sweep any older open/reserved rows (downtime recovery).
        rows = self.db.connection.execute(
            """SELECT DISTINCT slot_date FROM daily_slots
               WHERE state NOT IN ('delivered','missed','blocked')
                 AND slot_date < ?""",
            (today,),
        ).fetchall()
        for row in rows:
            closed = self.db.close_missed_slots(row["slot_date"])
            if closed:
                log.info("Closed %d unfilled slot(s) from %s as missed.",
                         closed, row["slot_date"])

    # ------------------------------------------------------------------
    def slots_needing_preparation(self) -> list[dict]:
        """Today's open slots whose prepare time has arrived and whose
        daily cap still allows new video work."""
        today = self.local_date
        self.db.ensure_day_slots(today, list(self.cfg.upload_times))
        if self.db.confirmed_uploads_today(today) >= self.cfg.daily_video_limit:
            return []
        out = []
        now = self.clock.now()
        for slot in self.db.slots_for_day(today):
            if slot["state"] != "open":
                continue
            if now >= self.prepare_datetime(today, int(slot["slot_no"])):
                out.append(slot)
        return out

    def slots_due_for_delivery(self) -> list[dict]:
        """Today's reserved/ready/uploading slots whose send time arrived
        and that are not blocked/missed/delivered."""
        today = self.local_date
        now = self.clock.now()
        out = []
        for slot in self.db.slots_for_day(today):
            if slot["state"] not in ("ready", "preparing", "reserved",
                                     "uploading"):
                continue
            if now >= self.slot_datetime(today, int(slot["slot_no"])):
                out.append(slot)
        return out

    def next_delivery_time(self) -> datetime | None:
        today = self.local_date
        now = self.clock.now()
        future = [
            self.slot_datetime(today, i)
            for i in range(len(self.cfg.upload_times))
            if self.slot_datetime(today, i) > now
        ]
        return min(future) if future else None

    # ------------------------------------------------------------------
    def can_prepare_more(self) -> bool:
        today = self.local_date
        return (self.db.confirmed_uploads_today(today)
                < self.cfg.daily_video_limit)

    def reserve(self, slot_no: int, github_id: int, full_name: str,
                *, force: bool = False) -> int | None:
        """Atomically reserve slot + repo (creates the job)."""
        today = self.local_date
        job_id = self.db.reserve_slot_with_repo(
            today, slot_no, github_id=github_id,
            full_name=full_name, force=force,
        )
        if job_id is None:
            log.info("Slot %s/%d could not be reserved (taken or duplicate).",
                     today, slot_no)
        return job_id
