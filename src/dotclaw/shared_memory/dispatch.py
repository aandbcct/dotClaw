"""沿终态运行摘要接手投递，内存只调度当前待办。"""

import asyncio
from dataclasses import replace
from datetime import datetime
import logging
import sqlite3
import time

from ..runtime.domain.facts import AgentRun
from ..runtime.domain.state import RunOutcome
from ..tools.base import ToolExecutionContext
from .capture import auto_request_id, build_auto, denied_spans, pending_writes, rebuild_write
from .delivery import deliver
from .port import HubError
from .use import MemoryInputError, MemoryUse, visible_memory

logger = logging.getLogger(__name__)


class MemoryDispatch:
    """每个运行只有一个发送者。持锁登记和回写，网络期间允许删除原会话。"""

    def __init__(self, use: MemoryUse, runs, coordinator, sessions, history, executor):
        self.use = use
        self.executor = executor
        self.runs = runs
        self.coordinator = coordinator
        self.sessions = sessions
        self.history = history
        self._active = {}
        self._due = {}
        self._closed = False

    def wake(self, run: AgentRun, *, recovering=False) -> None:
        if not run.memory or not run.memory.get("session") or not run.state.is_ended():
            return
        entries = run.memory.get("delivery")
        if entries is not None and not any(
            item.get("retryable") or item["status"] in ("unknown", "pending", "running")
            for item in entries
        ):
            return
        self._start((run.scope, run.run_id), recovering)

    async def recover(self, ended=None) -> None:
        """宿主启动沿用运行恢复遍历，手动恢复时才另读摘要。"""
        for run in ended if ended is not None else await self.runs.list_runs():
            self.wake(run, recovering=True)

    def _start(self, key, recovering=False, now=None):
        if self._closed or key in self._active:
            return
        self._due.pop(key, None)
        self._active[key] = asyncio.create_task(self._drive(key, recovering, now))

    def tick(self, *, now=None) -> None:
        now = time.time() if now is None else now
        for key, due in tuple(self._due.items()):
            if due <= now:
                self._start(key, now=now)

    def connected(self) -> None:
        """只唤醒离线积压及上次可重试失败的运行，普通轮询不会重排失败项。"""
        for key in tuple(self._due):
            self._start(key, recovering=True)

    async def reconnect(self) -> None:
        await self.use.hub.connect()
        self.connected()

    async def drain(self) -> None:
        while self._active:
            await asyncio.gather(*self._active.values())

    async def close(self) -> None:
        self._closed = True
        await self.drain()

    async def _projection(self, run, messages):
        """只承认已经提交的原始对话，过后删除或改写不能继续自动提交旧内容。"""
        if run.projection_session_id:
            session = await self.sessions.load(run.projection_session_id)
            conversation = next((c for c in session.conversations if run.run_id in c.agent_run_ids), None) if session else None
            if conversation is None:
                return None
            user, answer, ended = conversation.user_query, conversation.final_answer, run.ended_at
        else:
            turn = await self.history.find_turn(run.scope.owner_id, run_id=run.run_id)
            if not turn or turn.phase != "ended" or turn.user_message_id != run.input_message_id:
                return None
            user, answer, ended = turn.user_text, turn.assistant_text, turn.finished_at
        texts = {m.message_id: m.content for m in messages}
        if texts.get(run.input_message_id) != user or texts.get(run.final_message_id) != answer:
            return None
        return int(datetime.fromisoformat(ended).timestamp())

    async def _register(self, key, recovering):
        scope, _ = key
        async with self.coordinator.terminal_update(scope):
            if (await self.runs.has_pending_success_commit(*key)
                    or await self.runs.has_pending_cancellation_commit(*key)):
                self._due[key] = time.time() + 15
                return
            run = await self.runs.load_run(*key)
            if not run or not run.state.is_ended():
                return
            entries = run.memory.get("delivery")
            if entries is None:
                ledger = await self.runs.load_tool_ledger(*key)
                if ledger and ledger.pending_projection:
                    self._due[key] = time.time() + 15
                    return
                messages = await self.runs.load_messages(*key)
                entries = pending_writes(run, messages, ledger) if ledger else []
                for entry in entries:
                    if entry["status"] in ("pending", "running") and not recovering:
                        entry["retry_at"] = time.time() + 15
                if run.memory["auto"] and run.state.outcome() is RunOutcome.COMPLETED:
                    auto = {"mode": "auto", "request_id": auto_request_id(run), "status": "unknown", "sent": False}
                    for message in messages:
                        if message.message_id == run.final_message_id:
                            auto["answer_redactions"] = self.use.redactions(message.content)
                            break
                    try:
                        if ledger and (spans := denied_spans(self.use, run, messages, ledger)):
                            auto["denied_spans"] = spans
                    except MemoryInputError:
                        auto.update(status="stopped", reason="denied_unlocated")
                        logger.warning("拒批指令无法定位，本轮停止自动交接，运行 %s", run.run_id)
                    entries.append(auto)
                run = replace(run, memory={**run.memory, "delivery": entries})
                await self.runs.save_run(run)
            return run

    async def _replace(self, run, item, updated):
        entries = list(run.memory["delivery"])
        for i, existing in enumerate(entries):
            if existing.get("request_id") == item["request_id"]:
                entries[i] = updated
                await self.runs.save_run(replace(run, memory={**run.memory, "delivery": entries}))
                return True
        return False

    async def _send(self, key, run, entry, recovering):
        sent = entry["sent"]

        async def before_submit():
            # 只有确定要发送正文时才还原；查号期间会话可能已被删除。
            nonlocal sent
            async with self.coordinator.terminal_update(key[0]):
                latest = await self.runs.load_run(*key)
                if latest is None:
                    raise MemoryInputError("原会话已移除")
                if "redactions" not in latest.memory:
                    raise HubError("redaction_unknown")
                messages = await self.runs.load_messages(*key)
                if entry["mode"] == "auto":
                    finished = await self._projection(latest, messages)
                    if finished is None:
                        raise MemoryInputError("缺少原始对话")
                    visible, _ = await visible_memory(self.runs, latest, messages)
                    request = build_auto(
                        self.use, latest, messages, finished_at=finished, visible=visible,
                        denied_spans=entry.get("denied_spans"),
                        answer_redactions=entry["answer_redactions"],
                    )
                else:
                    if latest.projection_session_id:
                        if await self.sessions.load(latest.projection_session_id) is None:
                            raise MemoryInputError("原会话已移除")
                    elif await self.history.find_turn(latest.scope.owner_id, run_id=latest.run_id) is None:
                        raise MemoryInputError("原始轮次已移除")
                    ledger = await self.runs.load_tool_ledger(*key)
                    name = "builtin.memory.change"
                    if name not in self.executor.granted_tool_names(latest.agent_id):
                        raise HubError("unauthorized")
                    context = ToolExecutionContext(agent_id=latest.agent_id, scope=latest.scope)
                    request = rebuild_write(
                        self.use, latest, messages, ledger, entry,
                        require_approval=self.executor.requires_approval(name, context),
                    )
                if not sent:
                    sent = await self._replace(latest, entry, {**entry, "sent": True})
                    if not sent:
                        raise MemoryInputError("原投递已移除")
                return request

        try:
            receipt = await deliver(
                self.use.hub, self.use.config, run.memory["target"], entry["request_id"], sent=sent,
                cancelled=run.state.outcome() is RunOutcome.CANCELLED, retry_failed=recovering,
                before_submit=before_submit,
            )
        except MemoryInputError:
            return {**entry, "status": "stopped", "retryable": False, "reason": "source_missing"}
        except HubError as exc:
            if not exc.retryable:
                return {**entry, "status": "stopped", "retryable": False, "reason": exc.code}
            status = "unknown"
        else:
            status = receipt.status
            if status == "done":
                if entry["mode"] == "auto":
                    return {"mode": "auto", "status": "done"}
                return {"mode": entry["mode"], "status": "done", "ref": entry["ref"],
                        "request_id": entry["request_id"], "outcome": receipt.result.outcome}
            if status == "failed":
                return {**entry, "sent": sent, "status": status, "retryable": receipt.retryable}
        attempts = entry.get("attempts", 0) + 1
        return {**entry, "sent": sent, "status": status, "attempts": attempts,
                "retry_at": time.time() + 15 * 2 ** min(attempts - 1, 3)}

    async def _drive(self, key, recovering, now):
        try:
            run = await self._register(key, recovering)
            if run is None:
                return
            due = []
            for item in run.memory["delivery"]:
                if item["status"] in ("done", "stopped"):
                    continue
                if item["status"] == "failed":
                    if not item.get("retryable"):
                        continue
                    if not recovering:
                        due.append(float("inf"))
                        continue
                if not recovering and item.get("retry_at", 0) > (now or time.time()):
                    due.append(item["retry_at"])
                    continue
                updated = await self._send(key, run, item, recovering)
                async with self.coordinator.terminal_update(key[0]):
                    latest = await self.runs.load_run(*key)
                    if not latest or not await self._replace(latest, item, updated):
                        return
                if updated["status"] == "failed":
                    if updated.get("retryable"):
                        due.append(float("inf"))
                elif updated["status"] in ("unknown", "pending", "running"):
                    due.append(updated["retry_at"])
            if due:
                self._due[key] = min(due)
        except (OSError, sqlite3.Error, RuntimeError, ValueError) as exc:
            logger.error("记忆交接未完成，运行 %s，错误类型 %s", key[1], type(exc).__name__)
            self._due[key] = time.time() + 15
        finally:
            self._active.pop(key, None)
