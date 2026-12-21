from datetime import datetime, timedelta

import pytest

from app.clock import IST
from app.services.scheduler.windows import after, day_bounds, next_window_start, stage_for


def at(day, hh, mm=0):
    return datetime(2026, 12, day, hh, mm, tzinfo=IST)


@pytest.mark.parametrize(
    ("days", "stage"),
    [
        (31, None),
        (30, "d30"),
        (16, "d30"),
        (15, "d15"),
        (8, "d15"),
        (7, "d7"),
        (2, "d7"),
        (1, "d1"),
        (0, "d1"),
        (-1, None),
    ],
)
def test_stage_for(days, stage):
    assert stage_for(days) == stage


def test_every_day_left_belongs_to_exactly_one_stage_and_stages_only_advance():
    order = ["d30", "d15", "d7", "d1"]
    seen = [stage_for(d) for d in range(30, -1, -1)]
    assert None not in seen
    assert [order.index(s) for s in seen] == sorted(order.index(s) for s in seen)


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (at(17, 12), at(17, 12)),  # inside: now
        (at(17, 9, 5), at(17, 9, 5)),  # the first minute that is allowed
        (at(17, 9, 4), at(17, 9, 5)),  # just before it opens
        (at(17, 3), at(17, 9, 5)),  # night: that morning
        (at(17, 20, 59), at(17, 20, 59)),  # last allowed minute
        (at(17, 21), at(18, 9, 5)),  # the moment it closes: tomorrow morning
        (at(17, 23, 30), at(18, 9, 5)),
        (at(31, 22), datetime(2027, 1, 1, 9, 5, tzinfo=IST)),  # across a month and year end
    ],
)
def test_next_window_start(now, expected):
    assert next_window_start(now) == expected


def test_window_is_read_in_india_whatever_zone_the_server_uses():
    from datetime import UTC

    utc = datetime(2026, 12, 17, 4, 0, tzinfo=UTC)  # 09:30 IST
    assert next_window_start(utc) == utc.astimezone(IST)
    late = datetime(2026, 12, 17, 16, 0, tzinfo=UTC)  # 21:30 IST
    assert next_window_start(late) == at(18, 9, 5)


def test_day_bounds_are_indian_midnights():
    start, end = day_bounds(at(17, 23, 59))
    assert (start, end) == (at(17, 0), at(18, 0))


def test_a_held_item_never_looks_due_again_immediately():
    now = at(17, 12)
    assert after(now - timedelta(hours=5), now) == now + timedelta(minutes=1)
    assert after(now + timedelta(hours=5), now) == now + timedelta(hours=5)
