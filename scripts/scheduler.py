"""Run the scheduler: plan reminders, queue and hand over calls, clean up, and settle finished ones.

Usage: python -m scripts.scheduler [--loop] [--interval 60] [--dry-run]

SCHEDULER_MODE=dry_run (the default) plans and reports but keeps nothing and rings nothing.
SCHEDULER_MODE=live keeps its writes and hands calls to the voice worker. That is set in the
environment on purpose: there is no --live flag. --dry-run only ever makes a run safer: under
live mode it still applies the live-only gates (allow-list, no synthetic customers) so you can
see exactly what the next live pass would do.

Safe to run several at once, and safe to restart at any time.
"""

import argparse
import logging
import time
from collections.abc import Callable
from datetime import datetime

from app.config import Settings, get_settings
from app.services.scheduler.dispatcher import build_dispatcher
from app.services.scheduler.report import TickReport
from app.services.scheduler.tick import tick

log = logging.getLogger("scheduler")


def run_pass(settings: Settings, *, force_dry_run: bool = False, now: datetime | None = None) -> TickReport:
    from app.db import SessionLocal

    live = settings.scheduler_mode == "live"
    persist = live and not force_dry_run
    with SessionLocal() as session:
        return tick(session, settings, build_dispatcher(settings, persist), now=now, persist=persist, live_gates=live)


def serve(
    settings: Settings,
    *,
    loop: bool,
    interval: float,
    force_dry_run: bool = False,
    sleep: Callable[[float], None] = time.sleep,
    max_passes: int | None = None,
) -> None:
    passes = 0
    while True:
        try:
            report = run_pass(settings, force_dry_run=force_dry_run)
            if any((report.planned, report.enqueued, report.dispatched, report.swept, report.settled, report.skipped)):
                log.info("pass done\n  " + "\n  ".join(report.lines()))
            if report.awaiting_score:
                log.warning("%s finished call(s) are waiting for the post-call scorer", report.awaiting_score)
        except Exception:
            # One bad pass must not stop the worker: the next pass starts from the database as it is.
            log.exception("scheduler pass failed")
        passes += 1
        if not loop or (max_passes and passes >= max_passes):
            return
        sleep(interval)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--loop", action="store_true")
    parser.add_argument("--interval", type=float, default=60)
    parser.add_argument("--dry-run", action="store_true", help="plan and report only; keep nothing, ring nothing")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings = get_settings()
    live = settings.scheduler_mode == "live" and not args.dry_run
    log.info("scheduler starting in %s mode", "LIVE" if live else "dry-run")
    if live and not settings.dial_allowlist.strip():
        log.warning("DIAL_ALLOWLIST is empty, so the voice worker will refuse every call. Add the numbers to ring.")
    serve(settings, loop=args.loop, interval=args.interval, force_dry_run=args.dry_run)


if __name__ == "__main__":
    main()
