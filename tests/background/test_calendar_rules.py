from datetime import UTC, datetime

import pytest

from dotclaw.scheduler.calendar_rules import due_range, next_after, previous_at_or_before


def test_immediate_and_at_are_explicit_and_utc():
    now = datetime(2030, 1, 1, tzinfo=UTC)
    assert next_after({"kind": "immediate"}, now) == now
    assert next_after({"kind": "at", "at": "2030-01-01T10:00:00+02:00"}, now) == datetime(2030, 1, 1, 8, tzinfo=UTC)
    assert next_after({"kind": "at", "at": "2029-12-31T23:00:00Z"}, now) is None


def test_monthly_missing_day_is_skipped_and_due_range_coalesces():
    rule = {"kind": "monthly", "day": 31, "local_time": "09:00", "timezone": "UTC"}
    first = next_after(rule, datetime(2030, 1, 31, 10, tzinfo=UTC))
    assert first == datetime(2030, 3, 31, 9, tzinfo=UTC)
    last = previous_at_or_before(rule, datetime(2030, 5, 1, tzinfo=UTC))
    assert last == datetime(2030, 3, 31, 9, tzinfo=UTC)
    assert due_range(rule, datetime(2030, 1, 31, 9, tzinfo=UTC), datetime(2030, 5, 1, tzinfo=UTC)) == (
        datetime(2030, 1, 31, 9, tzinfo=UTC), datetime(2030, 3, 31, 9, tzinfo=UTC), datetime(2030, 5, 31, 9, tzinfo=UTC)
    )


def test_invalid_schedule_fields_fail_closed():
    with pytest.raises(ValueError):
        next_after({"kind": "daily", "local_time": "09:00", "timezone": "UTC", "cron": "*"}, datetime.now(UTC))


def test_dst_gap_is_skipped_and_repeated_hour_uses_first_fold():
    daily_gap = {"kind": "daily", "local_time": "02:30", "timezone": "America/New_York"}
    assert next_after(daily_gap, datetime(2025, 3, 8, 8, tzinfo=UTC)) == datetime(2025, 3, 10, 6, 30, tzinfo=UTC)
    daily_fold = {"kind": "daily", "local_time": "01:30", "timezone": "America/New_York"}
    assert next_after(daily_fold, datetime(2025, 11, 1, 6, tzinfo=UTC)) == datetime(2025, 11, 2, 5, 30, tzinfo=UTC)
