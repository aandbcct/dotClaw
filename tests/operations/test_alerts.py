"""J01、J06–J08、J16。固定时钟、真实 SQLite 故障事务和原通知接口。"""

import asyncio
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from dotclaw.connectors.manager import BindingHealth
from dotclaw.operations.alerts import Component, Evidence, Observation, incident_detail, reconcile, stamp
from dotclaw.operations.health import Health, Report, models, periodic, sources
from dotclaw.operations.signals import Phase, Signals
from dotclaw.operations.usage import UsageLedger
from dotclaw.personal_tasks.notification_service import NotificationService
from dotclaw.personal_tasks.repository import NotificationInputLinkConflict, NotificationNotFound
from dotclaw.scheduler.reminder_scheduler import ReminderScheduler

ZERO = datetime(2030, 1, 1, tzinfo=UTC)


def _observe(store, readings, now=ZERO, generation="one"):
    with closing(store._connect()) as db:
        reconcile(db, readings, now, generation)


def _incident(store, number):
    with closing(store._connect()) as db:
        return incident_detail(db, number)


def _series():
    signals = Signals(lambda: ZERO)
    for phase in Phase:
        signals.pulses[phase].success = ZERO
    return signals


def _period(signals, now, *, scheduler=True):
    for phase in (Phase.ASSISTANT, Phase.HISTORY):
        signals.pulses[phase].success = now
    view = Report()
    down = periodic(view, signals, now, signals.pulses[Phase.REMINDERS].success, scheduler=scheduler, background=True)
    return view, down


async def test_serial_failure_does_not_claim_later_work(current):
    calls = []
    now = ZERO

    async def scan():
        calls.append("scan")
        raise RuntimeError("受控扫描失败")

    async def tick():
        calls.append("background")

    signals = Signals(lambda: now)
    loop = ReminderScheduler(SimpleNamespace(scan=scan), signals=signals, background_coordinator=SimpleNamespace(tick=tick))
    now += timedelta(seconds=31)
    await loop._tick()
    assert calls == ["scan"]
    assert signals.pulses[Phase.REMINDERS].failure == signals.pulses[Phase.BACKGROUND].skipped == now
    signals.pulses[Phase.COLLECTOR].success = now
    health, _ = _period(signals, now)
    assert next(c for c in health.checks if c["component"] == "reminders")["state"] == Health.ABNORMAL
    signals.pulses[Phase.REMINDERS].success = now + timedelta(seconds=1)
    signals.pulses[Phase.BACKGROUND].failure = now + timedelta(seconds=1)
    view, _ = _period(signals, now + timedelta(seconds=1))
    assert next(c for c in view.checks if c["component"] == "background")["reason_code"] == "stage_failed"
    disabled, _ = _period(signals, now, scheduler=False)
    assert next(c for c in disabled.checks if c["component"] == "reminders")["state"] == Health.DISABLED
    assert next(c for c in disabled.checks if c["component"] == "history")["state"] == Health.OK


async def test_followup_wakeup_does_not_hide_actual_cycle_failure(current):
    from dotclaw.assistant.followup_coordinator import FollowupCoordinator

    now = ZERO
    failed = True

    async def prepare_next(at):
        if failed:
            raise RuntimeError("受控轮次失败")

    signals = _series()
    signals.clock = lambda: now
    driver = FollowupCoordinator(None, None, review_store=SimpleNamespace(prepare_next=prepare_next),
                                 task_enabled=False, signals=signals)
    for expected in ("cycle_failed", "cycle_completed"):
        now += timedelta(seconds=5)
        signals.pulses[Phase.FOLLOWUP].success = now
        await driver._run_cycle()
        report, _ = _period(signals, now)
        assert next(c for c in report.checks if c["component"] == "followup_cycle")["reason_code"] == expected
        assert next(c for c in report.checks if c["component"] == "followup")["state"] == Health.OK
        _observe(current, report.observations, now)
        assert not _incident(current, 1)
        failed = False


async def test_followup_failure_is_distinct_from_completed_cycle_and_not_delivered(current):
    from unittest.mock import AsyncMock
    from dotclaw.assistant.followup_coordinator import FollowupCoordinator
    from dotclaw.personal_tasks.followup_models import FollowupCheckState

    signals = _series()
    signals.followup_cycle.started = signals.followup_cycle.success = ZERO
    service = SimpleNamespace(fail_check=AsyncMock())
    driver = FollowupCoordinator(service, None, signals=signals)
    check = SimpleNamespace(id="broken", input=None, state=FollowupCheckState.RUNNING, run_id=None)
    await driver._process(check)
    service.fail_check.assert_awaited_once()
    report, _ = _period(signals, ZERO)
    reasons = {item["reason_code"] for item in report.checks}
    assert {"cycle_completed", "decision_failed"} <= reasons
    _observe(current, report.observations)
    assert not _incident(current, 1)


async def test_one_notice_at_330_seconds_preserves_read_and_recovers(current):
    signals = _series()
    service = NotificationService(current, clock=lambda: ZERO + timedelta(seconds=331))
    for seconds in range(0, 330, 15):
        now = ZERO + timedelta(seconds=seconds)
        report, _ = _period(signals, now)
        _observe(current, report.observations, now)
    assert not (await service.list(operations=True)).items
    now = ZERO + timedelta(seconds=330)
    report, down = _period(signals, now)
    assert down
    await asyncio.gather(*(asyncio.to_thread(_observe, current, report.observations, now) for _ in range(3)))
    page = await service.list(operations=True)
    assert page.unread_count == 1
    key = page.items[0].id
    assert _incident(current, key)["opened_at"] == stamp(now)
    assert set(_incident(current, key)["affected"]) == {"collector", "reminders", "background", "followup"}
    read = await service.mark_read(key, operations=True)
    _observe(current, report.observations, now, generation="restart")
    assert (await service.list(operations=True)).unread_count == 0
    assert not (await service.list()).items
    now += timedelta(seconds=15)
    for pulse in signals.pulses.values():
        pulse.success = now
    recovered, _ = _period(signals, now)
    _observe(current, recovered.observations, now, "restart")
    assert _incident(current, key)["state"] == "resolved"
    item = await service.get(key, operations=True)
    assert item.read_at == read.read_at and item.created_at == read.created_at
    assert "已恢复" in item.body
    _observe(current, report.observations, now + timedelta(seconds=15))
    assert len((await service.list(operations=True)).items) == 1


@pytest.mark.parametrize("last_poll", [315, 330])
def test_between_polls_success_ends_prior_failure_and_restarts_clock(current, last_poll):
    signals = _series()
    for second in range(0, last_poll + 1, 15):
        now = ZERO + timedelta(seconds=second)
        _observe(current, _period(signals, now)[0].observations, now)
    for pulse in signals.pulses.values():
        pulse.success = now + timedelta(seconds=5)
    signals.pulses[Phase.COLLECTOR].failure = now + timedelta(seconds=10)
    now += timedelta(seconds=15)
    _observe(current, _period(signals, now)[0].observations, now)
    with closing(current._connect()) as db:
        candidate, = db.execute("SELECT * FROM operation_incidents WHERE state='candidate'").fetchall()
        assert candidate["first_seen_at"] == stamp(now - timedelta(seconds=10))
        assert not db.execute("SELECT 1 FROM operation_incidents WHERE state='active'").fetchall()
        if last_poll == 330:
            assert incident_detail(db, 1)["resolved_at"] == stamp(now - timedelta(seconds=10))
        else:
            assert not incident_detail(db, 1)


async def test_failure_does_not_create_orphan_and_never_delivers(current):
    evidence = [Observation(Component.MODEL, "chat/A", Evidence.FAILURE, ZERO, "route_unavailable")]
    with closing(current._connect()) as db:
        db.execute("""CREATE TRIGGER fail_incident BEFORE INSERT ON operation_incidents
            BEGIN SELECT raise(ABORT,'failed'); END""")
        with pytest.raises(sqlite3.IntegrityError):
            reconcile(db, evidence, ZERO, "one")
        assert not db.execute("SELECT 1 FROM notifications").fetchone()
        db.execute("DROP TRIGGER fail_incident")
    _observe(current, evidence)
    service = NotificationService(current, native_enabled=True, clock=lambda: ZERO + timedelta(days=1))
    item, = (await service.list(operations=True)).items
    assert not item.can_reply and not await service.list_native_pending()
    assert not await service.claim_native_delivery(item.id)
    assert await service.reconcile_native_startup() == 0
    with pytest.raises(NotificationNotFound):
        await NotificationService(current).claim_delivery(item.id, channel="browser")
    with pytest.raises(NotificationNotFound):
        await service._retry_native_claim(item.id)
    with pytest.raises((NotificationInputLinkConflict, NotificationNotFound)):
        await service.bind_input_link("input", "personal", item.id)
    assert not (await service.get(item.id, operations=True)).deliveries


def _source(db, key="one", *, status="active", important=True):
    db.execute("""INSERT INTO awareness_sources(id,owner,grant_id,scope_key,config_json,definition_hash,
        status,interval,last_success,coverage_from,gap,next_due,updated_at)
        VALUES(?,'personal',?,?,'{}','v1',?,60,?,?,1,?,?)""",
               (key, "grant-" + key, key, status, stamp(ZERO), stamp(ZERO), stamp(ZERO), stamp(ZERO)))
    if important:
        db.execute("""INSERT INTO attentions(id,owner,kind,goal_key,goal,end_condition,status,version,created_at,updated_at)
                    VALUES(?,'personal','watch',?,'目标','结束','active',1,?,?)""", (key, key, stamp(ZERO), stamp(ZERO)))
        db.execute("INSERT INTO attention_sources VALUES(?,?)", (key, key))


def _sources(db, now, connection, *, allowed=False, down=False, resumed=None):
    report = Report()
    sources(report, db, now, scheduler=True, driver_down=down, visible=lambda c, key: allowed,
            binding=lambda source, grant: connection, enabled_at=ZERO, resumed_at=resumed)
    reconcile(db, report.observations, now, "one")
    return report


def test_source_interruption_is_not_content_authorization_and_preserves_gap(current):
    with closing(current._connect()) as db:
        _source(db)
        _source(db, "unimportant", important=False)
        for delta in range(0, 301, 15):
            report = _sources(db, ZERO + timedelta(seconds=delta), BindingHealth.INTERRUPTED)
        assert len(report.checks) == 1 and "target" not in report.checks[0]
        assert incident_detail(db, 1)["state"] == "active"
        at = ZERO + timedelta(seconds=315)
        _sources(db, at, BindingHealth.UNKNOWN)
        db.execute("UPDATE awareness_sources SET next_due=?", (stamp(at + timedelta(seconds=60)),))
        _sources(db, at, BindingHealth.CONNECTED, allowed=True)
        assert incident_detail(db, 1)["state"] == "active"
        db.execute("UPDATE awareness_sources SET last_success=?,coverage_from=?,gap=0", (stamp(at), stamp(at)))
        _sources(db, at, BindingHealth.CONNECTED, allowed=True)
        assert "coverage" not in incident_detail(db, 1) and "target" not in incident_detail(db, 1)
        detail = incident_detail(db, 1, lambda c, key: key == "one")
        assert detail["target"] == "sources"
        assert detail["state"] == "resolved"
        assert detail["coverage"]["state"] == "gap" and detail["coverage"]["resumed_from"] == stamp(at)
        for delta in range(15, 316, 15):
            _sources(db, at + timedelta(seconds=delta), BindingHealth.INTERRUPTED)
        assert incident_detail(db, 2)["state"] == "active"
        _sources(db, at + timedelta(seconds=330), BindingHealth.DISABLED)
        assert incident_detail(db, 2)["state"] == "stopped"
        assert not _sources(db, at + timedelta(seconds=345), BindingHealth.DISABLED).checks


def test_unknown_binding_with_grant_error_does_not_stop_or_advance_incident(current):
    with closing(current._connect()) as db:
        _source(db)
        db.execute("UPDATE awareness_sources SET last_error='transient'")
        for delta in range(0, 300, 15):
            _sources(db, ZERO + timedelta(seconds=delta), BindingHealth.CONNECTED, allowed=True)
        db.execute("UPDATE awareness_sources SET last_error='grant_unavailable'")
        _sources(db, ZERO + timedelta(seconds=300), BindingHealth.UNKNOWN)
        for delta in range(315, 615, 15):
            _sources(db, ZERO + timedelta(seconds=delta), BindingHealth.INTERRUPTED)
        assert not db.execute("SELECT id FROM notifications").fetchall()
        _sources(db, ZERO + timedelta(seconds=615), BindingHealth.INTERRUPTED)
        assert incident_detail(db, 1)["state"] == "active"
        _sources(db, ZERO + timedelta(seconds=630), BindingHealth.UNKNOWN)
        _sources(db, ZERO + timedelta(seconds=645), BindingHealth.INTERRUPTED)
        assert incident_detail(db, 1)["state"] == "active"
        assert not incident_detail(db, 2)
        _sources(db, ZERO + timedelta(seconds=660), BindingHealth.DISABLED)
        assert incident_detail(db, 1)["state"] == "stopped"


def test_shared_binding_anonymous_once_and_coverage_follows_original_source(current):
    with closing(current._connect()) as db:
        _source(db)
        _source(db, "two")
        db.execute("UPDATE awareness_sources SET grant_id='dc_shared'")
        for delta in range(0, 301, 15):
            report = _sources(db, ZERO + timedelta(seconds=delta), BindingHealth.INTERRUPTED)
        assert len(report.checks) == 1 and "target" not in report.checks[0]
        assert incident_detail(db, 1)["state"] == "active" and not incident_detail(db, 2)
        db.execute("UPDATE awareness_sources SET next_due=?", (stamp(ZERO + timedelta(hours=1)),))
        # 后一个来源先恢复，前一个来源仍阻塞，不能拿先恢复的覆盖起点替代。
        first = ZERO + timedelta(seconds=312)
        db.execute("UPDATE awareness_sources SET last_success=?,coverage_from=?,gap=0 WHERE id='two'",
                   (stamp(first), stamp(first)))
        db.execute("UPDATE awareness_sources SET last_error='transient' WHERE id='one'")
        _sources(db, ZERO + timedelta(seconds=315), BindingHealth.CONNECTED, allowed=True)
        assert incident_detail(db, 1)["state"] == "active"
        second = ZERO + timedelta(seconds=318)
        db.execute("UPDATE awareness_sources SET last_success=?,coverage_from=?,gap=0 WHERE id='one'",
                   (stamp(second), stamp(second)))
        db.execute("UPDATE awareness_sources SET updated_at=? WHERE id='one'", (stamp(second),))
        _sources(db, ZERO + timedelta(seconds=330), BindingHealth.CONNECTED, allowed=True)
        detail = incident_detail(db, 1, lambda c, key: key == "one")
        assert detail["state"] == "resolved" and detail["resolved_at"] == stamp(second)
        assert detail["coverage"]["resumed_from"] == stamp(second)
        new, = db.execute("SELECT first_seen_at FROM operation_incidents WHERE state='candidate'").fetchall()
        assert new[0] == stamp(second)


def test_no_fanout_for_multiple_delayed_sources_and_no_false_grant(current):
    with closing(current._connect()) as db:
        _source(db)
        _source(db, "two")
        for delta in (0, 315, 330):
            at = ZERO + timedelta(seconds=delta)
            _sources(db, at, BindingHealth.CONNECTED, allowed=True, down=True)
        _sources(db, at, BindingHealth.CONNECTED, allowed=True, resumed=at)
        assert not db.execute("SELECT id FROM notifications").fetchall()
        db.execute("UPDATE awareness_sources SET last_error='permission_denied',status='blocked'")
        _sources(db, at + timedelta(minutes=10), BindingHealth.INTERRUPTED)
        assert not db.execute("SELECT id FROM notifications").fetchall()


def test_zero_attempt_logical_calls_route_and_gap(current, installation):
    ledger = UsageLedger(installation.database, installation.root / "prices")
    rows = []
    for minute in (0, 3, 6):
        at = ZERO + timedelta(minutes=minute)
        row = dict(call_id=f"call-{minute}", purpose="assistant", route_scope="frozen:A", started_at=at,
                   finished_at=at, outcome="unavailable", reason_code="no_candidate")
        ledger.record_call(**row)
        if minute == 3:
            ledger.close()
            ledger = UsageLedger(installation.database, installation.root / "prices")
            ledger.record_call(**row)
        rows = ledger.logical_calls()
        view = Report()
        models(view, rows, [], at)
        _observe(current, view.observations, at)
        assert bool(_incident(current, 1)) == (minute == 6)
    assert len(rows) == 3 and not ledger.attempts()
    at += timedelta(seconds=10)
    for route in ("fallback:chat", "frozen:A"):
        ledger.record_call(call_id=route, purpose="assistant", route_scope=route, started_at=at,
                           finished_at=at, outcome="degraded", reason_code="ok")
        report = Report()
        models(report, ledger.logical_calls(), [], at)
        _observe(current, report.observations, at)
        assert _incident(current, 1)["state"] == ("resolved" if route == "frozen:A" else "active")
    report = Report()
    models(report, rows, [{"ended_at": stamp(ZERO + timedelta(seconds=50))}], at)
    assert not report.observations
    for kind in ("available", "degraded", "cancelled", "error", "unknown"):
        report = Report()
        models(report, [rows[0], dict(rows[1], outcome=kind), rows[2]], [], at)
        assert all(item.result != Evidence.FAILURE for item in report.observations)
    ledger.close()


def test_disabled_route_stops_prior_incident_and_restarts_failure_count(current):
    rows = []
    for minute in (0, 3, 6, 7, 9, 12, 15, 16):
        at = ZERO + timedelta(minutes=minute)
        if minute != 16:
            rows.append(dict(purpose="embedding", route_scope="fallback:embedding", call_id=str(minute),
                             finished_at=stamp(at), outcome="error" if minute == 7 else "unavailable",
                             reason_code="model_disabled" if minute == 7 else "no_candidate"))
        report = Report()
        models(report, rows, [], at)
        _observe(current, report.observations, at)
        if minute == 6:
            assert _incident(current, 1)["state"] == "active"
        if minute >= 7:
            assert _incident(current, 1)["state"] == "stopped"
        if minute < 15:
            assert not _incident(current, 2)
        else:
            assert _incident(current, 2)["state"] == "active"
            assert not _incident(current, 3)


def test_replacing_a_binding_does_not_inherit_incident_or_access(current):
    with closing(current._connect()) as db:
        _source(db)
        for delta in range(0, 301, 15):
            _sources(db, ZERO + timedelta(seconds=delta), BindingHealth.INTERRUPTED)
        assert incident_detail(db, 1)["state"] == "active"
        db.execute("UPDATE awareness_sources SET grant_id='dc_new_binding'")
        _sources(db, ZERO + timedelta(seconds=315), BindingHealth.INTERRUPTED)
        after = incident_detail(db, 1, lambda c, key: True)
        assert after["state"] == "stopped" and "coverage" not in after and "target" not in after
        assert not incident_detail(db, 2)
        for delta in range(330, 616, 15):
            _sources(db, ZERO + timedelta(seconds=delta), BindingHealth.INTERRUPTED)
        assert incident_detail(db, 2)["state"] == "active"
        db.execute("UPDATE attentions SET status='stopped'")
        _sources(db, ZERO + timedelta(seconds=630), BindingHealth.INTERRUPTED)
        assert incident_detail(db, 2)["state"] == "stopped"
