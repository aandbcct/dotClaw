"""仅供隔离子进程验收：真实宿主、仓储、协调器与受控外部模型。"""

import asyncio
import json
import os
from pathlib import Path
import sys
import yaml
from unittest.mock import patch

from dotclaw.assistant.service import ASSISTANT_TOOL_OPERATIONS
from dotclaw.tools.assistant_history_tools import ASSISTANT_HISTORY_TOOL_NAMES
from dotclaw.tools.background_tools import register_background_tools
from dotclaw.tools.registry import ToolRegistry
from dotclaw.bootstrap.application_host import ApplicationHost
from dotclaw.config.settings import Config, ModelConfig, RouterConfig, load_config
from dotclaw.runtime.domain.facts import MessageRole, RunMessage, RunMessageKind


class ControlledProxy:
    """宿主仅读取模型配置；意外绕过受控运行端口的模型请求立即失败并留证。"""

    router_config = RouterConfig(models={"fixture": ModelConfig(provider="fixture", model_id="fixture", tokenizer_encoding="cl100k_base")})

    def __init__(self, root):
        self.root = root

    def preferred_model(self, purpose="chat"):
        return "fixture"

    def models_for_purpose(self, purpose="chat"):
        return ("fixture",) if purpose == "chat" else ()

    async def chat(self, *args, **kwargs):
        with (self.root / "model-calls.jsonl").open("a", encoding="utf-8") as output:
            output.write(json.dumps({"unexpected_proxy_call": True}) + "\n")
        raise AssertionError("恢复只能补提交，不能重新调用模型")
        yield


class ControlledOrganizerModel:
    """按真实冻结输入生成合法增量结果，重建输出可注入非法JSON。"""

    def __init__(self, repository, ledger, *, fail_rebuild=False):
        self.repository = repository
        self.ledger = ledger
        self.fail_rebuild = fail_rebuild

    async def complete(self, context, execution, output_port=None):
        messages = await self.repository.load_messages(execution.scope, execution.run_id)
        frozen = json.loads(next(message.content for message in messages if message.kind is RunMessageKind.SYSTEM_INPUT))
        with self.ledger.open("a", encoding="utf-8") as output:
            output.write(json.dumps({"run_id": execution.run_id, "kind": frozen["kind"]}) + "\n")
        ids = [source["id"] for source in frozen["sources"]]
        proposal = {"topics": [{"ref": {"kind": "new", "key": "independent"}, "title": "独立旅行", "scope_text": "旅行预算讨论",
            "add_source_ids": ids, "summary": {"goal": None, "confirmed": [{"text": "旅行预算三千元", "source_ids": ids[:1]}], "proposals": [], "open_questions": [], "related_work": []}}],
            "unassigned_source_ids": [], "deferred_sources": [], "episode_titles": [{"episode_id": item["id"], **({"expected_revision": item["revision"]} if frozen["schema_version"] == 1 else {}), "title": "讨论旅行预算"} for item in frozen["episodes"]]}
        content = "非法重建JSON" if self.fail_rebuild and frozen["kind"] == "rebuild" else json.dumps(proposal, ensure_ascii=False)
        return RunMessage("controlled-final", 1, RunMessageKind.LLM_RESPONSE, MessageRole.ASSISTANT, content)


async def boot(root):
    """配置完全在临时根内生成，不读取用户配置、凭据或数据库。"""
    root.mkdir(parents=True, exist_ok=True)
    identity = root / ".dotclaw" / "agentConfig" / "personal-assistant.yaml"
    identity.parent.mkdir(parents=True, exist_ok=True)
    identity.write_text(yaml.safe_dump({"agent_id": "personal-assistant", "default_tools": list(ASSISTANT_TOOL_OPERATIONS) + list(ASSISTANT_HISTORY_TOOL_NAMES) + list(register_background_tools(ToolRegistry(), None))}, allow_unicode=True), encoding="utf-8")
    (identity.parent / "default.yaml").write_text("agent_id: default\n", encoding="utf-8")
    (root / "model_router_config.yaml").write_text("providers:\n  fixture:\n    driver: openai_chat_completions\nmodels:\n  fixture:\n    provider: fixture\n    model_id: fixture\n    tokenizer_encoding: cl100k_base\n    context_window: 32000\npurposes:\n  chat:\n    priority:\n      - model: fixture\n        priority: 1\n", encoding="utf-8")
    config = Config()
    config.rbac = load_config(Path(__file__).parents[3] / "config.example.yaml").rbac
    config.session.directory = str(root / "sessions")
    config.runtime.directory = str(root / "runtime")
    config.personal_tasks.database_path = str(root / "assistant.sqlite3")
    config.personal_tasks.followup_enabled = False
    config.background.workspace_root = str(root / "workspace")
    config.tools.policy.workspace_root = str(root / "workspace")
    config.tools.mcp_enabled = False
    config.skills.enabled = False
    config.memory = None
    config.scheduler.enabled = False
    config.debug.level = "WARNING"
    config.debug.log_file = str(root / "host.log")
    config.eval.dataset_directory = str(root / "datasets")
    config.journal.trace_dir = str(root / "traces")
    config.journal.snapshot_dir = str(root / "snapshots")
    config.journal.console = False
    with patch("dotclaw.bootstrap.application_host._build_llm", return_value=ControlledProxy(root)):
        host = ApplicationHost(config, root)
        await host.initialize()
    return host


async def process_phase(root, phase):
    print(sys.executable, flush=True)
    host = await boot(root)
    history = host.assistant_history_service.repository
    if phase == "produce":
        services = host._runtime_services
        services.engine._llm_port = ControlledOrganizerModel(services.run_repository, root / "model-calls.jsonl")
        await host.assistant_history_organizer.tick()
        batch = (await history.list_batches("personal"))[0]
        result = await asyncio.wait_for(services.coordinator.wait_terminal(batch.run_id), 10)
        assert result.state.is_ended() and result.final_message is not None
        saved = await history.get_batch("personal", batch.id)
        assert saved.state == "running"
        (root / "before-exit.json").write_text(json.dumps({"batch_id": batch.id, "run_id": batch.run_id, "attempt": batch.attempt, "batch_state": saved.state, "final_output": result.final_message.content}), encoding="utf-8")
        # 故意不执行shutdown：模拟模型成功持久化后、业务SQL发布前的进程退出。
        os._exit(0)
    batch = (await history.list_batches("personal"))[0]
    assert batch.state == "committed"
    await host.assistant_history_organizer.tick()
    await host.assistant_history_organizer.recover()
    (root / "after-restart.json").write_text(batch.model_dump_json(), encoding="utf-8")
    await host.shutdown()


if __name__ == "__main__":
    asyncio.run(process_phase(Path(sys.argv[1]), sys.argv[2]))
