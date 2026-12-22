"""APScheduler wiring + the watch run itself."""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger

from . import config
from . import db as dbmod
from .ebay_client import _desc_hidden, get_client

log = logging.getLogger("scheduler")

scheduler = BackgroundScheduler(timezone=timezone.utc, job_defaults={"coalesce": True, "max_instances": 1})
_lock = threading.Lock()


def parse_duration_ends(duration: str, created_at: Optional[str]) -> Optional[str]:
    """Return the UTC ISO datetime at which the watch expires, or None for 'always'."""
    if duration == "always":
        return None
    base = (
        datetime.fromisoformat(created_at.replace("Z", "+00:00")) if created_at else datetime.now(timezone.utc)
    )
    days = {"day": 1, "week": 7, "month": 30}.get(duration)
    if days is None:
        return None
    return (base + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def watch_schedule(w: Dict[str, Any]) -> Dict[str, Any]:
    """Return the stored schedule, with defaults applied."""
    s = dict(w.get("schedule") or {})
    s.setdefault("frequency", "hourly")
    if s["frequency"] in ("hourly", "custom"):
        s.setdefault("interval_minutes", config.DEFAULT_INTERVAL_MINUTES)
    else:
        s.setdefault("hour", 9)
        s.setdefault("minute", 0)
        if s["frequency"] == "weekly":
            s.setdefault("day_of_week", "mon")
    return s


def _is_expired(w: Dict[str, Any]) -> bool:
    """A watch is expired when it is *active* AND its duration has ended.

    Do NOT treat paused/excluded watches as expired: a paused watch's items
    must stay usable (and restorable) while it is paused, so the expiry
    transition must not be applied to it."""
    if w.get("status") != "active":
        return False
    ends = w.get("duration_ends")
    if ends:
        try:
            return datetime.now(timezone.utc) >= datetime.fromisoformat(ends.replace("Z", "+00:00"))
        except ValueError:
            pass
    return False


# ==================================================================== run
def run_watch(watch_id: str, manual: bool = False, dry_run: bool = False) -> Dict[str, Any]:
    """Execute one search for a watch. Returns a summary dict."""
    db = dbmod.get_db()
    w = db.get_watch(watch_id)
    if w is None:
        return {"error": "watch not found"}
    summary = {
        "watch_id": watch_id,
        "started_at": db.now_iso(),
        "new": 0,
        "resurfaced": 0,
        "updated": 0,
        "skipped": 0,
        "total_seen": 0,
        "status": "done",
        "error": None,
    }

    # Expired watches: mark visible items expired (duration ended), stop scheduling.
    if _is_expired(w):
        for it in db.list_items(watch_id=watch_id, status="active"):
            db.expire_item(it["item_id"], db.now_iso())
        db.update_watch(watch_id, {"status": "expired"})
        unschedule_watch(watch_id)
        summary["status"] = "expired"
        return summary

    run_id = None
    if not dry_run:
        run_id = db.start_run(watch_id, summary["started_at"])

    try:
        items = get_client().search_watch(w, hidden_keywords=[], dry_run=dry_run)
        summary["total_seen"] = len(items)
        hidden_kws = w.get("hidden_keywords") or []

        # Opt-in description matching (issue #5): the Browse search response has
        # no description, so each checked item needs one extra per-item detail
        # call. Capped per run (DESC_CHECK_MAX) to stay within rate limits; items
        # beyond the cap are title-checked only this run. A dry run never pays
        # for these extra calls.
        desc_flags: Dict[str, bool] = {}
        if not dry_run and hidden_kws and w.get("match_description") and config.DESC_CHECK_MAX > 0:
            cap = config.DESC_CHECK_MAX
            if len(items) > cap:
                summary["desc_check_capped"] = True
                summary["desc_check_skipped"] = len(items) - cap
                log.info(
                    "watch %s: description check capped at %d of %d items",
                    watch_id, cap, len(items),
                )
            checked = 0
            client = get_client()
            for it in items:
                if checked >= cap:
                    break
                # Pass the market the item was found in (issue #10) so the
                # per-item detail call hits the correct marketplace header;
                # single-market watches fall back to the watch's region.
                desc = client.get_description(w, it.get("browse_item_id"), market=it.get("item_market"))
                desc_flags[it["item_id"]] = bool(desc and _desc_hidden(desc, hidden_kws))
                checked += 1
                if config.DESC_CHECK_DELAY > 0:
                    time.sleep(config.DESC_CHECK_DELAY)
            summary["desc_checked"] = checked

        found_new: list[str] = []
        found_resurfaced: list[str] = []
        for it in items:
            result = db.upsert_item(
                watch_id, it, hidden_keywords=hidden_kws, desc_hidden=desc_flags.get(it["item_id"], False),
            )
            summary[result] = summary.get(result, 0) + 1
            if result == "new":
                found_new.append(it["item_id"])
            elif result == "resurfaced":
                found_resurfaced.append(it["item_id"])
        # Remember exactly which items this run found (for per-run CSV export).
        if run_id is not None:
            db.record_run_items(run_id, found_new, "new")
            db.record_run_items(run_id, found_resurfaced, "resurfaced")
        if not dry_run:
            db.update_watch(watch_id, {"last_run_at": summary["started_at"]})
        summary["hidden_keywords"] = hidden_kws
    except Exception as e:  # noqa: BLE001
        log.exception("watch %s run failed", watch_id)
        summary["status"] = "error"
        summary["error"] = str(e)[:500]
    finally:
        if run_id is not None:
            db.finish_run(
                run_id,
                db.now_iso(),
                "done" if summary["status"] == "done" else "error",
                summary["new"],
                summary["resurfaced"],
                summary["total_seen"],
                summary["error"],
            )
    return summary


# ================================================================ scheduling
def _job_id(watch_id: str) -> str:
    return f"watch-{watch_id}"


def build_trigger(w: Dict[str, Any]):
    s = watch_schedule(w)
    freq = s["frequency"]
    if freq in ("hourly", "custom"):
        minutes = max(1, int(s.get("interval_minutes", 60)))
        return IntervalTrigger(minutes=minutes)
    if freq == "daily":
        return CronTrigger(hour=int(s.get("hour", 9)), minute=int(s.get("minute", 0)), timezone=timezone.utc)
    if freq == "weekly":
        return CronTrigger(
            day_of_week=s.get("day_of_week", "mon"),
            hour=int(s.get("hour", 9)),
            minute=int(s.get("minute", 0)),
            timezone=timezone.utc,
        )
    return IntervalTrigger(minutes=config.DEFAULT_INTERVAL_MINUTES)


def schedule_watch(w: Dict[str, Any]) -> None:
    """(Re)register a watch's job. No-op if the watch is not active."""
    with _lock:
        if not scheduler.running:
            return
        if _duration_ended(w):
            unschedule_watch(w["id"])
            return
        job_id = _job_id(w["id"])
        if scheduler.get_job(job_id):
            scheduler.remove_job(job_id)
        scheduler.add_job(
            run_watch,
            trigger=build_trigger(w),
            id=job_id,
            args=[w["id"]],
            replace_existing=True,
            misfire_grace_time=3600,
        )
        log.info("scheduled watch %s (%s)", w["id"], (w.get("schedule") or {}).get("frequency"))


def unschedule_watch(watch_id: str) -> None:
    with _lock:
        job = scheduler.get_job(_job_id(watch_id))
        if job:
            scheduler.remove_job(job.id)
            log.info("unscheduled watch %s", watch_id)


def reevaluate_keyword_hidden(w: Dict[str, Any]) -> int:
    """After hidden_keywords change: reclassify items that match vs. don't match."""
    db = dbmod.get_db()
    kws = w.get("hidden_keywords") or []
    changed = 0
    now = db.now_iso()
    for it in db.list_items(watch_id=w["id"], status="all"):
        matches = db._kw_hidden(it["title"], kws)
        if it["status"] == "new" and matches:
            db.set_item_status(it["item_id"], "hidden", reason="keyword", when=now)
            changed += 1
        elif it["status"] == "hidden" and it["hidden_reason"] == "keyword" and not matches:
            db.set_item_status(it["item_id"], "new", when=now)
            changed += 1
    if changed:
        log.info("watch %s: %d items reclassified after keyword-filter change", w["id"], changed)
    return changed


def sync_all() -> None:
    """Align jobs with the database (call on startup and after changes)."""
    db = dbmod.get_db()
    for w in db.list_watches():
        if w["status"] == "active":
            schedule_watch(w)
        else:
            unschedule_watch(w["id"])


def _duration_ended(w: Dict[str, Any]) -> bool:
    """True when the watch's duration has elapsed (regardless of status)."""
    ends = w.get("duration_ends")
    if not ends:
        return False
    try:
        return datetime.now(timezone.utc) >= datetime.fromisoformat(ends.replace("Z", "+00:00"))
    except ValueError:
        return False


def start() -> None:
    scheduler.start()
    sync_all()
    # Mark any watches whose duration already elapsed.
    db = dbmod.get_db()
    for w in db.list_watches():
        if w["status"] == "active" and _is_expired(w):
            run_watch(w["id"], manual=False)


def stop() -> None:
    if scheduler.running:
        scheduler.shutdown(wait=False)
