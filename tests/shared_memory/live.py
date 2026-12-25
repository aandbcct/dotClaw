"""共享记忆端到端夹具。保留真实宿主和运行目录，可分别切换模型和 Hub HTTP 传输。"""

from collections import deque
from contextlib import asynccontextmanager
from inspect import isawaitable
import json
from pathlib import Path
from shutil import copyfile
from uuid import uuid4

import httpx
import yaml

from dotclaw.bootstrap import application_host
from dotclaw.config.settings import ModelConfig, RouterConfig, _raw_to_config
from dotclaw.shared_memory.hub import HubClient
from dotclaw.llm.base import ChatChunk, ChatTextDelta, TextDeltaKind, ToolCall


ROOT = Path(__file__).parents[2]
LOOKUP = "builtin.memory.lookup"
CHANGE = "builtin.memory.change"


class Script:
    """按指定顺序出工具调用或答复，同时保留每步真实模型输入。"""

    router_config = RouterConfig(models={"fixture": ModelConfig(
        model_id="fixture", tokenizer_encoding="cl100k_base", context_window=64000,
    )})

    def __init__(self):
        self.steps = deque()
        self.inputs = []

    def models_for_purpose(self, purpose="chat"):
        return ("fixture",) if purpose == "chat" else ()

    def preferred_model(self, purpose="chat"):
        return "fixture"

    async def embed(self, texts, **kwargs):
        return [[0.0, 1.0] for _ in texts]

    async def chat(self, messages, tools=None, **kwargs):
        names = {tool.name for tool in tools or ()}
        self.inputs.append((messages, names))
        step = self.steps.popleft()
        if callable(step):
            step = await step()
        if isinstance(step, str):
            yield ChatChunk(text_deltas=(ChatTextDelta(TextDeltaKind.RESPONSE, step),), finish_reason="stop")
        else:
            name, arguments = step
            assert name in names, (name, names)
            yield ChatChunk(tool_calls=(ToolCall(uuid4().hex, name, json.dumps(arguments)),), finish_reason="tool_calls")


class Live:
    def __init__(self, root, monkeypatch, identity, *, hub_url=None, router=None):
        self.root = root
        self.identity = identity
        self.model = Script()
        self.calls = []
        self.responses = deque()
        self.auto_responses = deque()
        self.online = True
        raw = yaml.safe_load((ROOT / "config.example.yaml").read_text(encoding="utf-8"))
        raw["shared_memory"] = dict(
            base_url=hub_url or "http://fixture.invalid/v1/hub", instance_id=identity["instance_id"],
            app_id="default", user_id="default", client_id="dotclaw-test", token_env="SYNTHETIC_HUB_TOKEN",
        )
        config = self.config = _raw_to_config(raw)
        config.session.directory = str(root / "sessions")
        config.runtime.directory = str(root / "runtime")
        config.personal_tasks.database_path = str(root / "tasks.sqlite3")
        config.personal_tasks.followup_enabled = config.personal_tasks.native_notifications_enabled = False
        config.background.workspace_root = config.tools.policy.workspace_root = str(root / "workspace")
        config.tools.mcp_enabled = config.skills.enabled = config.background.enabled = False
        config.debug.log_file = str(root / "host.log")
        config.knowledge.embedding_dimensions = 2
        (root / "model_router_config.yaml").write_text(
            yaml.safe_dump(router) if router else "models:\n  fixture:\n    model_id: fixture\n    tokenizer_encoding: cl100k_base\n    context_window: 64000\n",
            encoding="utf-8",
        )
        agents = root / ".dotclaw" / "agentConfig"
        agents.mkdir(parents=True)
        for name in ("personal-assistant.yaml", "default.yaml"):
            copyfile(ROOT / ".dotclaw" / "agentConfig" / name, agents / name)
        if not router:
            monkeypatch.setattr(application_host, "_build_llm", lambda *_: self.model)
        if hub_url:
            assert httpx.URL(hub_url).host == "127.0.0.1"
        else:
            monkeypatch.setenv("SYNTHETIC_HUB_TOKEN", "fixture-token")

        def payload(request):
            path = request.url.path.removeprefix("/v1/hub/")
            return path, json.loads(request.content) if request.content else None

        async def record(request):
            self.calls.append(payload(request))

        async def send(request):
            assert request.url.host == "fixture.invalid"
            assert request.headers["Authorization"] == "Bearer fixture-token"
            path, body = payload(request)
            if not self.online:
                raise httpx.ConnectError("模拟断网", request=request)
            if path == "identity":
                reply = self.identity
            elif path == "writes" and body["mode"] == "auto":
                reply = self.auto_responses.popleft() if self.auto_responses else {
                    "status": "done", "attempts": 1, "raw_only": False, "error": None,
                    "created_at": 1797800000, "updated_at": 1797800001,
                    "result": {"outcome": "raw", "changes": []},
                }
            else:
                reply = self.responses.popleft()
            if callable(reply):
                reply = reply(body)
                if isawaitable(reply):
                    reply = await reply
            if isinstance(reply, int):
                return httpx.Response(reply, request=request)
            if path == "writes":
                reply = {**reply, "request_id": body["request_id"]}
            return httpx.Response(200, json=reply, request=request)

        # 仅替换 Hub 传输，模型仍可使用项目原有的 HTTP 客户端。
        def isolated(settings, *, token):
            client = HubClient(settings, token=token, transport=None if hub_url else httpx.MockTransport(send))
            client._client.event_hooks["request"].append(record)
            return client

        monkeypatch.setattr("dotclaw.shared_memory.hub.HubClient", isolated)

    @property
    def automatic(self):
        return [body for path, body in self.calls if path == "writes" and body["mode"] == "auto"]

    @property
    def foreground(self):
        return [(path, body) for path, body in self.calls if path != "writes" or body["mode"] != "auto"]

    @asynccontextmanager
    async def open(self):
        host = application_host.ApplicationHost(self.config, self.root)
        try:
            await host.initialize()
            yield host
        finally:
            await host.shutdown()

    async def assistant(self, host, text):
        entry = host.assistant_entry_service
        accepted = await entry.accept(text, uuid4().hex)
        return await entry.drive(accepted.run_id)
