"""One scheduler pass. Run it as often as you like: every step is idempotent."""

from datetime import datetime

from sqlalchemy.orm import Session

from app.config import Settings
from app.services.agent_tools import now_ist
from app.services.scheduler import planner, queue
from app.services.scheduler.dispatcher import Dispatcher
from app.services.scheduler.report import TickReport


def tick(
    session: Session,
    settings: Settings,
    dispatcher: Dispatcher,
    *,
    now: datetime | None = None,
    persist: bool | None = None,
    live_gates: bool | None = None,
) -> TickReport:
    """persist=False runs everything and then rolls it back: a dry run that reports exactly what would
    happen. live_gates adds the checks that only matter when real phones can ring (no synthetic
    customers, only allow-listed numbers). Both default to SCHEDULER_MODE, so dry_run is the default."""
    now = now or now_ist()
    persist = settings.scheduler_mode == "live" if persist is None else persist
    live = persist if live_gates is None else live_gates
    session.info["actor"] = "scheduler"
    report = TickReport(persisted=persist)
    checkpoint = session.commit if persist else session.flush
    try:
        queue.sweep(session, settings, now, report)
        queue.settle(session, settings, now, report)
        checkpoint()
        report.planned = planner.plan(session, now)
        checkpoint()
        queue.enqueue_due(session, settings, now, report, live=live)
        checkpoint()
        queue.dispatch_queued(session, settings, now, dispatcher, report, live=live, checkpoint=checkpoint)
        queue.assign_follow_ups(session, settings, now, report)
        checkpoint()
    except Exception:
        session.rollback()
        raise
    if not persist:
        session.rollback()
    return report
