"""统一工作入口，查询只读，动作只在已有业务对象上受理一次。"""

import asyncio
from datetime import UTC, datetime
from hashlib import sha256
import json

from ..assistant.models import AssistantOperation, AssistantOperationResult, WorkReceipt
from ..assistant.sqlite_repository import AssistantRequestConflict, SqliteAssistantRepository, SqliteAssistantTransaction
from ..personal_tasks.attention_repository import close_watch, stamp
from ..personal_tasks.notification_access import FollowupAccessDenied
from ..personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from .collector import Collector
from .mapping import SourceConfig, validate_binding
from .reports import ReportService
from .review_store import ReviewStore
from .sources import SourceService, SourceStop
from .work import WorkView, can_retry_check


class WorkService:
    def __init__(self, sources: SourceService, reports: ReportService, reviews: ReviewStore, collector: Collector):
        self.sources = sources
        self.reports = reports
        self.reviews = reviews
        self.collector = collector
        self.db = SqlitePersonalTaskRepository(sources.db_path)
        self.operations = SqliteAssistantRepository(sources.db_path)

    def page(self, group=None, key=None, **filters):
        with self.db._connection_scope(snapshot=True) as c:
            return WorkView(c, self.reports).page(group, key, **filters)

    def detail(self, kind, key):
        with self.db._connection_scope(snapshot=True) as c:
            return WorkView(c, self.reports).detail(kind, key)

    async def change(self, kind, key, action, request_id, expected):
        operation = {"source": "sources", "check": "checks", "attention": "attention"}[kind] + "." + action
        op_key = "web-awareness:" + request_id
        digest = sha256(json.dumps([operation, key, expected]).encode()).hexdigest()
        async with SqliteAssistantTransaction(self.sources.db_path) as c:
            view = WorkView(c, self.reports)
            row = await asyncio.to_thread(view.require, kind, key)
            # 同范围的其他授权可以查阅，但不能代替登记者修改其读取安排。
            if kind == "source" and not self.reports.can_manage(row):
                raise FollowupAccessDenied("无权管理当前读取安排")
            prior = await self.operations.get_operation(op_key, connection=c)
            if prior:
                if (prior.origin, prior.assistant_id, prior.tool_name, prior.arguments_hash) != (
                        "web", "personal", operation, digest):
                    raise AssistantRequestConflict("请求标识已用于其他操作")
                receipt = prior.result.data
                if not isinstance(receipt, WorkReceipt):
                    raise AssistantRequestConflict("工作回执类型不匹配")
                if receipt.new_check_id and not await asyncio.to_thread(view.allowed, "check", receipt.new_check_id):
                    raise FollowupAccessDenied("重试依据已不可见")
                return receipt
            now = datetime.now(UTC)
            receipt = await asyncio.to_thread(self._apply, view, row, kind, action, expected, op_key, now)
            await self.operations.insert_operation(AssistantOperation(
                operation_key=op_key, assistant_id="personal", origin="web", tool_name=operation,
                run_id=None, call_id=None, request_id=request_id, arguments_hash=digest, created_at=now,
                result=AssistantOperationResult(operation=operation, outcome="succeeded", data=receipt)), connection=c)
        if operation == "sources.retry":
            await self.collector.wake()
        return receipt

    def _apply(self, view, row, kind, action, expected, op_key, now):
        c, key = view.c, row["id"]
        if expected != row["attempt" if kind == "check" else "version"]:
            raise AssistantRequestConflict("对象版本或尝试号已改变，请刷新后重试")
        affected = [key]
        replacement = None
        if kind == "check":
            if not can_retry_check(row):
                raise AssistantRequestConflict("仅能重试已停止自动重试的感知判断")
            try:
                check = self.reviews.retry_in_connection(c, key, now)
            except ValueError as exc:
                raise AssistantRequestConflict("重试条件已改变，请刷新依据") from exc
            if not view.allowed("check", check.id):
                raise FollowupAccessDenied("新的判断依据不可见")
            replacement = check.id
            affected.append(replacement)
            status = check.state.value
        elif kind == "attention":
            if row["kind"] != "watch" or row["status"] != "active":
                raise AssistantRequestConflict("仅可关闭进行中的独立关注，事务进度请使用事务入口")
            close_watch(c, row, now, op_key)
            status = "stopped"
        elif action == "stop":
            if row["status"] == "stopped":
                raise AssistantRequestConflict("来源已停止")
            command = SourceStop(id=key, expected_version=expected)
            self.sources._change(c, "personal-assistant", command, now)
            status = "stopped"
        else:
            if not view.can_retry_source(row):
                raise AssistantRequestConflict("不可重试，请检查失败状态、在途检查、冷却时间和同步位置")
            config = SourceConfig.model_validate_json(row["config_json"])
            validate_binding(config, self.sources.reader.describe("personal-assistant", row["grant_id"]))
            # 重试只重排失败的这次读取，保留原位置、覆盖缺口以及最后成功时间。
            status = "active" if row["last_success"] else "baselining"
            c.execute("""UPDATE awareness_sources SET status=?,next_due=?,updated_at=?,version=version+1,
                last_error=NULL WHERE id=?""", (status, stamp(now), stamp(now), key))
        return WorkReceipt(id=key, action=action, status=status, affected_ids=affected, new_check_id=replacement)
