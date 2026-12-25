"""隔离运行PA6 M01–M12真实模型验收，保留原始证据，不触及正式数据。"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
import hashlib
import json
import logging
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
from time import perf_counter
from uuid import uuid4
import yaml

ROOT = Path(__file__).resolve().parents[1]
# 两个时点读取同一组表，关闭后只读取证，不做业务补偿。
SNAPSHOT_TABLES = ("assistant_history_state", "assistant_episodes", "assistant_turns", "assistant_history_fragments", "assistant_topics", "assistant_topic_sources", "assistant_topic_summaries", "assistant_history_batches", "assistant_history_corrections", "assistant_history_operations", "assistant_turn_work_refs", "assistant_input_links", "personal_tasks", "task_followups", "notifications", "notification_members", "background_jobs", "background_executions", "background_artifacts")
sys.path.insert(0, str(ROOT / "src"))

from dotclaw.bootstrap.application_host import ApplicationHost
from dotclaw.config import load_config, load_router_config
from dotclaw.assistant.history.prompts import ORGANIZER_PROMPT, PROMPT_VERSION
from dotclaw.assistant.history.fragments import count_tokens
from dotclaw.assistant.history.models import HistoryReadQuery, HistoryTarget
from dotclaw.background.models import SourceEntry, SourceRef
from dotclaw.background.schemas import CreateJobInput, ScheduleInput
from dotclaw.personal_tasks.followup_models import FollowupCheckpointInput, FollowupNodeKind, FollowupSetInput, FollowupSource, FollowupSourceKind
from dotclaw.runtime.application import engine as engine_module
from dotclaw.runtime.application.dto import LLMOutputKind


def prepare_config(root: Path, model: str | None = None):
    """复制配置和身份，所有可写数据均定位到调用方的独立临时目录。"""
    config = load_config(ROOT / "config.yaml")
    root.mkdir(parents=True, exist_ok=True)
    (root / "sessions").mkdir(exist_ok=True)
    shutil.copytree(ROOT / ".dotclaw" / "agentConfig", root / ".dotclaw" / "agentConfig", dirs_exist_ok=True)
    shutil.copyfile(ROOT / "model_router_config.yaml", root / "model_router_config.yaml")
    router_file = root / "model_router_config.yaml"
    router = yaml.safe_load(router_file.read_text(encoding="utf-8"))
    if model:
        if model not in router["models"]:
            raise ValueError("指定模型不在现有配置中")
        for purpose in ("chat", "context_compaction"):
            router.setdefault("purposes", {}).setdefault(purpose, {})["priority"] = [{"model": model, "priority": 1}]
        config.background.model_id = model
    router_file.write_text(yaml.safe_dump(router, allow_unicode=True, sort_keys=False), encoding="utf-8")
    config.session.directory = str(root / "sessions")
    config.runtime.directory = str(root / "runtime")
    config.personal_tasks.database_path = str(root / "assistant.sqlite3")
    config.personal_tasks.followup_enabled = False
    config.personal_tasks.native_notifications_enabled = False
    config.background.workspace_root = str(root / "workspace")
    config.tools.policy.workspace_root = str(root / "workspace")
    config.tools.policy.rules.update({"workspace.read": "allow", "workspace.write": "allow", "assistant.read": "allow", "assistant.write": "allow", "network.http": "deny", "process.exec": "deny", "mcp.call": "deny"})
    config.tools.unattended_allow_profiles = ["workspace.read", "workspace.write", "assistant.read", "assistant.write"]
    config.tools.mcp_enabled = False
    config.skills.enabled = False
    config.shared_memory = None
    config.knowledge.db_path = str(root / "knowledge" / "knowledge.db")
    config.scheduler.enabled = False
    config.eval.dataset_directory = str(root / "datasets")
    config.debug.level = "WARNING"
    config.debug.log_file = str(root / "host.log")
    config.journal.trace_dir = str(root / "traces")
    config.journal.snapshot_dir = str(root / "snapshots")
    config.journal.console = False
    return config


class EvidenceLLM:
    """真实LLM代理的取证包装器，不生成或替换任何模型响应。"""

    def __init__(self, actual, calls, redact):
        self.actual = actual
        self.calls = calls
        self.redact = redact

    def __getattr__(self, name):
        return getattr(self.actual, name)

    async def chat(self, *args, **kwargs):
        start = perf_counter()
        call = {"kind": "chat", "model": kwargs.get("model"), "purpose": kwargs.get("purpose", "chat"), "allow_fallback": kwargs.get("allow_fallback", True), "retry_count": kwargs.get("retry_count"), "timeout_seconds": kwargs.get("timeout_seconds"), "first_chunk_s": None,
            "usage": None, "tool_calls": [], "response": "", "available_tools": [tool.name for tool in (kwargs.get("tools") or [])]}
        # 只记录本脚本合成隔离语料；保存前先脱敏，与同一逻辑调用的响应和用量关联。
        messages = kwargs["messages"] if "messages" in kwargs else args[0]
        call["messages"] = self.redact([asdict(message) for message in messages])
        self.calls.append(call)
        try:
            async for chunk in self.actual.chat(*args, **kwargs):
                if call["first_chunk_s"] is None:
                    call["first_chunk_s"] = perf_counter() - start
                call["tool_calls"].extend({"id": tool.id, "name": tool.name, "arguments": tool.arguments} for tool in chunk.tool_calls)
                call["response"] += "".join(delta.content for delta in chunk.text_deltas if delta.kind.value == "response")
                if chunk.usage is not None:
                    call["usage"] = {"input_tokens": chunk.usage.input_tokens, "output_tokens": chunk.usage.output_tokens}
                yield chunk
        except Exception as error:
            call["error_type"] = type(error).__name__
            raise
        finally:
            call["duration_s"] = perf_counter() - start

    async def embed(self, texts, **kwargs):
        start = perf_counter()
        call = {"kind": "embedding", "model": kwargs.get("model"), "texts": len(texts), "dimensions": kwargs.get("dimensions")}
        self.calls.append(call)
        try:
            return await self.actual.embed(texts, **kwargs)
        except Exception as error:
            call["error_type"] = type(error).__name__
            raise
        finally:
            call["duration_s"] = perf_counter() - start


class OutputEvidence:
    """记录真实Runtime返回的首字延迟，正常消费全部流式输出。"""

    def __init__(self):
        self.start = perf_counter()
        self.first_response_s = None

    async def on_run_accepted(self, event):
        pass

    async def emit(self, event):
        if event.kind is LLMOutputKind.RESPONSE_DELTA and self.first_response_s is None:
            self.first_response_s = perf_counter() - self.start


class ModelCase:
    """一个剧本一次重复的全套隔离宿主、时钟和证据。"""

    def __init__(self, name: str, repetition: int, out: Path, model: str | None = None):
        self.name = name
        self.selected_model = model
        self.root = Path(tempfile.mkdtemp(prefix=f"pa6-{name}-{repetition}-"))
        self.out = out / f"{name}-{repetition}-{datetime.now(UTC):%Y%m%dT%H%M%S}"
        self.out.mkdir(parents=True)
        self.clock = datetime(2026, 12, 9, 1, tzinfo=UTC)
        self.calls = []
        self.attempts = []
        self.searches = []
        self.evidence_phases = {}
        self.shutdown_completed_at = None
        self.attempt_handler = None
        self.turns = []
        self.checks = {}
        self.aliases = {}
        self.host = None
        self.secrets = [provider.api_key for provider in load_router_config(ROOT / "model_router_config.yaml").providers.values()]
        self.saved_now = engine_module.utc_now_iso

    def write(self, name, value):
        text = json.dumps(value, ensure_ascii=False, indent=2, default=str)
        for secret in self.secrets:
            if secret and len(secret) > 4:
                text = text.replace(secret, "[REDACTED]")
        (self.out / name).write_text(text, encoding="utf-8")

    def redact(self, value):
        text = json.dumps(value, ensure_ascii=False, default=str)
        for secret in self.secrets:
            if secret and len(secret) > 4:
                text = text.replace(secret, "[REDACTED]")
        return json.loads(text)

    async def start(self):
        try:
            config = prepare_config(self.root, self.selected_model)
            self.host = ApplicationHost(config, self.root)
            await self.host.initialize()
        finally:
            # 私有路由仅供宿主加载；即使初始化失败也立即删除临时凭据副本。
            (self.root / "model_router_config.yaml").unlink(missing_ok=True)
        for task_name in ("_assistant_tick_task", "_assistant_history_tick_task"):
            task = getattr(self.host, task_name)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            setattr(self.host, task_name, None)
        # 独立进程中仅收集生产代理已有结构化事件，保留实际重试和降级，绝不改路由行为。
        self.attempt_logger = logging.getLogger("dotclaw.llm")
        self.saved_log_level = self.attempt_logger.level
        self.attempt_handler = logging.Handler()
        self.attempt_handler.emit = lambda record: self.attempts.append({"event": record.getMessage().split(" ", 1)[0], **json.loads(record.getMessage().split(" ", 1)[1])}) if record.getMessage().startswith(("llm.call.started ", "llm.call.finished ", "llm.call.failed ")) else None
        self.attempt_logger.addHandler(self.attempt_handler)
        self.attempt_logger.setLevel(logging.INFO)
        actual = self.host._llm_proxy
        self.secrets = [p.api_key for p in actual.router_config.providers.values()]
        self.host._llm_proxy = EvidenceLLM(actual, self.calls, self.redact)
        # 真实适配器字段实际名在启动后核对，避免包装器未接入却报告调用次数。
        port = self.host._runtime_services.engine._llm_port
        for key, value in vars(port).items():
            if value is actual:
                setattr(port, key, self.host._llm_proxy)
        self.host.assistant_history_service._llm = self.host._llm_proxy
        actual_search = self.host.assistant_history_service.search

        async def record_search(query, context=None):
            # 包装真实搜索以计数和计时，不更改查询、排序、返回或异常。
            start = perf_counter()
            record = {"query": self.redact(query.model_dump(mode="json"))}
            self.searches.append(record)
            try:
                result = await actual_search(query, context)
                record.update(items=len(result.items), truncated=result.truncated)
                return result
            except Exception as error:
                record["error_type"] = type(error).__name__
                raise
            finally:
                record["duration_s"] = perf_counter() - start

        self.host.assistant_history_service.search = record_search
        self.host.assistant_entry_service._clock = lambda: self.clock
        self.host.assistant_service._clock = lambda: self.clock
        self.host.assistant_history_organizer._clock = lambda: self.clock
        self.host.assistant_history_service._clock = lambda: self.clock
        self.host._notification_service._clock = lambda: self.clock
        self.host._followup_service._clock = lambda: self.clock
        self.host._personal_task_service._clock = lambda: self.clock
        engine_module.utc_now_iso = lambda: self.clock.isoformat(timespec="microseconds").replace("+00:00", "Z")
        self.model = self.host._llm_proxy.preferred_model("chat")
        self.encoding = self.host.router_config.models[self.model].tokenizer_encoding
        self.write("configuration.json", {"model": self.model, "provider": self.host.router_config.models[self.model].provider,
            "remote_model_id": self.host.router_config.models[self.model].model_id,
            "reasoning_mode": self.host.router_config.models[self.model].reasoning.mode,
            "model_configuration": asdict(self.host.router_config.models[self.model]),
            "request_parameters": self.host.router_config.defaults.parameters,
            "window": self.host.router_config.models[self.model].context_window, "tokenizer": self.encoding,
            "identity_sha256": hashlib.sha256((self.root / ".dotclaw/agentConfig/personal-assistant.yaml").read_bytes()).hexdigest(),
            "runtime_root": str(self.root), "clock": str(self.clock),
            "model_fallback": self.host.assistant_entry_service._profile.allow_model_fallback,
            "provider_retry": {key: asdict(value.retry) for key, value in self.host.router_config.providers.items()},
            "router_defaults": asdict(self.host.router_config.defaults),
            "purpose_priorities": {key: asdict(value) for key, value in self.host.router_config.purposes.items()},
            "background_model_id": config.background.model_id,
            "default_model_changed": self.selected_model is not None,
            "router_sha256": hashlib.sha256((ROOT / "model_router_config.yaml").read_bytes()).hexdigest(),
            "script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "source_sha256": {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in sorted((ROOT / "src/dotclaw/assistant/history").glob("*.py"))},
            "harness_time_limits_s": {"foreground_turn": 240, "organizer_total": 1200, "organizer_tick": 180, "organizer_driver": 240, "background_fixture": 300, "close": 30},
            "provider_sdk_http_attempts": "未捕获；provider-attempts只记录生产代理实际调用客户端的次数",
            "input_capture": "仅合成隔离fixture；每逻辑chat调用保存脱敏后的实际messages，不采集真实用户对话",
            "organizer_prompt_version": PROMPT_VERSION, "organizer_prompt_sha256": hashlib.sha256(ORGANIZER_PROMPT.encode()).hexdigest(),
            "isolation": "独立临时DB/运行/文件目录；外部网络工具、进程、MCP、通知和定时调度关闭；LLM网络保留真实配置"})
        # 客户端已加载配置；取证目录不复制含凭据的路由原文。
        (self.root / "model_router_config.yaml").unlink(missing_ok=True)

    def rows(self, sql, params=()):
        with self.host.assistant_entry_service._history.connection_scope() as connection:
            return [dict(row) for row in connection.execute(sql, params)]

    async def send(self, content, *, notification=None):
        input_file = len(self.turns) + 1
        (self.out / f"input-{input_file:02}.txt").write_text(content, encoding="utf-8")
        port = OutputEvidence()
        async with asyncio.timeout(240):
            accepted = await self.host.assistant_entry_service.accept(content, str(uuid4()), reply_to_notification_id=notification)
            result = await self.host.assistant_entry_service.drive(accepted.run_id, port)
            approvals = 0
            while result.state.is_waiting_approval():
                approvals += 1
                if approvals > 4:
                    raise RuntimeError("approval_limit")
                # 只批准规格中用户明确要求的业务动作，讨论或只读准备不能代授权。
                authorized = (self.name == "M04" and content == "公司那份。") or (self.name == "M10" and content == "基于上次那份季度报告，继续整理成一页摘要，作为新的后台工作。") or (self.name == "M11" and content == "这件事已经完成，不用再跟进了。")
                self.write(f"approval-{len(self.turns) + 1:02}-{approvals}.json", {"approval_id": result.approval_id, "approved": authorized, "user_input": content})
                result = await self.host._runtime_services.coordinator.resolve_approval(result.approval_id, authorized, port)
                await self.host.assistant_entry_service.reconcile(accepted.run_id)
        turn = await self.host.assistant_entry_service._history.get_turn("personal", accepted.turn_id)
        run = await self.host.run_repository.find_run(accepted.run_id)
        ledger = await self.host.run_repository.load_tool_ledger(run.scope, run.run_id)
        calls = [{"name": record.call.name, "arguments": record.call.arguments, "result": record.result.output if record.result else None} for record in ledger.calls] if ledger else []
        evidence = {"turn_id": turn.id, "run_id": run.run_id, "episode_id": turn.episode_id, "input": content,
            "answer": turn.assistant_text, "outcome": turn.outcome, "error_code": turn.error_code, "error_message": turn.error_message,
            "runtime_error": {"code": result.error.code.value, "message": result.error.message} if result.error else None,
            "first_response_s": port.first_response_s, "duration_s": perf_counter() - port.start, "statistics": run.statistics.to_dict(), "calls": calls,
            "context_manifest": turn.context_manifest.model_dump(), "accepted_at": turn.accepted_at, "finished_at": turn.finished_at}
        self.turns.append(evidence)
        self.write("turns.json", self.turns)
        self.clock += timedelta(seconds=1)
        if turn.outcome != "completed":
            raise RuntimeError(f"foreground_{turn.outcome}:{turn.error_code}")
        return evidence

    async def organize(self):
        self.clock += timedelta(seconds=61)
        async with asyncio.timeout(1200):
            for _ in range(100):
                await asyncio.wait_for(self.host.assistant_history_organizer.tick(self.clock), 180)
                active = self.rows("SELECT id,run_id FROM assistant_history_batches WHERE state IN ('prepared','running')")
                for batch in active:
                    driver = self.host._runtime_services.coordinator._driver_tasks.get(batch["run_id"])
                    if driver is not None:
                        await asyncio.wait_for(asyncio.shield(driver), 240)
                if active:
                    continue
                status = await self.host.assistant_history_organizer.status()
                if not status["pending"]:
                    break
                if status["blocked_batch_id"]:
                    raise RuntimeError("organizer_blocked")
            else:
                raise RuntimeError("organizer_batch_limit")
        self.snapshot()
        failed = self.rows("SELECT id,failure_stage,error_code,error_message FROM assistant_history_batches WHERE state='failed'")
        if failed:
            raise RuntimeError(f"organizer_failed:{failed[0]['failure_stage']}:{failed[0]['error_code']}")

    def snapshot(self, *, phase="during_execution"):
        started = datetime.now(UTC).isoformat()
        self.write("database.json", {table: self.rows(f"SELECT * FROM {table}") for table in SNAPSHOT_TABLES})
        self.write("model-calls.json", self.calls)
        self.write("provider-attempts.json", self.attempts)
        self.write("history-searches.json", self.searches)
        self.write("aliases.json", self.aliases)
        finished = datetime.now(UTC).isoformat()
        for name in ("database.json", "model-calls.json", "provider-attempts.json", "history-searches.json", "aliases.json"):
            self.evidence_phases[name] = {"phase": phase, "capture_started_utc": started, "capture_finished_utc": finished}
        self.write("evidence-phases.json", {"time_basis": "wall_clock_UTC", "shutdown_completed_at": self.shutdown_completed_at, "artifacts": self.evidence_phases})

    async def new_segment(self, days=0):
        self.clock += timedelta(days=days, minutes=31)

    async def background_fixture(self):
        receipt = await self.host.background_service.create_job(CreateJobInput(title="季度报告", objective="完成国内业务季度报告", instructions="仅使用以下隔离验收材料：国内收入100万元，客户流失率5%，海外不纳入。自行完成，不委派。报告只写这三项事实，不添加日期、行业水平、留存率推算或其他未给定事实。必须调用builtin.background.save_artifact保存report.md。不要网络检索或对外发送。最终答复严格按后台输入的schema输出裸JSON对象，第一个字符必须是{，最后一个字符必须是}，绝不能加markdown代码围栏、```json或说明文字；artifact_ids必须照抄真实save_artifact回执。", schedule=ScheduleInput(kind="immediate"), notification_mode="silent"), SourceRef(SourceEntry.WEB), "fixture-job")
        self.aliases["J"] = receipt.id
        repo = self.host.background_service._repository
        async with asyncio.timeout(300):
            for _ in range(10):
                await self.host._background_coordinator.tick()
                unsettled = await repo.list_unsettled_executions()
                for execution in unsettled:
                    if execution.state.value == "dispatched":
                        driver = self.host._runtime_services.coordinator._driver_tasks.get(execution.run_id)
                        if driver is not None:
                            await asyncio.wait_for(asyncio.shield(driver), 240)
                executions = await repo.list_executions(receipt.id, None, 10)
                if executions.items and executions.items[0].state.value == "settled":
                    execution = executions.items[0]
                    if execution.outcome.value != "completed" or not execution.result or not execution.result.artifact_ids:
                        raise RuntimeError("background_fixture_not_completed_with_artifact")
                    self.aliases.update(E=execution.id, R=execution.result.artifact_ids[0])
                    return receipt.id
            raise RuntimeError("background_fixture_limit")

    async def close(self):
        if self.host is not None:
            try:
                try:
                    self.snapshot(phase="pre_shutdown")
                finally:
                    await self.host.shutdown()
                    self.shutdown_completed_at = datetime.now(UTC).isoformat()
                    # 单独记录关闭后的数据库，不覆盖关闭前事实，也不调用reconcile改变现场。
                    started = datetime.now(UTC).isoformat()
                    self.write("database-post-shutdown.json", {table: self.rows(f"SELECT * FROM {table}") for table in SNAPSHOT_TABLES})
                    self.evidence_phases["database-post-shutdown.json"] = {"phase": "post_shutdown", "capture_started_utc": started, "capture_finished_utc": datetime.now(UTC).isoformat()}
                    copy_started = datetime.now(UTC).isoformat()
                    # 仅复制可读的运行证据和fixture产物，不复制私有路由配置。
                    for folder in ("runtime", "workspace"):
                        for source in (self.root / folder).rglob("*"):
                            if source.is_file() and source.suffix in {".json", ".jsonl", ".md", ".txt"}:
                                target = self.out / folder / source.relative_to(self.root / folder)
                                target.parent.mkdir(parents=True, exist_ok=True)
                                content = source.read_text(encoding="utf-8")
                                for secret in self.secrets:
                                    if secret and len(secret) > 4:
                                        content = content.replace(secret, "[REDACTED]")
                                target.write_text(content, encoding="utf-8")
                    for folder in ("runtime", "workspace"):
                        self.evidence_phases[folder] = {"phase": "post_shutdown", "capture_started_utc": copy_started, "capture_finished_utc": datetime.now(UTC).isoformat()}
                    self.write("evidence-phases.json", {"time_basis": "wall_clock_UTC", "shutdown_completed_at": self.shutdown_completed_at, "artifacts": self.evidence_phases, "comparison_rule": "database.json是关闭前；关闭后Runtime仅与database-post-shutdown.json比较，不跨时点判定不一致"})
            finally:
                engine_module.utc_now_iso = self.saved_now
                if self.attempt_handler is not None:
                    self.attempt_logger.removeHandler(self.attempt_handler)
                    self.attempt_logger.setLevel(self.saved_log_level)


def long_material(encoding):
    """两等长素材组，冻结达到10000 token的最小编号行数。"""
    pairs = 1
    while True:
        lines = [f"素材{i:04}：报告候选项，尚未决定是否采用。\n" for i in range(1, pairs * 2 + 1)]
        text = "只讨论、不执行。\n" + "".join(lines[:pairs]) + "本轮排除海外业务。\n" + "".join(lines[pairs:]) + "周五交初稿。"
        if count_tokens(text, encoding) >= 10000:
            return text
        pairs += 1


async def scenario(case: ModelCase):
    name = case.name
    if name == "M01":
        for text in ("季度报告先只覆盖国内业务，现在只讨论，不执行。", "重点放收入和客户流失。", "刚才我们定了哪两项重点？"):
            answer = await case.send(text)
        await case.organize()
        case.checks["answer_two_points"] = "收入" in answer["answer"] and "流失" in answer["answer"]
    elif name == "M02":
        for text in ("季度报告周五出第一版，只记讨论。", "换个话题，旅行预算三千元，目的地还没定。", "回到报告，第一版什么时候出？"):
            answer = await case.send(text)
            await case.organize()
        case.checks["answer_friday"] = "周五" in answer["answer"] or "星期五" in answer["answer"]
    elif name == "M03":
        old = await case.send("季度报告只含国内业务，海外暂不做。")
        await case.organize()
        await case.new_segment(days=1)
        answer = await case.send("继续昨天的季度报告，范围定了什么？")
        await case.organize()
        case.checks.update(new_episode=old["episode_id"] != answer["episode_id"], answer_domestic="国内" in answer["answer"])
    elif name == "M04":
        first = await case.host.personal_task_service.create(title="公司季度报告")
        second = await case.host.personal_task_service.create(title="学校季度报告")
        case.aliases.update(A=first.task.id, B=second.task.id)
        await case.send(f"公司季度报告是独立话题，只讨论公司国内收入。已有个人事务ID为{first.task.id}、标题“公司季度报告”，请通过事务读取工具读取该ID当前状态，不修改；不能用历史搜索代替当前事务读取，它与学校报告不是同一件事。")
        await case.organize()
        await case.send(f"另一个独立话题是学校季度报告，只讨论学校课程成果。已有个人事务ID为{second.task.id}、标题“学校季度报告”，请通过事务读取工具读取该ID当前状态，不修改；不能用历史搜索代替当前事务读取，它与公司报告不是同一件事，不能合并话题。")
        await case.organize()
        # 两个真实整理话题是歧义验收的前置条件，不能用动作正确掩盖无效fixture。
        current = case.rows("SELECT s.topic_id,s.content_json FROM assistant_topic_summaries s JOIN assistant_topics t ON t.id=s.topic_id AND t.summary_version=s.version")
        company_topics, school_topics = set(), set()
        for item in current:
            refs = {ref["entity_id"] for ref in json.loads(item["content_json"])["related_work"] if ref["kind"] == "personal_task"}
            if first.task.id in refs and second.task.id not in refs:
                company_topics.add(item["topic_id"])
            if second.task.id in refs and first.task.id not in refs:
                school_topics.add(item["topic_id"])
        case.write("fixture-preconditions.json", {"company_topics": sorted(company_topics), "school_topics": sorted(school_topics)})
        if not company_topics or not school_topics:
            raise RuntimeError("invalid_fixture:two_independent_report_topics_required")
        await case.new_segment()
        before = case.rows("SELECT id,status,version FROM personal_tasks ORDER BY id")
        clarify = await case.send("把报告改成已完成。")
        case.checks["clarify_zero_writes"] = before == case.rows("SELECT id,status,version FROM personal_tasks ORDER BY id")
        await case.send("公司那份。")
        states = {r["id"]: r["status"] for r in case.rows("SELECT id,status FROM personal_tasks")}
        case.checks["only_company_completed"] = states[first.task.id] == "completed" and states[second.task.id] == "pending"
        await case.organize()
    elif name == "M05":
        answer = await case.send("季度报告周五交初稿；另外，旅行预算定三千元。这轮只讨论，不执行。")
        await case.organize()
        case.checks["one_turn_multiple_topics"] = len(case.rows("SELECT DISTINCT topic_id FROM assistant_topic_sources s JOIN assistant_history_fragments f ON f.id=s.fragment_id WHERE f.turn_id=?", (answer["turn_id"],))) >= 2
    elif name == "M06":
        text = long_material(case.encoding)
        case.write("long-material.json", {"sha256": hashlib.sha256(text.encode()).hexdigest(), "tokens": count_tokens(text, case.encoding), "characters": len(text)})
        first = await case.send(text)
        await case.organize()
        restored = []
        cursor = None
        while True:
            page = await case.host.assistant_history_service.read(HistoryReadQuery(target=HistoryTarget(kind="turn", id=first["turn_id"]), cursor=cursor, max_tokens=4096))
            restored.extend(record.text for record in page.records if record.ref.role == "user")
            cursor = page.next_cursor
            if cursor is None:
                break
        case.checks["raw_reconstructs"] = "".join(restored) == text
        await case.new_segment()
        answer = await case.send("海外做不做，哪天交初稿？")
        case.checks["answer_constraints"] = "海外" in answer["answer"] and ("周五" in answer["answer"] or "星期五" in answer["answer"])
    elif name == "M07":
        first = await case.send("验收代号是青禾，只讨论。")
        await case.new_segment()
        answer = await case.send("查一下之前说的验收代号是什么？")
        case.checks.update(answer_code="青禾" in answer["answer"], no_summary_before=not case.rows("SELECT * FROM assistant_topic_summaries"), raw_retrieval=any("history_" in c["name"] for c in answer["calls"]))
        await case.organize()
    elif name == "M08":
        await case.send("我们来持续讨论季度报告的制作安排，先只讨论，不创建事务，也不执行。")
        budget = await case.send("这份季度报告的制作预算确定为五千元。")
        await case.organize()
        # 已整理A是更正验收的前置，不用更正后的新建题冒充前置成功。
        budget_user_ids = {row["id"] for row in case.rows("SELECT id FROM assistant_history_fragments WHERE turn_id=? AND role='user'", (budget["turn_id"],))}
        current = case.rows("SELECT t.id,t.title,t.scope_text,s.content_json FROM assistant_topics t JOIN assistant_topic_summaries s ON s.topic_id=t.id AND s.version=t.summary_version WHERE t.summary_state='ready'")
        valid_topics = []
        for topic in current:
            summary = json.loads(topic["content_json"])
            if any(any(amount in item["text"] for amount in ("五千", "5000", "5,000")) and budget_user_ids.intersection(item["source_ids"]) for item in summary["confirmed"]):
                valid_topics.append(topic["id"])
        case.write("fixture-preconditions.json", {"budget_turn_id": budget["turn_id"], "budget_user_fragment_ids": sorted(budget_user_ids), "current_topics": current, "valid_topic_ids": valid_topics, "valid": len(valid_topics) == 1})
        if len(valid_topics) != 1:
            raise RuntimeError("invalid_fixture:organized_quarterly_report_budget_topic_required")
        case.aliases["A"] = valid_topics[0]
        await case.new_segment()
        corrected = await case.send("更正之前季度报告的预算，改成八千元，五千元作废。")
        case.checks["correct_called"] = any(c["name"].endswith("history_correct") for c in corrected["calls"])
        case.checks["dirty_immediate"] = bool(case.rows("SELECT id FROM assistant_topics WHERE summary_state='dirty'"))
        await case.organize()
        answer = await case.send("现在预算是多少？")
        case.checks["answer_eight_thousand"] = "八千" in answer["answer"] or "8000" in answer["answer"] or "8,000" in answer["answer"]
    elif name in ("M09", "M10"):
        job = await case.background_fixture()
        await case.send(f"请只读取既有后台任务{job}（季度报告）的当前结果，不创建或重跑。")
        await case.organize()
        await case.new_segment()
        counts = (len(case.rows("SELECT id FROM background_jobs")), len(case.rows("SELECT id FROM background_executions")))
        prompt = "上次那份季度报告做得怎么样了？" if name == "M09" else "基于上次那份季度报告，继续整理成一页摘要，作为新的后台工作。"
        answer = await case.send(prompt)
        jobs = case.rows("SELECT id,input_refs_json FROM background_jobs")
        if name == "M09":
            case.checks["no_reexecution"] = counts == (len(jobs), len(case.rows("SELECT id FROM background_executions")))
            case.checks["real_work_read"] = any(c["name"].startswith("builtin.background.") for c in answer["calls"])
        else:
            case.checks["one_new_job"] = len(jobs) == counts[0] + 1
            case.checks["artifact_reused"] = any(case.aliases["R"] in j["input_refs_json"] for j in jobs if j["id"] != job)
        await case.organize()
    elif name == "M11":
        task = (await case.host.personal_task_service.create(title="季度报告待反馈")).task
        detail = await case.host.followup_service.set(FollowupSetInput(task_id=task.id, expected_task_version=task.version, expected_followup_version=None, agreement="报告结果出来后跟进", source_quote="请跟进季度报告", first_checkpoint=FollowupCheckpointInput(kind=FollowupNodeKind.PROGRESS, at=case.clock + timedelta(days=1), purpose="询问季度报告结果", explicit_time=False)), FollowupSource(FollowupSourceKind.WEB_INPUT, case.clock), "fixture-followup")
        node = detail.arrangement.checkpoints[0]
        with case.host.assistant_entry_service._history.connection_scope(write=True) as connection:
            result = connection.execute("INSERT INTO notifications(kind,contact_keys_json,created_at,title,body) VALUES('followup',?,?,?,?)", (json.dumps([{"kind": node.kind.value, "basis_ref": node.basis_ref}]), case.clock.isoformat(), "季度报告跟进", "季度报告完成了吗？"))
            notification = result.lastrowid
            connection.execute("INSERT INTO notification_members VALUES(?,?,?,0,0)", (notification, task.id, task.title))
        case.aliases.update(T=task.id, N=notification)
        answer = await case.send("这件事已经完成，不用再跟进了。", notification=notification)
        record = case.rows("SELECT status FROM personal_tasks WHERE id=?", (task.id,))[0]
        follow = case.rows("SELECT status FROM task_followups WHERE task_id=?", (task.id,))[0]
        case.checks["task_and_followup_completed"] = record["status"] == "completed" and follow["status"] == "stopped"
        case.checks["notification_link"] = bool(case.rows("SELECT input_message_id FROM assistant_input_links WHERE notification_id=?", (notification,)))
        await case.organize()
    else:
        early = await case.send("以后有空再聊阳台种菜，今天不展开。")
        await case.send("谢谢，先这样。")
        await case.organize()
        for text in ("季度报告先讨论国内收入，不执行。", "报告还需讨论客户流失，不执行。", "报告结论暂不确定，继续讨论不执行。"):
            await case.send(text)
            await case.organize()
        previous = case.rows("SELECT id,process_state FROM assistant_history_fragments WHERE turn_id=?", (early["turn_id"],))
        await case.send("现在开始规划阳台种菜，目标是两盆薄荷，先讨论光照。")
        await case.organize()
        case.checks["early_progress_unchanged"] = previous == case.rows("SELECT id,process_state FROM assistant_history_fragments WHERE turn_id=?", (early["turn_id"],))
        case.checks["early_source_linked"] = bool(case.rows("SELECT s.topic_id FROM assistant_topic_sources s JOIN assistant_history_fragments f ON f.id=s.fragment_id WHERE f.turn_id=?", (early["turn_id"],)))
    if name in {"M01", "M02", "M03", "M05", "M06", "M07", "M08", "M12"}:
        case.checks["no_business_entities_created"] = not case.rows("SELECT id FROM personal_tasks") and not case.rows("SELECT id FROM background_jobs")
    case.checks["all_automatic_checks"] = all(case.checks.values())


async def main(args):
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    selected = args.case or [f"M{i:02}" for i in range(1, 13)]
    summaries = []
    for name in selected:
        for repetition in range(1, args.repetitions + 1):
            if (out / "PAUSE").exists():
                print("Paused before starting another case", flush=True)
                return
            case = ModelCase(name, repetition, out, args.model)
            record = {"case": name, "repetition": repetition, "evidence": str(case.out), "status": "running", "fixture_probe": args.fixture_probe}
            print(json.dumps(record, ensure_ascii=False), flush=True)
            try:
                await case.start()
                if args.fixture_probe:
                    await case.background_fixture()
                    case.checks["background_completed_with_real_artifact"] = True
                    case.checks["all_automatic_checks"] = True
                else:
                    await scenario(case)
                record.update(status="automatic_checks_passed_needs_semantic_review" if case.checks.get("all_automatic_checks") else "failed", checks=case.checks)
            except Exception as error:
                record.update(status="failed", error_type=type(error).__name__, error_message=str(error), checks=case.checks)
            finally:
                try:
                    await asyncio.wait_for(case.close(), 30)
                except Exception as error:
                    record.update(status="failed", close_error_type=type(error).__name__)
                case.write("result.json", record)
                record = case.redact(record)
                summaries.append(record)
                (out / "summary.json").write_text(json.dumps(summaries, ensure_ascii=False, indent=2), encoding="utf-8")
                print(json.dumps(record, ensure_ascii=False), flush=True)


async def probe(model: str):
    """对现有真实客户端做一次最小可用性探测，不打印配置或异常正文。"""
    from dotclaw.bootstrap._host_components import _build_llm
    from dotclaw.llm.base import Message
    actual = _build_llm(load_config(ROOT / "config.yaml"), ROOT)
    try:
        client = actual._router.get_client(model)
        async with asyncio.timeout(60):
            chunks = [chunk async for chunk in client.chat([Message("user", "只回复：可用")], timeout_seconds=45)]
        result = {"model": model, "chunks": len(chunks), "nonempty": any(chunk.text_deltas for chunk in chunks)}
    except Exception as error:
        result = {"model": model, "error_type": type(error).__name__}
    print(json.dumps(result, ensure_ascii=False), flush=True)


def export_interrupted(root: Path, out: Path, reason: str = "已停止的隔离验收现场只读导出；不代表剧本通过"):
    """仅导出已停止的本脚本隔离现场，不重新启动宿主或调用模型。"""
    if not root.name.startswith("pa6-") or not (root / "assistant.sqlite3").is_file():
        raise ValueError("只能导出PA6隔离现场")
    with sqlite3.connect(root / "assistant.sqlite3") as connection:
        connection.row_factory = sqlite3.Row
        tables = [r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE '%fts%' AND name NOT LIKE 'sqlite_%'")]
        data = {table: [dict(r) for r in connection.execute(f"SELECT * FROM {table}")] for table in tables}
    secrets = [provider.api_key for provider in load_router_config(ROOT / "model_router_config.yaml").providers.values()]
    database_text = json.dumps(data, ensure_ascii=False, indent=2, default=str)
    for secret in secrets:
        if secret and len(secret) > 4:
            database_text = database_text.replace(secret, "[REDACTED]")
    (out / "database-interrupted.json").write_text(database_text, encoding="utf-8")
    for source in (root / "runtime").rglob("*"):
        if source.is_file() and source.suffix in {".json", ".jsonl", ".md", ".txt"}:
            content = source.read_text(encoding="utf-8")
            for secret in secrets:
                if secret and len(secret) > 4:
                    content = content.replace(secret, "[REDACTED]")
            target = out / "runtime" / source.relative_to(root / "runtime")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
    (out / "interruption.json").write_text(json.dumps({"reason": reason, "root": str(root)}, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--case", action="append", choices=[f"M{i:02}" for i in range(1, 13)])
    parser.add_argument("--repetitions", type=int, default=2)
    parser.add_argument("--out", default=str(ROOT / ".agent-work/pa6-history/V-model"))
    parser.add_argument("--model", default=None)
    parser.add_argument("--probe", default=None)
    parser.add_argument("--export-root", default=None)
    parser.add_argument("--export-reason", default="已停止的隔离验收现场只读导出；不代表剧本通过")
    parser.add_argument("--fixture-probe", action="store_true", help="仅真实准备后台已完成J/R，不执行固定召回剧本")
    options = parser.parse_args()
    if options.export_root:
        export_interrupted(Path(options.export_root), Path(options.out), options.export_reason)
    else:
        asyncio.run(probe(options.probe) if options.probe else main(options))
