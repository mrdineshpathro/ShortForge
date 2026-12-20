"""Weekly Telegram digest — opt-in (``WEEKLY_DIGEST=on``).

Hard rules, mirroring the delivery discipline:
  * off by default — never sends unless explicitly enabled;
  * at most **one** send per ISO week: the meta key is claimed
    *before* the network call, so a lost response can never turn
    into a double send, and a missed week is never backfilled;
  * failures never crash the scheduler loop.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any, Callable

log = logging.getLogger("shortforge.digest")


def week_key(when: datetime | None = None) -> str:
    """ISO-week identifier, e.g. ``2026-W51``."""
    iso = (when or datetime.now()).isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def build_digest_text(stats: dict[str, Any], *, days: int = 7) -> str:
    """Compact plain-text summary of a ``Database.stats()`` payload."""
    r = stats["repositories"]
    j = stats["jobs"]
    s = stats["slots"]
    u = stats["uploads"]
    t = stats["telegram"]
    window = f"last {days} days" if days else "all time"
    rate = (f"{j['success_rate_pct']}%"
            if j["success_rate_pct"] is not None else "n/a")
    return "\n".join([
        f"📊 ShortForge digest ({window})",
        f"🎬 Videos delivered: {j['delivered']}  (success rate {rate})",
        f"📦 Slots: {s['delivered']} delivered · {s['missed']} missed"
        f" · {s['blocked']} blocked",
        f"⭐ Star growth: +{r['star_growth']}"
        f"  (total now {r['current_stars']})",
        f"📤 Confirmed uploads: {u['confirmed']}",
        f"🤖 Telegram messages sent: {t['sent_total']}",
    ])


def send_weekly_digest(cfg, db, *,
                       send: Callable[[str], Any] | None = None,
                       when: datetime | None = None) -> bool:
    """Send the weekly digest at most once per ISO week.

    Returns True only when a send was attempted *and* succeeded.
    *send* is injectable for tests; default = TelegramClient.send_text.
    """
    if not cfg.weekly_digest:
        return False

    key = "digest:" + week_key(when)
    if db.meta_get(key):
        return False  # already sent (or claimed) this ISO week

    since = (datetime.now() - timedelta(days=7)).isoformat(
        timespec="seconds")
    stats = db.stats(since=since, daily_cap=cfg.daily_video_limit)
    text = build_digest_text(stats, days=7)

    # Claim BEFORE the network call: uncertain outcomes must never
    # retry into a duplicate (same rule as video delivery).
    db.meta_set(key, datetime.utcnow().isoformat(timespec="seconds"))

    if send is None:
        from .delivery.telegram import TelegramClient
        send = TelegramClient(cfg).send_text
    try:
        send(text)
    except Exception as exc:  # noqa: BLE001 - digest must not kill loops
        log.warning("Weekly digest failed (already claimed): %s", exc)
        return False
    log.info("Weekly digest sent (%s).", key)
    return True
