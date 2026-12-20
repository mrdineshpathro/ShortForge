"""Scheduler runner (section 14): three Shorts per Asia/Kolkata day.

Behaviour:
  * preparation starts PREPARE_MINUTES_BEFORE each slot;
  * one video delivered per upload time, sequentially;
  * shared daily cap across scheduled, manual, legacy --send, retries
    and resends — no force flag bypasses it;
  * slot + repository reserved atomically; restarts resume the same job;
  * on boot: catch up missed slots for TODAY in order, one at a time;
    close yesterday's unfilled slots as missed; never backlog;
  * after the daily limit, stop new video work until the next local day
    (metadata retries stay active);
  * uncertain video uploads block their slot until reconciled.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Callable

from ..config import Config
from ..db import Database, local_date_for
from ..models import Stage
from .slots import SlotManager

log = logging.getLogger("shortforge.scheduler")

ProgressFn = Callable[[str], None]


class DailyLimitReached(RuntimeError):
    """No more video work allowed today."""


class SlotBlocked(RuntimeError):
    """Slot has an uncertain upload awaiting reconciliation."""


class SchedulerRunner:
    def __init__(self, cfg: Config, db: Database, clock, *,
                 pipeline_factory=None, delivery_factory=None,
                 discovery_factory=None,
                 progress: ProgressFn | None = None):
        self.cfg = cfg
        self.db = db
        self.clock = clock
        self.slots = SlotManager(cfg, db, clock)
        self.progress = progress or (lambda m: None)
        self._pipeline_factory = pipeline_factory
        self._delivery_factory = delivery_factory
        self._discovery_factory = discovery_factory

    # ------------------------------------------------------------------
    # factories (injectable for tests)
    # ------------------------------------------------------------------
    def _pipeline(self):
        if self._pipeline_factory:
            return self._pipeline_factory()
        from ..pipeline import Pipeline
        return Pipeline(self.cfg, self.db, progress=self.progress)

    def _delivery(self):
        if self._delivery_factory:
            return self._delivery_factory()
        from ..delivery.telegram import DeliveryManager, TelegramClient
        return DeliveryManager(self.cfg, self.db, TelegramClient(self.cfg))

    # ------------------------------------------------------------------
    def tick(self, *, prepare: bool = True, deliver: bool = True,
             max_preparations: int = 1, max_deliveries: int = 3) -> dict:
        """One scheduler pass. Returns an activity summary.

        One-at-a-time processing keeps the 8 GB machine sane; callers
        loop until the summary shows nothing left to do.
        """
        summary = {
            "date": self.slots.local_date,
            "prepared": 0,
            "delivered": 0,
            "missed_closed": 0,
            "blocked": 0,
            "errors": [],
        }

        # 0. Recovery housekeeping (never sends anything).
        self.slots.ensure_today()
        summary["missed_closed"] += self._recover_stuck_slots()
        summary["blocked"] = len(self.db.blocked_slots(self.slots.local_date))

        # 1. Catch-up + due deliveries (in slot order, one at a time).
        if deliver:
            for slot in self.slots.slots_due_for_delivery():
                if summary["delivered"] >= max_deliveries:
                    break
                try:
                    self._deliver_slot(slot)
                    summary["delivered"] += 1
                except DailyLimitReached as exc:
                    summary["errors"].append(str(exc))
                    break
                except SlotBlocked as exc:
                    summary["errors"].append(str(exc))
                    continue
                except Exception as exc:  # noqa: BLE001
                    summary["errors"].append(f"slot {slot['slot_no']}: {exc}")
                    log.error("Delivery failed for slot %s: %s",
                              slot["slot_no"], exc)

        # 2. Preparation for upcoming slots (sequential).
        if prepare and self.slots.can_prepare_more():
            for slot in self.slots.slots_needing_preparation():
                if summary["prepared"] >= max_preparations:
                    break
                if not self.slots.can_prepare_more():
                    break
                try:
                    self._prepare_slot(slot)
                    summary["prepared"] += 1
                except Exception as exc:  # noqa: BLE001
                    summary["errors"].append(
                        f"prepare slot {slot['slot_no']}: {exc}"
                    )
                    log.error("Preparation failed for slot %s: %s",
                              slot["slot_no"], exc)

        return summary

    # ------------------------------------------------------------------
    def _prepare_slot(self, slot: dict) -> int:
        """Discover, reserve and generate the video for an open slot."""
        local_date = slot["slot_date"]
        slot_no = int(slot["slot_no"])
        today = self.slots.local_date
        if local_date != today:
            # Date rolled over while we worked — never prepare stale slots.
            self.db.set_slot_state(local_date, slot_no, "missed")
            raise RuntimeError(f"Slot date {local_date} is no longer today")

        if not self.slots.can_prepare_more():
            raise DailyLimitReached(
                f"Daily limit {self.cfg.daily_video_limit} already reached"
            )

        candidate = self._select_candidate()
        if candidate is None:
            raise RuntimeError("No eligible repository found for this slot")

        job_id = self.slots.reserve(
            slot_no, candidate.github_id, candidate.full_name
        )
        if job_id is None:
            raise RuntimeError("Slot reservation lost a race (already taken)")

        self.progress(
            f"Slot {local_date} #{slot_no}: preparing "
            f"{candidate.full_name} (score={candidate.score})"
        )
        self.db.set_slot_state(local_date, slot_no, "preparing")

        try:
            pipeline = self._pipeline()
            # Analysis must be available for candidate scoring side-effects;
            # run_job executes through READY (upload happens when due).
            result_job = pipeline.run_job(job_id)
        except Exception:
            # One immediate retry: a transient blip (network, Ollama
            # restart) must not burn the slot. A persistent failure
            # leaves the slot `preparing` with a FAILED job, which
            # _recover_stuck_slots() re-arms for the due-delivery
            # resume and closes as missed once the delivery time
            # passes — never a limbo state.
            result_job = self._pipeline().run_job(job_id, force=True)

        # Re-check the date & quota right before marking ready.
        if self.slots.local_date != local_date:
            self.db.set_slot_state(local_date, slot_no, "missed")
            raise RuntimeError("Local date changed during preparation")
        self.db.set_slot_state(local_date, slot_no, "ready")
        return int(result_job["id"])

    # ------------------------------------------------------------------ #
    def _recover_stuck_slots(self) -> int:
        """Heal, arm or close today's slots left non-terminal by a dead
        worker.

        A crashed prepare or a killed scheduler leaves `reserved`/
        `preparing` rows behind: they never deliver, never close, and
        are invisible to the shortfall report. The scheduler is
        single-instance, so anything non-terminal here is orphaned:

        * job DELIVERED / READY   -> mirror the state onto the slot;
        * job FAILED before due   -> re-arm it (reset_for_retry) so the
          due-delivery path resumes it — a single flip, no retry loop;
        * job FAILED at/after due -> close as missed (terminal, shows
          up in the shortfall report);
        * job missing             -> close as missed;
        * job UPLOADING           -> untouched (uncertain upload: only
          `shortforge resend` may reconcile it);
        * job mid-pipeline        -> untouched: the due-delivery path
          finishes preparation when the slot comes due (never start a
          second worker for an in-flight job).

        Returns the number of slots closed as missed.
        """
        missed = 0
        healed = 0
        today = self.slots.local_date
        now = self.clock.now()
        for slot in self.db.slots_for_day(today):
            if slot["state"] not in ("reserved", "preparing"):
                continue
            slot_no = int(slot["slot_no"])
            job_id = slot.get("job_id")
            job = self.db.get_job(int(job_id)) if job_id else None
            due = self.slots.slot_datetime(today, slot_no)
            if job is None:
                self.db.set_slot_state(today, slot_no, "missed")
                healed += 1
                missed += 1
                continue
            stage = job["stage"]
            if stage == Stage.DELIVERED:
                self.db.set_slot_state(today, slot_no, "delivered")
                healed += 1
            elif stage == Stage.READY:
                self.db.set_slot_state(today, slot_no, "ready")
                healed += 1
            elif stage == Stage.FAILED:
                if now >= due:
                    self.db.set_slot_state(today, slot_no, "missed")
                    healed += 1
                    missed += 1
                    log.warning("Slot %s #%s closed as missed "
                                "(prepare failed).", today, slot_no)
                else:
                    # Arm once: following ticks see an active stage and
                    # leave it for the due-delivery resume.
                    self.db.reset_for_retry(int(job_id))
                    log.info("Slot %s #%s: failed prepare armed for "
                             "the due-delivery resume.",
                             today, slot_no)
            # UPLOADING (uncertain) and mid-pipeline stages: leave alone.
        if healed:
            log.info("Recovered %d stuck slot(s) for %s "
                     "(%d closed as missed).", healed, today, missed)
        return missed

    def _deliver_slot(self, slot: dict) -> None:
        """Upload the prepared video for a due slot (cap checked first)."""
        local_date = slot["slot_date"]
        slot_no = int(slot["slot_no"])
        today = self.slots.local_date

        # Recheck local date and remaining quota before EVERY send.
        if local_date != today:
            raise RuntimeError(
                f"Slot belongs to {local_date}, not today ({today})"
            )

        job_id = slot.get("job_id")
        if not job_id:
            # Due but never prepared (downtime): close as missed for this
            # pass — preparation of missed morning slots is allowed only
            # while the slot time has not been long past; we instead let
            # the catch-up prepare+deliver path handle it via _catch_up.
            raise RuntimeError("Due slot has no job — run catch-up")

        confirmed = self.db.confirmed_uploads_today(local_date)
        if confirmed >= self.cfg.daily_video_limit:
            raise DailyLimitReached(
                f"Daily limit {self.cfg.daily_video_limit} reached "
                f"({confirmed} confirmed)"
            )

        job = self.db.get_job(int(job_id))
        if job is None:
            raise RuntimeError(f"Job {job_id} missing for slot")

        if job["stage"] == Stage.DELIVERED:
            # Already delivered (restart safety) — ensure slot reflects it.
            self.db.set_slot_state(local_date, slot_no, "delivered")
            return

        # Atomic claim: exactly one worker may upload this slot.
        if not self.db.claim_slot_for_upload(local_date, slot_no):
            current = self.db.get_slot(local_date, slot_no)
            if current and current["state"] == "delivered":
                return
            log.info("Slot %s #%s upload already claimed elsewhere — "
                     "skipping.", local_date, slot_no)
            return

        if job["stage"] != Stage.READY and job["stage"] != Stage.UPLOADING:
            # Preparation incomplete when the slot came due (slow render).
            # Finish it now, then deliver — still the same slot & cap.
            self.progress(
                f"Slot {local_date} #{slot_no} due but job is "
                f"{job['stage']} — finishing preparation first"
            )
            pipeline = self._pipeline()
            job = pipeline.run_job(int(job_id))
            if job["stage"] == Stage.DELIVERED:
                self.db.set_slot_state(local_date, slot_no, "delivered")
                return

        self.db.set_stage(int(job_id), Stage.UPLOADING)

        # Final quota recheck inside the upload window.
        if self.db.confirmed_uploads_today(local_date) \
                >= self.cfg.daily_video_limit:
            self.db.set_slot_state(local_date, slot_no, "ready")
            raise DailyLimitReached("Daily limit reached before upload")

        delivery = self._delivery()
        job = dict(job)
        job["slot_date"] = local_date
        job["slot_no"] = slot_no
        try:
            delivery.deliver(job, progress=self.progress)
        except Exception:
            # DeliveryManager already persisted per-message state and
            # blocked the slot for uncertain video uploads.
            current = self.db.get_slot(local_date, slot_no)
            if current and current["state"] == "blocked":
                raise SlotBlocked(
                    f"Slot {local_date} #{slot_no} blocked: uncertain "
                    "upload — reconcile with `shortforge resend`"
                )
            self.db.set_slot_state(local_date, slot_no, "ready")
            raise

        # Only reached when the video message is confirmed 'sent'.
        self.db.set_stage(int(job_id), Stage.DELIVERED)
        self.db.set_slot_state(local_date, slot_no, "delivered")
        self.progress(f"Slot {local_date} #{slot_no} delivered ✓")

    # ------------------------------------------------------------------
    def catch_up(self) -> dict:
        """Boot-time recovery: process today's slots in order, one at a
        time. Yesterday's unfilled slots were already closed as missed by
        ensure_today(); backlog is NEVER sent on the next day."""
        summary = {"processed": 0, "errors": []}
        self.slots.ensure_today()
        self._recover_stuck_slots()
        today = self.slots.local_date
        now = self.clock.now()

        for slot in self.db.slots_for_day(today):
            slot_no = int(slot["slot_no"])
            due = self.slots.slot_datetime(today, slot_no)
            if now < due:
                continue
            if slot["state"] in ("delivered", "missed", "blocked"):
                continue
            try:
                if slot["state"] == "open":
                    # Missed the prepare window (downtime) — prepare now,
                    # deliver immediately as catch-up for today only.
                    if not self.slots.can_prepare_more():
                        continue
                    self._prepare_slot(slot)
                    slot = self.db.get_slot(today, slot_no) or slot
                if slot["state"] in ("ready", "preparing", "reserved",
                                     "uploading"):
                    self._deliver_slot(slot)
                    summary["processed"] += 1
            except DailyLimitReached:
                break
            except SlotBlocked as exc:
                summary["errors"].append(str(exc))
                continue
            except Exception as exc:  # noqa: BLE001
                summary["errors"].append(f"slot {slot_no}: {exc}")
                log.error("Catch-up failed for slot %s: %s", slot_no, exc)
        return summary

    # ------------------------------------------------------------------
    def _select_candidate(self):
        """Pick the highest-quality eligible repository for a slot."""
        from ..github.discovery import RepositoryDiscovery
        from ..github.ranking import rank_candidates

        if self._discovery_factory:
            candidate = self._discovery_factory()
            if candidate is not None:
                # Persist so slot reservation finds the repository row
                # and star history accrues for future ranking.
                self.db.upsert_repository(
                    candidate.to_dict(),
                    discovered_at=self.clock.now().isoformat(
                        timespec="seconds"),
                )
            return candidate

        from ..github.client import GitHubClient
        client = GitHubClient(self.cfg)
        discovery = RepositoryDiscovery(
            self.cfg, client,
            is_processed=lambda gid: self.db.is_processed(gid),
        )
        result = discovery.discover()
        if result.is_empty:
            # Retry with the expanded age window explicitly.
            result = discovery.discover()
        if result.is_empty:
            return None
        discovery.discover_with_readme(result, check_top=6)
        # Record every observation (star history powers real growth).
        stamp = self.clock.now().isoformat(timespec="seconds")
        for cand in result.candidates:
            self.db.upsert_repository(cand.to_dict(), discovered_at=stamp)
        ranked = rank_candidates(
            result.candidates,
            growth_lookup=self.db.star_growth,
        )
        return ranked[0] if ranked else None

    # ------------------------------------------------------------------
    def run_forever(self, *, tick_interval: float = 30.0,
                    max_iterations: int | None = None) -> None:
        """Persistent scheduler loop with crash recovery."""
        self.progress("Scheduler started "
                      f"(limit={self.cfg.daily_video_limit}/day, "
                      f"slots={','.join(self.cfg.upload_times)})")
        self.catch_up()
        iterations = 0
        while max_iterations is None or iterations < max_iterations:
            iterations += 1
            try:
                summary = self.tick()
                if summary["prepared"] or summary["delivered"]:
                    self.progress(
                        f"Tick: prepared={summary['prepared']} "
                        f"delivered={summary['delivered']}"
                    )
            except Exception as exc:  # noqa: BLE001 - keep the loop alive
                log.error("Scheduler tick failed: %s", exc)
            # Weekly digest (opt-in WEEKLY_DIGEST=on; no-op otherwise)
            try:
                from ..digest import send_weekly_digest
                send_weekly_digest(self.cfg, self.db)
            except Exception as exc:  # noqa: BLE001
                log.warning("Weekly digest check failed: %s", exc)
            # Sleep until the next interesting moment (or interval).
            self.clock.sleep(self._seconds_to_next_event())

    def _seconds_to_next_event(self) -> float:
        now = self.clock.now()
        candidates: list[datetime] = []
        today = self.slots.local_date
        for i in range(len(self.cfg.upload_times)):
            candidates.append(self.slots.prepare_datetime(today, i))
            candidates.append(self.slots.slot_datetime(today, i))
        # Midnight rollover: ensure_today() must run on the new date.
        from datetime import time as dtime
        midnight = datetime.combine(
            (now + timedelta(days=1)).date(), dtime.min, tzinfo=now.tzinfo
        )
        candidates.append(midnight)
        future = [c for c in candidates if c > now]
        if not future:
            return 30.0
        delta = (min(future) - now).total_seconds()
        # wake at least every 60s so retries/caps are re-evaluated
        return max(min(delta, 60.0), 1.0)
