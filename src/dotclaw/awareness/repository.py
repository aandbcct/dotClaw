"""前台关注命令与查询。外部调用方负责核准可见范围。"""

import asyncio
from datetime import datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
from typing import Literal

from ..assistant.models import AssistantOperation, AssistantOperationResult
from ..assistant.sqlite_repository import SqliteAssistantRepository, SqliteAssistantTransaction
from ..background.work_links import attention_visible, check_visible
from .consent import require_deadline
from ..personal_tasks.notification_access import FollowupAccessDenied
from ..personal_tasks.attention_repository import (
    AttentionConflict, apply_watch_review, change_watch, close_watch, create_watch, require_attention, stamp,
)
from ..personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from .models import (
    AttentionClose, AttentionContext, AttentionCreate, AttentionEvidence, AttentionReceipt, AttentionUpdate,
)


def object_key(source_id: str, item_key: str, category: str) -> str:
    return "object:" + json.dumps([source_id, item_key, category], separators=(",", ":"))


def keywords(text: str) -> set[str]:
    terms = set(re.findall(r"[a-z0-9]+", text.casefold()))
    for phrase in re.findall(r"[\u3400-\u9fff]+", text):
        terms.update(phrase[i:i+2] for i in range(len(phrase)-1))
    return terms


def find_related_checks(c: sqlite3.Connection, event: sqlite3.Row | dict, owner: str, as_of: datetime,
                        visible: set[str], targets: set[str]) -> tuple[dict[str, dict], bool]:
    """用冻结的时间下界重查。提交后才出现的同义候选也能令旧决定过期。"""
    fields = json.loads(event["selected_fields"])
    title = "".join(fields.get("title", "").casefold().split())
    terms = keywords(title + " " + fields.get("text", ""))
    candidates = []
    recent = 0
    rows = c.execute("""SELECT f.id,f.event_id,f.relation_kind,f.decision_json,f.notification_id,
        f.updated_at AS created_at,e.source_id,e.item_key,e.selected_fields,n.superseded_at,n.body AS message,
        json_extract(f.contact_meta_json,'$.purpose') AS purpose,
        NOT EXISTS(SELECT 1 FROM followup_checks x WHERE x.prior_check_id=f.id AND x.state='applied'
                   AND x.relation_kind IN ('update','correction')) AS current
        FROM followup_checks f JOIN awareness_events e ON e.id=f.event_id
        JOIN awareness_sources s ON s.id=e.source_id LEFT JOIN notifications n ON n.id=f.notification_id
        WHERE f.strategy='awareness' AND f.state='applied' AND f.trigger_kind='event' AND e.id<>?
          AND s.owner=? AND (f.updated_at>=? OR (e.source_id=? AND e.item_key=?) OR EXISTS(
              SELECT 1 FROM check_attentions ca JOIN json_each(?) j ON j.value=ca.attention_id
              WHERE ca.check_id=f.id))
        UNION ALL
        SELECT f.id,NULL,f.relation_kind,f.decision_json,f.notification_id,f.updated_at,
            'exploration:'||x.id,x.url,json_object('title',x.title,'text',x.excerpt,'url',x.url),
            n.superseded_at,n.body,json_extract(f.contact_meta_json,'$.purpose'),
            NOT EXISTS(SELECT 1 FROM followup_checks y WHERE y.prior_check_id=f.id AND y.state='applied'
                       AND y.relation_kind IN ('update','correction'))
        FROM followup_checks f JOIN explorations x ON x.id=f.exploration_id
        LEFT JOIN notifications n ON n.id=f.notification_id
        WHERE f.state='applied' AND x.assistant_id='personal' AND x.id<>?
        ORDER BY 6 DESC,1""",
        (event["id"], owner, stamp(as_of-timedelta(days=7)), event["source_id"], event["item_key"],
         json.dumps(sorted(targets)), event["id"]))
    for row in rows:
        if row["source_id"] not in visible or not check_visible(c, row["id"], lambda _, key: key in visible):
            continue
        item = dict(row)
        prior = item["fields"] = json.loads(item.pop("selected_fields"))
        item["summary"] = json.loads(item.pop("decision_json"))["summary"]
        item["current"] = bool(item["current"]) and row["relation_kind"] not in ("same", "older", "conflict")
        item["targets"] = [r[0] for r in c.execute(
            "SELECT attention_id FROM check_attentions WHERE check_id=? ORDER BY attention_id", (row["id"],))]
        direct = bool(row["event_id"] and event["previous_event_id"] == row["event_id"])
        same = (event["source_id"], event["item_key"]) == (row["source_id"], row["item_key"])
        linked = item["current"] and not targets.isdisjoint(item["targets"])
        url = bool(fields.get("url")) and fields["url"] == prior.get("url")
        same_title = bool(title) and title == "".join(prior.get("title", "").casefold().split())
        overlap = len(terms & keywords(prior.get("title", "") + " " + prior.get("text", "")))
        if not (same or linked or url or same_title or overlap):
            if recent >= 3:
                continue
            recent += 1
        candidates.append(((direct, same, linked, url, same_title, overlap), item))
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    return {f"c{i}": item for i, (_, item) in enumerate(candidates[:10], 1)}, len(candidates) > 10


class AttentionRepository:
    def __init__(self, db_path: Path):
        self._db_path = db_path
        self._operations = SqliteAssistantRepository(db_path)

    async def create(self, command: AttentionCreate, context: AttentionContext) -> AttentionReceipt:
        return await self._execute("attention.create", command, context)

    async def update(self, command: AttentionUpdate, context: AttentionContext) -> AttentionReceipt:
        return await self._execute("attention.update", command, context)

    async def close(self, command: AttentionClose, context: AttentionContext) -> AttentionReceipt:
        return await self._execute("attention.close", command, context)

    async def _execute(self, operation: Literal["attention.create", "attention.update", "attention.close"],
                       command: AttentionCreate | AttentionUpdate | AttentionClose,
                       context: AttentionContext) -> AttentionReceipt:
        if not context.operation_key:
            raise ValueError("缺少操作键")
        tool = "builtin.awareness." + operation
        payload = [context.input_message_id, context.goal_index, context.goal_category,
                   command.model_dump(mode="json", exclude_unset=True)]
        digest = sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        check_id = command.basis.check_id
        if check_id and check_id not in context.visible_check_ids:
            raise ValueError("检查依据不可见")
        async with SqliteAssistantTransaction(self._db_path) as c:
            prior = await self._operations.get_operation(context.operation_key, connection=c)
            if prior:
                if ((prior.assistant_id, prior.run_id, prior.call_id, prior.tool_name, prior.arguments_hash)
                        != (context.assistant_id, context.run_id, context.call_id, tool, digest)):
                    raise AttentionConflict("操作键冲突")
                receipt = prior.result.data
                if not isinstance(receipt, AttentionReceipt):
                    raise AttentionConflict("关注回执类型不匹配")
                if not attention_visible(c, receipt.id, lambda _, key: key in context.visible_source_ids):
                    raise FollowupAccessDenied("关注依据已不可见")
                return receipt
            receipt = await asyncio.to_thread(self._change, c, command, context)
            await self._operations.insert_operation(AssistantOperation(
                operation_key=context.operation_key, assistant_id=context.assistant_id, run_id=context.run_id,
                call_id=context.call_id, tool_name=tool, arguments_hash=digest, request_id=None,
                created_at=context.now, result=AssistantOperationResult(
                    operation=operation, outcome="succeeded", data=receipt)), connection=c)
            if receipt.input_message_id:
                await asyncio.to_thread(c.execute, "INSERT INTO attention_inputs VALUES(?,?,?)",
                                        (receipt.id, receipt.input_message_id, context.operation_key))
            return receipt

    @staticmethod
    def _change(c: sqlite3.Connection, command: AttentionCreate | AttentionUpdate | AttentionClose,
                context: AttentionContext) -> AttentionReceipt:
        now = context.now
        check_id = command.basis.check_id
        message_id = context.input_message_id
        event = None
        if check_id:
            if message_id:
                raise ValueError("对话命令须引用本轮原话")
            event = c.execute("""SELECT e.* FROM followup_checks f JOIN awareness_events e ON e.id=f.event_id
                JOIN awareness_sources s ON s.id=e.source_id WHERE f.id=? AND f.state='applied'
                AND s.owner='personal'""", (check_id,)).fetchone()
            if not event or event["source_id"] not in context.visible_source_ids:
                raise ValueError("缺少已核准的检查事件")
        elif not c.execute("""SELECT 1 FROM assistant_turns WHERE assistant_id=? AND run_id=?
                AND user_message_id=? AND phase='active' AND instr(user_text,?)>0""",
                (context.assistant_id, context.run_id, message_id, command.basis.quote)).fetchone():
            raise ValueError("须引用本轮真实用户输入")
        event_id = event["id"] if event else None
        sources = (command.source_ids if isinstance(command, AttentionCreate)
                   else command.patch.source_ids if isinstance(command, AttentionUpdate) else None)
        if sources and not context.visible_source_ids.issuperset(sources):
            raise ValueError("无权关联来源")
        reused = False
        if isinstance(command, AttentionCreate):
            if event:
                if not context.goal_category:
                    raise ValueError("缺少可信目标类别，需先核实候选")
                key = object_key(event["source_id"], event["item_key"], context.goal_category)
            else:
                index = context.goal_index
                if index is None:
                    # 自动序号只在操作重放检查之后、持有写锁时分配。
                    index = 0
                    while c.execute("SELECT 1 FROM attentions WHERE owner='personal' AND goal_key=?",
                                    (f"message:{message_id}:{index}",)).fetchone():
                        index += 1
                key = f"message:{message_id}:{index}"
            values = command.model_dump(exclude={"basis", "until"})
            if message_id:
                user = c.execute("SELECT id,user_text FROM assistant_turns WHERE user_message_id=?", (message_id,)).fetchone()
                text = user["user_text"]
                if re.search(r"如果|假设|别盯|不要|不用|[?？]|上次查到哪|有多远", text) or re.fullmatch(
                        r"(?:继续)?(?:帮我)?(?:盯|看|跟进)(?:一下|着)?[。！]?", text):
                    raise ValueError("普通追问或范围未定，不能建立持续安排")
                monitor = command.until or re.search(r"公告|网页|线路|每天|每周|盯|观察|监控", text)
                if monitor or sources and not ("等结果" in text and command.end_condition == "收到结果"):
                    monitor = True
                    if not sources or not all(c.execute("""SELECT 1 FROM awareness_sources
                            WHERE id=? AND owner='personal' AND status='active'""", (s,)).fetchone() for s in sources):
                        raise ValueError("须先授权对应的持续来源")
                    if (not re.search(r"盯|跟进|观察|关注|等|每天|每周|变更|变化", text)
                            or not keywords(command.goal) & keywords(text)
                            or not re.search(r"提醒|告诉|通知|汇报|报告|等结果", text)):
                        raise ValueError("需明确关注对象与何时联系")
                    if command.until:
                        require_deadline(c, text, command.until, now)
                    elif (command.end_condition not in text
                          or not re.search("收到|发布|结束|完成|出结果|公布", command.end_condition)):
                        raise ValueError("须明确截止时刻或可核实的结束事件")
                    frequency = "daily" if re.search("每天|每日", text) else "weekly" if "每周" in text else "event"
                    if frequency != "event":
                        interval = timedelta(days=1 if frequency == "daily" else 7)
                        first = command.next_check_at or now + interval
                        if first <= now or first > now + interval or command.until and first >= command.until:
                            raise ValueError("请确认截止前的首次检查时间")
                        values["next_check_at"] = first
                    if command.report_at and "变更才" in text:
                        raise ValueError("仅在有变更时联系，不能添加固定汇报")
                    key = f"message:{message_id}:watch:{command.goal}"
            if event:
                values["source_ids"].append(event["source_id"])
            target, reused = create_watch(c, goal_key=key, user=message_id is not None, now=now,
                                          event_id=event_id, **values)
            if message_id and monitor and not reused:
                c.execute("""INSERT INTO work_controls(kind,target,state,version,progress_version,generation,steps)
                    VALUES('attention',?,'assistant',1,1,1,?)""", (target, json.dumps([command.goal])))
                c.execute("INSERT INTO work_consents VALUES('attention',?,?,?,?,?,?,?)", (target, user["id"],
                    text, stamp(command.until) if command.until else None, command.end_condition,
                    json.dumps(sources), frequency))
            summary = "沿用已有关注" if reused else "已建立关注"
        else:
            target = command.id
            row = require_attention(c, target, command.expected_version, "watch")
            if not attention_visible(c, target, lambda _, key: key in context.visible_source_ids):
                raise FollowupAccessDenied("关注依据已不可见")
            if isinstance(command, AttentionUpdate):
                if c.execute("SELECT 1 FROM work_controls WHERE attention_id=? AND state!='assistant'", (target,)).fetchone():
                    raise ValueError("接管期间请通过单项进度操作")
                if (command.patch.model_fields_set & {"source_ids", "end_condition", "status", "goal", "next_check_at", "report_at"}
                        and c.execute("SELECT 1 FROM work_consents WHERE kind='attention' AND target=?", (target,)).fetchone()):
                    raise ValueError("持续范围变动须停止原安排后重新明确授权")
                change_watch(c, row, command.patch, now=now, input_message_id=message_id, event_id=event_id)
                summary = "已更新 " + "、".join(sorted(command.patch.model_fields_set))
            elif message_id:
                close_watch(c, row, now, message_id)
                summary = command.reason
            else:
                assert check_id is not None
                apply_watch_review(c, target, command.expected_version, AttentionEvidence(
                    now=now, event_id=event_id, check_id=check_id, summary=command.reason), fulfilled=True)
                summary = "已登记达成依据"
        result = c.execute("SELECT version,status FROM attentions WHERE id=?", (target,)).fetchone()
        return AttentionReceipt(id=target, version=result["version"], status=result["status"], summary=summary,
                                input_message_id=message_id, check_id=check_id, reused=reused)

    def get(self, id: str, *, visible_source_ids: frozenset[str] = frozenset()) -> dict:
        with SqlitePersonalTaskRepository(self._db_path)._connection_scope(snapshot=True) as c:
            row = c.execute("SELECT * FROM attentions WHERE id=? AND owner='personal'", (id,)).fetchone()
            if not row:
                raise AttentionConflict(id)
            return self._detail(c, row, visible_source_ids)

    def list(self, *, task_id: str | None = None, source_id: str | None = None,
             status: Literal["active", "stopped"] | None = None, query: str | None = None,
             cursor: str | None = None, visible_source_ids: frozenset[str] = frozenset()) -> dict:
        if source_id and source_id not in visible_source_ids:
            raise ValueError("来源不可见")
        with SqlitePersonalTaskRepository(self._db_path)._connection_scope(snapshot=True) as c:
            rows = c.execute("""SELECT * FROM attentions a WHERE owner='personal'
                AND (:task IS NULL OR task_id=:task) AND (:status IS NULL OR status=:status)
                AND (:source IS NULL OR EXISTS (SELECT 1 FROM attention_sources s
                    WHERE s.attention_id=a.id AND s.source_id=:source))
                AND (:cursor IS NULL OR id>:cursor) ORDER BY id""",
                dict(task=task_id, status=status, source=source_id, cursor=cursor))
            items = []
            for row in rows:
                item = self._detail(c, row, visible_source_ids)
                if query and not any(query.casefold() in (item[k] or "").casefold()
                                     for k in ("goal", "progress_summary", "waiting_for", "expected_result")):
                    continue
                if len(items) == 20:
                    return {"items": items, "cursor": items[-1]["id"]}
                items.append(item)
            return {"items": items, "cursor": None}

    @staticmethod
    def _detail(c: sqlite3.Connection, row: sqlite3.Row, visible: frozenset[str]) -> dict:
        result = dict(row)
        result["checkpoints"] = json.loads(result.pop("checkpoints_json"))
        result.pop("source_json")
        sources = {r[0] for r in c.execute(
            "SELECT source_id FROM attention_sources WHERE attention_id=?", (row["id"],))}
        result["source_ids"] = sorted(visible & sources)
        result["history"] = [dict(r) for r in c.execute("""SELECT input_message_id,operation_key
            FROM attention_inputs WHERE attention_id=? ORDER BY rowid DESC LIMIT 10""", (row["id"],))]
        if not attention_visible(c, row["id"], lambda _, key: key in visible):
            for name in ("progress_summary", "latest_basis", "fulfilled_event_id", "stop_basis",
                         "waiting_for", "expected_result", "next_action_reason", "review_basis"):
                result[name] = None
            for node in result["checkpoints"]:
                if node["kind"] == "review":
                    node["purpose"] = "原复查依据不可用"
            if row["goal_key"].startswith("object:"):
                result["goal"] = result["end_condition"] = None
            result["basis_status"] = "unavailable"
        result.pop("goal_key")
        return result
