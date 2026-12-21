"""Score finished calls that have no verdict yet: verdict, follow-ups, callbacks and memory.

Usage: python -m scripts.process_calls [--loop] [--interval 30] [--limit 50]
                                       [--min-age 10] [--call-id N [--force]]

Run once from cron, or with --loop as a worker (docker compose --profile postcall up). Safe to run
several at once: a call is scored by exactly one of them. One call that keeps failing is skipped
after three tries so it cannot hold up the rest; restart the worker to try it again.
"""

import argparse
import logging
import time
from datetime import datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.models import Call
from app.services.agent_tools import FINISHED, now_ist
from app.services.postcall.embedder import Embedder, get_embedder
from app.services.postcall.llm import LLMClient, build_llm
from app.services.postcall.pipeline import process_call

log = logging.getLogger("postcall")
MAX_TRIES = 3


def pending_ids(session: Session, *, limit: int, min_age: float, now: datetime, skip: set[int]) -> list[int]:
    """Finished and unscored. min_age leaves the agent a moment to flush its last turns."""
    cutoff = now - timedelta(seconds=min_age)
    query = (
        select(Call.id)
        .where(
            Call.status.in_(FINISHED),
            Call.processed_at.is_(None),
            or_(Call.ended_at.is_(None), Call.ended_at <= cutoff),
        )
        .order_by(Call.id)
        .limit(limit + len(skip))
    )
    return [i for i in session.scalars(query) if i not in skip][:limit]


def run_once(
    session: Session,
    settings: Settings,
    llm: LLMClient | None,
    embedder: Embedder | None,
    *,
    limit: int = 50,
    min_age: float = 10,
    now: datetime | None = None,
    failures: dict[int, int] | None = None,
) -> dict[str, int]:
    failures = failures if failures is not None else {}
    now = now or now_ist()
    skip = {i for i, n in failures.items() if n >= MAX_TRIES}
    done = failed = 0
    for call_id in pending_ids(session, limit=limit, min_age=min_age, now=now, skip=skip):
        try:
            process_call(session, call_id, llm=llm, embedder=embedder, settings=settings, now=now)
            done += 1
        except Exception:
            session.rollback()
            failures[call_id] = failures.get(call_id, 0) + 1
            failed += 1
            level = logging.ERROR if failures[call_id] >= MAX_TRIES else logging.WARNING
            log.log(
                level, "scoring call %s failed (try %s of %s)", call_id, failures[call_id], MAX_TRIES, exc_info=True
            )
    return {"processed": done, "failed": failed, "skipped": len(skip)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--loop", action="store_true")
    parser.add_argument("--interval", type=float, default=30)
    parser.add_argument("--limit", type=int, default=50)
    parser.add_argument("--min-age", type=float, default=10)
    parser.add_argument("--call-id", type=int)
    parser.add_argument("--force", action="store_true", help="with --call-id: score again even if already scored")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    from app.db import SessionLocal

    settings = get_settings()
    llm, embedder = build_llm(settings), get_embedder(settings)
    log.info("scoring with %s and %s", llm.name if llm else "rules only", embedder.name if embedder else "no vectors")

    if args.call_id:
        with SessionLocal() as session:
            outcome = process_call(
                session, args.call_id, llm=llm, embedder=embedder, settings=settings, force=args.force
            )
        print(outcome)
        return
    failures: dict[int, int] = {}
    while True:
        with SessionLocal() as session:
            result = run_once(
                session, settings, llm, embedder, limit=args.limit, min_age=args.min_age, failures=failures
            )
        if result["processed"] or result["failed"]:
            log.info("pass done: %s", result)
        if not args.loop:
            return
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
