"""在后台仓储当前事务中核验、追加工作归属，不改变执行和控制状态。"""

from collections.abc import Callable
import json
import sqlite3

from ..personal_tasks.notification_access import Visibility, followup_visible
from .models import BackgroundConflict, BackgroundNotFound
from .schemas import WorkLinks, LinkExecutionInput


type ActorVisibility = Callable[[sqlite3.Connection, str, str], bool]


class BackgroundAccessDenied(PermissionError):
    """当前运行身份无权关联工作。"""


def attention_visible(c: sqlite3.Connection, attention_id: str, visible: Visibility) -> bool:
    from ..awareness.review_queries import source_ids

    row = c.execute("""SELECT e.source_id FROM attentions a
        LEFT JOIN awareness_events e ON e.id=a.fulfilled_event_id
        WHERE a.id=? AND a.owner='personal'""", (attention_id,)).fetchone()
    if not row or (row[0] and not visible(c, row[0])) or not all(
            visible(c, key) for key in source_ids(c, attention_id)):
        return False
    # 来源仍可读不代表派生内容仍可读。建目标、产生当前摘要或确认达成的判断可能参考了其他来源。
    origins = c.execute("""SELECT f.input_json FROM check_attentions ca
        JOIN attentions a ON a.id=ca.attention_id JOIN followup_checks f ON f.id=ca.check_id
        WHERE a.id=? AND f.state='applied' AND f.strategy='awareness'
        AND (f.event_id IN (a.latest_basis,a.fulfilled_event_id) OR ca.before_version IS NULL
             OR (ca.after_version=a.version AND ca.before_version<>ca.after_version))""", (attention_id,))
    return all(_frozen_visible(c, origin, visible) for origin in origins)


def check_visible(c: sqlite3.Connection, check_id: str, visible: Visibility) -> bool:
    row = c.execute("""SELECT f.*,e.source_id FROM followup_checks f
        LEFT JOIN awareness_events e ON e.id=f.event_id WHERE f.id=?""", (check_id,)).fetchone()
    if not row or (row["source_id"] and not visible(c, row["source_id"])):
        return False
    targets = {r[0] for r in c.execute("SELECT attention_id FROM check_attentions WHERE check_id=?", (check_id,))}
    if row["attention_id"]:
        targets.add(row["attention_id"])
    if not all(attention_visible(c, target, visible) for target in targets):
        return False
    if row["notification_id"]:
        return followup_visible(c, row["notification_id"], visible)
    return _frozen_visible(c, row, visible)


def _frozen_visible(c: sqlite3.Connection, row: sqlite3.Row, visible: Visibility) -> bool:
    # 直接核对冻结时读过的来源与旧任务外部事实，不递归展开目标或通知。
    frozen = json.loads(row["input_json"] or "{}")
    if any(s["visible"] and not visible(c, s["id"]) for s in frozen.get("sources", {}).values()):
        return False
    for fact in frozen.get("external_facts", ()):
        if fact["visible"]:
            source = c.execute("SELECT source_id FROM awareness_events WHERE id=?", (fact["event_id"],)).fetchone()
            if not source or not visible(c, source[0]):
                return False
    return True


def authorize_links(c: sqlite3.Connection, links: WorkLinks, actor: str | None,
                    can_read: ActorVisibility | None) -> None:
    if not links.attention_ids and not links.origin_check_id:
        return
    if not actor or actor == "background-default":
        raise BackgroundAccessDenied("工作关联需要前台身份")

    def visible(connection, key):
        return can_read is not None and can_read(connection, actor, key)

    for key in links.attention_ids:
        owner = c.execute("SELECT owner FROM attentions WHERE id=?", (key,)).fetchone()
        if not owner:
            raise BackgroundNotFound("关注不存在")
        if owner[0] != "personal":
            raise BackgroundConflict("关注不属于当前工作区")
        if not attention_visible(c, key, visible):
            raise BackgroundAccessDenied("无权关联此关注")
    if key := links.origin_check_id:
        if not c.execute("SELECT 1 FROM followup_checks WHERE id=?", (key,)).fetchone():
            raise BackgroundNotFound("判断不存在")
        if not check_visible(c, key, visible):
            raise BackgroundAccessDenied("无权关联此判断")
    if isinstance(links, LinkExecutionInput):
        # 后台任务属于本机个人工作区，当前委托及目标轮次已有的归属均须可见。
        if not c.execute("SELECT 1 FROM background_jobs WHERE id=?", (links.job_id,)).fetchone():
            raise BackgroundNotFound("后台任务不存在")
        execution = c.execute("SELECT job_id FROM background_executions WHERE id=?", (links.execution_id,)).fetchone()
        if not execution:
            raise BackgroundNotFound("执行不存在")
        if execution[0] != links.job_id:
            raise BackgroundConflict("执行不属于此后台任务")
        for target, check in c.execute("""SELECT attention_id,check_id FROM awareness_job_links
                WHERE job_id=? AND (execution_id IS NULL OR execution_id=?)""", (links.job_id, links.execution_id)):
            if not (attention_visible(c, target, visible) if target else check_visible(c, check, visible)):
                raise BackgroundAccessDenied("无权关联此委托或执行")


def insert_work_links(c: sqlite3.Connection, job_id: str, execution_id: str | None, links: WorkLinks) -> int:
    rows: list[tuple[str, str | None, str | None, str | None]] = [
        (job_id, execution_id, key, None) for key in links.attention_ids
    ]
    if links.origin_check_id:
        rows.append((job_id, execution_id, None, links.origin_check_id))
    return c.executemany("""INSERT INTO awareness_job_links(job_id,execution_id,attention_id,check_id)
        VALUES(?,?,?,?) ON CONFLICT DO NOTHING""", rows).rowcount
