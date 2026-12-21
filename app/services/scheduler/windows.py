"""Calendar rules: when a call may ring, and which reminder stage a policy is in."""

from datetime import datetime, timedelta

from app.clock import IST
from app.services.agent_tools import CALL_WINDOW, in_call_window

# A policy is in the stage of the next threshold at or above its days left, so one that is imported
# late gets the stage it is in now rather than the reminders it missed.
STAGE_DAYS = (("d1", 1), ("d7", 7), ("d15", 15), ("d30", 30))


def stage_for(days_left: int) -> str | None:
    """d30 for 16-30 days left, d15 for 8-15, d7 for 2-7, d1 for 0-1. None for expired or far off."""
    if days_left < 0:
        return None
    for stage, upper in STAGE_DAYS:
        if days_left <= upper:
            return stage
    return None


def next_window_start(moment: datetime) -> datetime:
    """The earliest time at or after `moment` that is inside the calling window."""
    local = moment.astimezone(IST)
    if in_call_window(local):
        return local
    opens = datetime.combine(local.date(), CALL_WINDOW[0], tzinfo=IST)
    return opens if local.time() < CALL_WINDOW[0] else opens + timedelta(days=1)


def day_bounds(moment: datetime) -> tuple[datetime, datetime]:
    """Midnight to midnight, in India, of the day containing `moment`."""
    start = datetime.combine(moment.astimezone(IST).date(), datetime.min.time(), tzinfo=IST)
    return start, start + timedelta(days=1)


def after(moment: datetime, now: datetime, floor: timedelta = timedelta(minutes=1)) -> datetime:
    """`moment`, but never sooner than a minute from now: a held item must not look due again at once."""
    return max(moment, now + floor)
