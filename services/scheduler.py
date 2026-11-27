"""Background scheduler for automatic news synchronization.

A lightweight APScheduler job "ticks" once a minute (Asia/Phnom_Penh time zone)
and starts a synchronization when the configured interval has elapsed. Because
the decision uses the last run recorded in the database and the run itself is
guarded by a database lease lock, any number of workers/servers can run this
scheduler without producing duplicate or overlapping jobs.

Run as a dedicated worker process with ``python -m services.scheduler``.
"""
import atexit
import logging
import os
from datetime import timedelta

from models import SyncRun, db, utcnow
from services.settings import get_setting

log = logging.getLogger(__name__)
# The once-a-minute tick would otherwise log two INFO lines every minute.
logging.getLogger("apscheduler.executors.default").setLevel(logging.WARNING)
FAILED_RETRY_MINUTES = 2

_scheduler = None


def sync_due(now=None):
    """Return ``(due, reason)`` for the next automatic synchronization."""
    now = now or utcnow()
    if not get_setting("auto_sync_enabled"):
        return False, "Automatic updates are disabled."
    interval = get_setting("sync_interval_minutes")
    last = SyncRun.query.filter(SyncRun.status != "running").order_by(SyncRun.started_at.desc()).first()
    if not last:
        return True, "No synchronization has run yet."
    wait = timedelta(minutes=FAILED_RETRY_MINUTES if last.status == "failed" else interval)
    # Small grace period so a cron/tick arriving a few seconds early still runs.
    if now - last.started_at >= wait - timedelta(seconds=45):
        return True, "Retrying after a failed run." if last.status == "failed" else "Interval elapsed."
    return False, f"Next run in {int((wait - (now - last.started_at)).total_seconds() // 60) + 1} min."


def next_run_estimate():
    if not get_setting("auto_sync_enabled"):
        return None
    last = SyncRun.query.order_by(SyncRun.started_at.desc()).first()
    if not last:
        return utcnow()
    minutes = FAILED_RETRY_MINUTES if last.status == "failed" else get_setting("sync_interval_minutes")
    return last.started_at + timedelta(minutes=minutes)


def tick(app, trigger="scheduler"):
    from services.rss_service import run_sync

    with app.app_context():
        try:
            due, reason = sync_due()
            if due:
                log.info("Scheduled sync starting: %s", reason)
                run_sync(trigger=trigger, only_if_due=True)
        except Exception:
            log.exception("Scheduled synchronization tick failed")
        finally:
            db.session.remove()


def init_scheduler(app):
    """Start the in-process scheduler once per process (no-op when disabled)."""
    global _scheduler
    if _scheduler is not None or not app.config.get("SCHEDULER_ENABLED") or app.config.get("TESTING"):
        return None
    # The Werkzeug reloader starts the app twice; only schedule in the serving child.
    if app.debug and os.environ.get("WERKZEUG_RUN_MAIN") != "true":
        return None
    from apscheduler.schedulers.background import BackgroundScheduler

    scheduler = BackgroundScheduler(timezone=app.config.get("APP_TIMEZONE", "Asia/Phnom_Penh"), daemon=True)
    scheduler.add_job(tick, "interval", args=[app], seconds=60, id="news-sync-tick", max_instances=1,
                      coalesce=True, replace_existing=True, misfire_grace_time=120,
                      next_run_time=_first_run(scheduler))
    scheduler.start()
    atexit.register(lambda: scheduler.shutdown(wait=False))
    _scheduler = scheduler
    log.info("News scheduler started (timezone=%s)", scheduler.timezone)
    return scheduler


def _first_run(scheduler):
    from datetime import datetime
    return datetime.now(scheduler.timezone) + timedelta(seconds=10)


def scheduler_running():
    return bool(_scheduler and _scheduler.running)


def main():
    """Blocking worker: ``python -m services.scheduler``."""
    from apscheduler.schedulers.blocking import BlockingScheduler
    from app import create_app

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    app = create_app(start_scheduler=False)
    scheduler = BlockingScheduler(timezone=app.config.get("APP_TIMEZONE", "Asia/Phnom_Penh"))
    scheduler.add_job(tick, "interval", args=[app], seconds=60, id="news-sync-tick", max_instances=1,
                      coalesce=True, misfire_grace_time=120, next_run_time=_first_run(scheduler))
    log.info("News sync worker running (timezone=%s). Press Ctrl+C to stop.", scheduler.timezone)
    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        pass


if __name__ == "__main__":
    main()
