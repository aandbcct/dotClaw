"""无事务成员的站内消息、旧空引用和两种系统投递通道。"""

from datetime import timedelta
import json
from types import SimpleNamespace

from fastapi import FastAPI
import httpx
import pytest

from dotclaw.awareness.reader import SourceReadError
from dotclaw.channel.web.followup_routes import router as followup_router
from dotclaw.channel.web.notification_routes import router as notification_router
from dotclaw.personal_tasks.attention_repository import create_watch, stamp
from dotclaw.personal_tasks.native_notification_dispatcher import NativeNotificationDispatcher
from dotclaw.personal_tasks.notification_access import FollowupAccessDenied
from dotclaw.personal_tasks.notification_service import NotificationService
from dotclaw.personal_tasks.repository import NotificationInputLinkConflict
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from tests.personal_tasks.test_native_dispatcher import RecordingNativePort
from .conftest import NOW, ZONE
from .test_decision import _decision, _report, _ready
from .test_review_store import reviews as reviews


async def _publish(reviews, *, fulfilled=False, question=False):
    db, _, _, store = reviews
    db.bind_visibility(store.visible)
    changes = []
    contact = _report() | {"targets": []}
    if fulfilled:
        with db._connection_scope(write=True) as c:
            create_watch(c, goal_key="message:1:0", goal="甲公司录用结果", end_condition="收到录用函",
                         source_ids=["mail"], user=True, now=NOW)
        changes.append(dict(op="close", target="a1", evidence=["e1"], reason="已收到"))
        contact["targets"] = ["a1"]
    if question:
        contact.update(purpose="question", message="需要继续核对吗？")
    check = await store.prepare_next(NOW)
    decision = await _ready(store, check, _decision(*changes, contact=contact))
    return (await store.apply_check(check.id, decision, NOW, attempt=1)).notification_id


async def test_zero_member_message_permissions_and_atomic_reply(reviews):
    db, reader, _, _ = reviews
    key = await _publish(reviews)
    service = NotificationService(db, clock=lambda: NOW)
    item = await service.get_followup_message(key)
    assert item.strategy == "awareness" and item.check_id and not item.members
    assert item.event_ids == ("event",) and item.can_reply and item.basis_status == "available"
    assert await service.list_pending_followup_contacts(assistant_id="personal", created_after=NOW) == ()
    with pytest.raises(FollowupAccessDenied):
        await service.bind_input_link("wrong", "owner", key)
    first = await service.bind_input_link("reply", "personal", key)
    assert await service.bind_input_link("reply", "personal", key) == first
    with pytest.raises(RuntimeError):
        with db._connection_scope(write=True) as c:
            service.bind_input_link_in_connection(c, "rollback", "personal", key)
            raise RuntimeError("接入轮次失败")
    assert await service.get_input_link("rollback", "personal") is None
    reader.describe.side_effect = SourceReadError("grant_unavailable")
    linked = await service.get_input_link("reply", "personal")
    assert linked is not None and linked.notification is not None and linked.notification.id == key
    for hidden in (await service.get(key), (await service.query_followup_messages()).items[0], linked.notification):
        assert not hidden.can_reply and not hidden.event_ids and hidden.check_id is None
        assert "甲公司" not in hidden.body
    assert not await service.list_followup_pending()
    assert not await service.list_reply_notifications("personal")
    with pytest.raises(FollowupAccessDenied):
        await service.bind_input_link("blocked", "personal", key)
    assert await service.get_input_link("blocked", "personal") is None


async def test_old_null_link_allows_original_but_no_delivery_or_feedback(v10_history):
    path, ids, _ = v10_history
    db = SqlitePersonalTaskRepository(path, ZONE)
    await db.initialize()
    service = NotificationService(db, clock=lambda: NOW)
    item = await service.get_followup_message(ids["deleted"])
    assert item.can_reply and item.basis_status == "unavailable" and item.check_id is None
    assert not item.members and not item.event_ids and not item.attention_ids
    bound = await service.bind_input_link("history", "personal", item.id)
    assert bound.notification is not None and bound.notification.id == item.id
    assert bound.notification.body == "结果怎么样？"
    with pytest.raises(NotificationInputLinkConflict):
        await service.bind_input_link("history", "personal", ids["feedback"])
    assert all(n.id != item.id for n in await service.list_pending_followup_contacts(
        assistant_id="personal", created_after=NOW - timedelta(days=1)))
    assert await service.claim_delivery(item.id, channel="browser") is None


async def test_web_due_without_new_watermark_and_claim_revalidation(reviews):
    db, reader, _, _ = reviews
    key = await _publish(reviews)
    now = NOW
    with db._connection_scope(write=True) as c:
        c.execute("UPDATE notifications SET deliver_after=? WHERE id=?", (stamp(NOW + timedelta(minutes=1)), key))
    app = FastAPI()
    app.state.host = SimpleNamespace(notification_service=NotificationService(db, clock=lambda: now))
    app.include_router(notification_router)
    app.include_router(followup_router)
    path = "/api/v1/notifications"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get(path + "/followup-pending")).json() == {"items": []}
        assert (await client.post(f"{path}/{key}/deliveries/claim", json={"channel": "browser"})).json() is None
        now += timedelta(minutes=1)
        assert (await client.get(path + "/changes", params={"after_id": key})).json()["items"] == []
        (candidate,) = (await client.get(path + "/followup-pending")).json()["items"]
        message = (await client.get(f"/api/v1/assistant/followup-messages/{key}")).json()
        assert not message["task_refs"] and candidate["check_id"] == message["check_id"]
        assert candidate["purpose"] == "report" and message["can_reply"]
        claim = (await client.post(f"{path}/{key}/deliveries/claim", json={"channel": "browser"})).json()
        verify = f"{path}/{key}/deliveries/verify"
        assert (await client.post(verify, json={"claim_id": "wrong"})).json() == {"can_deliver": False}
        await client.post(f"{path}/{key}/read")
        assert (await client.post(verify, json={"claim_id": claim["claim_id"]})).json() == {"can_deliver": False}
        assert (await client.get(f"{path}/{key}")).json()["deliveries"][0]["status"] == "skipped"
        reader.describe.side_effect = SourceReadError("grant_unavailable")
        for url in (f"{path}/{key}", f"/api/v1/assistant/followup-messages/{key}"):
            denied = await client.get(url)
            assert denied.status_code == 403 and "甲公司" not in denied.text
        hidden = (await client.get(path)).json()["items"][0]
        assert not hidden["can_reply"] and "甲公司" not in hidden["body"]


@pytest.mark.parametrize("change", ["stop", "correct", "read", "revoke"])
async def test_intervening_change_blocks_both_channels(reviews, change):
    db, reader, _, _ = reviews
    key = await _publish(reviews, fulfilled=True)
    browser = NotificationService(db, clock=lambda: NOW)
    native = NotificationService(db, clock=lambda: NOW, native_enabled=True)
    assert (await browser.list_followup_pending())[0].id == key
    assert (await native.list_native_pending())[0].id == key
    with db._connection_scope(write=True) as c:
        if change == "stop":
            c.execute("UPDATE attentions SET stop_reason='user_stopped',version=version+1")
        elif change == "correct":
            c.execute("UPDATE notifications SET superseded_at=?", (stamp(NOW),))
        elif change == "read":
            c.execute("UPDATE notifications SET read_at=?", (stamp(NOW),))
        else:
            reader.describe.side_effect = SourceReadError("grant_unavailable")
    assert await browser.claim_delivery(key, channel="browser") is None
    assert await native.claim_native_delivery(key) is None


async def test_question_waits_for_related_evidence_and_rechecks_before_native_send(reviews):
    db, _, _, _ = reviews
    key = await _publish(reviews, question=True)
    native = NotificationService(db, clock=lambda: NOW, native_enabled=True)
    port = RecordingNativePort()
    dispatcher = NativeNotificationDispatcher(native, port, "http://test")
    claim = await native.claim_native_delivery(key)
    assert claim is not None and claim.notification_id == key and claim.status == "attempted"
    with db._connection_scope(write=True) as c:
        c.execute("""INSERT INTO awareness_events(id,source_id,collection_id,item_key,revision,observed_at,
            selected_fields,status) VALUES('new','mail','batch','"item"','2',?,?,'pending')""",
            (stamp(NOW), json.dumps({"title": "补充材料"})))
    await dispatcher._deliver_claim(key, claim.claim_id)
    assert port.calls == [] and not await native.list_native_pending()
    with db._connection_scope(write=True) as c:
        c.execute("UPDATE awareness_events SET status='applied' WHERE id='new'")
    claim = await native.claim_native_delivery(key)
    assert claim is not None and claim.notification_id == key and claim.status == "attempted"
    await dispatcher._deliver_claim(key, claim.claim_id)
    assert len(port.calls) == 1
    assert not await native.verify_followup_delivery(key, channel="windows", claim_id=claim.claim_id)
    assert (await native.get(key)).deliveries[0].status == "accepted"
    dispatcher.close()


async def test_late_native_window_keeps_fulfilled_report_despite_unrelated_change(reviews):
    db, _, _, _ = reviews
    key = await _publish(reviews, fulfilled=True)
    now = NOW + timedelta(hours=1)
    with db._connection_scope(write=True) as c:
        c.execute("UPDATE notifications SET deliver_after=?", (stamp(now),))
        c.execute("UPDATE attentions SET version=version+1")
    service = NotificationService(db, clock=lambda: now, native_enabled=True)
    assert await service.reconcile_native_startup() == 0
    assert (await service.list_native_pending())[0].id == key
    claim = await service.claim_native_delivery(key)
    assert claim is not None and claim.notification_id == key and claim.status == "attempted"
    assert not await service.list_native_pending()
    assert not await NotificationService(db, clock=lambda: now).list_followup_pending()


async def test_wrong_reverse_reference_is_not_treated_as_legacy_history(reviews):
    db, _, _, _ = reviews
    key = await _publish(reviews)
    with db._connection_scope(write=True) as c:
        c.execute("UPDATE notifications SET followup_check_id=NULL WHERE id=?", (key,))
    service = NotificationService(db, clock=lambda: NOW)
    assert not (await service.get(key)).can_reply
    with pytest.raises(FollowupAccessDenied):
        await service.bind_input_link("broken", "personal", key)
    assert await service.get_input_link("broken", "personal") is None
