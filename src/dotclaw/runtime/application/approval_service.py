"""审批记录创建与消费服务。"""

from __future__ import annotations

import uuid
from dataclasses import replace

from ..domain.facts import ApprovalRecord, ApprovalStatus, utc_now_iso
from ..domain.scope import RunScope
from .ports import ApprovalRepository


class ApprovalService:
    """将审批 ID 与等待中的 Run 建立唯一且可消费的关联。"""

    def __init__(self, repository: ApprovalRepository) -> None:
        """绑定审批持久化端口。"""
        self._repository: ApprovalRepository = repository

    async def create(self, run_id: str, scope: RunScope, approval_id: str | None) -> ApprovalRecord:
        """创建待处理审批记录；工具未指定 ID 时生成新的标识。"""
        record: ApprovalRecord = ApprovalRecord(
            approval_id=approval_id or uuid.uuid4().hex,
            run_id=run_id,
            scope=scope,
            status=ApprovalStatus.PENDING,
            created_at=utc_now_iso(),
        )
        await self._repository.create(record)
        return record

    async def find_pending(self, approval_id: str) -> ApprovalRecord | None:
        """读取待处理审批记录，仅用于协调器定位对应 Session 租约。"""
        record: ApprovalRecord | None = await self._repository.load(approval_id)
        if record is None or record.status is not ApprovalStatus.PENDING:
            return None
        return record

    async def find(self, approval_id: str) -> ApprovalRecord | None:
        """读取审批记录，包括已持久化决议，供恢复核对身份。"""
        return await self._repository.load(approval_id)

    async def ensure_projection(self, record: ApprovalRecord) -> None:
        """幂等委托审批投影；不在服务层产生或改变决议。"""
        if record.status is ApprovalStatus.CONSUMED and record.decision is None:
            # 失效只消费原待批记录。断电后若已消费，重复投影只核对原事实。
            current = await self._repository.load(record.approval_id)
            if current == record:
                return
            if current != replace(record, status=ApprovalStatus.PENDING):
                raise ValueError("失效审批与原待批记录不一致")
            if await self._repository.consume(record.approval_id) != record:
                raise ValueError("审批在失效提交期间已变化")
            return
        await self._repository.ensure(record)

    async def consume(self, approval_id: str) -> ApprovalRecord | None:
        """原子消费审批记录，防止重复恢复同一 Run。"""
        return await self._repository.consume(approval_id)
