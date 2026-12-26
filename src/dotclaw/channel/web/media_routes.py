"""材料只读问答和录音转写。请求体不经过通用消息、工具或诊断链路。"""

import asyncio
import base64
import json
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ...assistant.history.repository import HistoryNotFound
from ...assistant.service import ASSISTANT_AGENT_ID, ASSISTANT_SESSION_ID
from ...bootstrap.application_host import ApplicationHost
from ...config.settings import LLMDriver
from ...llm.media import MediaError, transcription_model
from ...media.extract import FILE_EXTENSIONS, extract
from ...media.store import ItemConflict, ItemMissing, MediaStore

_MIB = 1024 * 1024
_DEFAULT = "请概述这份材料，重点核对时间、事项和需要确认的细节，标明不确定之处。"


class _Rejected(Exception):
    """可直接展示给用户的请求错误。"""

    def __init__(self, status: int, code: str, message: str):
        self.status, self.code, self.message = status, code, message


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status)


class _MediaRoute(APIRoute):
    """统一处理媒体响应，框架校验细节和底层存储异常不外传。"""

    def get_route_handler(self):
        handle = super().get_route_handler()

        async def dispatch(request: Request) -> Response:
            try:
                response = await handle(request)
            except (_Rejected, MediaError) as error:
                response = _error(error.status, error.code, error.message)
            except ItemMissing:
                response = _error(404, "item_missing", "材料或原件不存在。")
            except ItemConflict:
                response = _error(409, "revision_conflict", "材料已变更，请刷新后重试。")
            except (HistoryNotFound, sqlite3.Error, OSError):
                response = _error(503, "media_storage_failed", "暂时无法读取或保存材料及设置。")
            response.headers["Cache-Control"] = "no-store"
            return response

        return dispatch


router = APIRouter(prefix="/api/v1/media", route_class=_MediaRoute)


class _File(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str = Field(min_length=1, max_length=255, pattern=r"^[^/\\:\x00-\x1f\x7f]+$")
    data: str = Field(min_length=1)


class _Turn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    question: str = Field(min_length=1, max_length=4096)
    answer: str = Field(min_length=1, max_length=65536)


class _Ask(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_model: str = Field(min_length=1)
    question: str = Field(max_length=4096)
    temporary: bool
    file: _File | None = None
    id: str | None = Field(default=None, pattern="^[a-f0-9]{32}$")
    revision: int | None = Field(default=None, ge=1, le=2**63 - 1)
    history: list[_Turn] = Field(default_factory=list, max_length=100)
    reread: bool = False
    page: int | None = Field(default=None, ge=1, le=2**31 - 1)


@dataclass(frozen=True)
class _Owner:
    directory: Path | None
    created: str
    model: str


async def _owner(request: Request, *, allow_new: bool = False, need_model: bool = False) -> _Owner:
    host: ApplicationHost = request.app.state.host
    owner = request.query_params.get("owner", "")
    missing = _Rejected(404, "owner_missing", "对话不存在或不支持材料问答。")
    if owner == "new":
        if not allow_new:
            raise missing
        return _Owner(None, "", host.preferred_chat_model)
    if owner == "assistant":
        model = ""
        if need_model:
            history = host.assistant_history_service
            try:
                state = await history.repository.get_state(history.assistant_id)
            except ValueError as error:
                raise _Rejected(503, "model_unavailable", "无法读取助理模型设置。") from error
            model = state.model_id or host.preferred_chat_model
        return _Owner(host.project_root / "data" / "assistant-media", "", model)
    if owner == ASSISTANT_SESSION_ID or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", owner):
        raise missing
    directory = host.session_manager.session_directory(owner)
    # load 会创建缺失的目录，先检查会话文件以免失效请求重建目录。
    if not (directory / "session.json").is_file():
        raise missing
    session = await host.session_manager.load(owner)
    if (session is None or session.id != owner or session.agent_id == ASSISTANT_AGENT_ID
            or not session.agent_id or host.agent_registry.get(session.agent_id) is None):
        raise missing
    return _Owner(directory, session.created_at, session.model)


def _vision_models(host: ApplicationHost) -> list[str]:
    config = host.router_config
    return [name for name in host.chat_models
            if "vision" in (model := config.models[name]).capabilities
            and "chat" in model.capabilities
            and (model.driver or config.providers[model.provider].driver) == LLMDriver.OPENAI_CHAT_COMPLETIONS]


async def _body(request: Request, mib: int) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > mib * _MIB:
            raise _Rejected(413, "too_large", f"请求不能超过 {mib} MiB。")
        body.extend(chunk)
    if not body:
        raise _Rejected(400, "invalid_request", "请求内容为空。")
    return bytes(body)


@router.get("/options")
async def options(request: Request) -> Response:
    host = request.app.state.host
    owner = await _owner(request, allow_new=True, need_model=True)
    if owner.model not in host.chat_models:
        raise _Rejected(409, "model_unavailable", "当前模型不可用，请重新选择。")
    return JSONResponse({"model": owner.model, "vision_models": _vision_models(host), "file_extensions": FILE_EXTENSIONS,
                         "transcription_model": transcription_model(host.router_config)})


@router.post("/ask")
async def ask(request: Request) -> Response:
    host = request.app.state.host
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise _Rejected(415, "invalid_request", "请使用 JSON 请求。")
    invalid = _Rejected(400, "invalid_request", "请检查问题、材料和追问参数。")
    try:
        query = _Ask.model_validate_json(await _body(request, 8))
    except ValidationError as error:
        raise invalid from error
    if ((query.file is None) == (query.id is None)
            or (query.id is None) != (query.revision is None)
            or (query.temporary and query.id is not None)
            or (not query.temporary and query.history)):
        raise invalid
    followup = bool(query.id or query.history)
    question = query.question.strip()
    if followup and not question:
        raise invalid
    question = question or _DEFAULT
    owner = await _owner(request, allow_new=query.temporary, need_model=True)
    model = query.expected_model
    if model not in host.chat_models or (owner.directory is not None and model != owner.model):
        raise _Rejected(409, "model_conflict", "模型已变更或不可用，请重新确认。")

    if query.file is not None:
        name = query.file.name
        try:
            raw = base64.b64decode(query.file.data, validate=True)
        except ValueError as error:
            raise invalid from error
        if len(raw) > 5 * _MIB:
            raise _Rejected(413, "too_large", "原件不能超过 5 MiB。")
        turns = [turn.model_dump() for turn in query.history]
        revision, parsed, notice = len(turns), "", ""
    else:
        assert owner.directory is not None and query.id is not None
        row = MediaStore(owner.directory).read(query.id)
        if row["revision"] != query.revision:
            raise ItemConflict
        name, raw, turns = row["name"], row["original"], json.loads(row["turns"])
        revision, parsed = row["revision"], row["parsed"]
        notice = row["notice"].partition("\n本次仅参考最近")[0]

    image, media_type = None, ""
    # 临时 PDF 没有服务端页码缓存，追问不能擅自从指定页扩大到整份文档。
    temporary_pdf = query.temporary and followup and name.lower().endswith(".pdf")
    if temporary_pdf and query.reread and query.page is None:
        raise _Rejected(400, "invalid_request", "重新读取临时 PDF 时请指定页码。")
    if (query.file is not None and not temporary_pdf) or query.reread or query.page is not None:
        try:
            material = await asyncio.to_thread(extract, name, raw, query.page)
        except ValueError as error:
            raise _Rejected(400, "invalid_file", str(error)) from error
        parsed, notice = material.text, material.notice
        if not followup or query.reread or query.page is not None:
            image, media_type = material.image, material.media_type
    if image is not None and model not in _vision_models(host):
        raise _Rejected(409, "vision_unavailable", "请先选择支持识图的模型。")

    history = []
    budget = 16000
    for turn in reversed(turns):
        budget -= len(turn["question"]) + len(turn["answer"])
        if budget < 0:
            break
        history.append((turn["question"], turn["answer"]))
    history.reverse()
    if followup and not parsed and image is None:
        if not history:
            raise _Rejected(400, "history_too_large", "最近一轮问答过长，请重新读取原件或指定页码。")
        notice = "本次仅依据已有问答，模型无法重新查看原件。"
        if name.lower().endswith(".pdf"):
            notice += "如需读取 PDF 请指定页码。"
    if len(history) < len(turns):
        notice = f"{notice}\n本次仅参考最近 {len(history)} 轮问答。"
    # 解析可能耗时，发送前重新核实会话归属和当前模型。
    if owner != await _owner(request, allow_new=query.temporary, need_model=True):
        raise _Rejected(409, "model_conflict", "对话或模型已变更，请重新确认。")
    if query.id is not None:
        assert owner.directory is not None
        MediaStore(owner.directory).check_revision(query.id, revision)
    answer = await host.llm_proxy.ask_media(model, question, history, parsed, image, media_type)
    turns.append({"question": question, "answer": answer})
    item_id = None
    if not query.temporary:
        assert owner.directory is not None
        if owner != await _owner(request, need_model=True):
            raise _Rejected(409, "model_conflict", "对话或模型已变更，结果未保存。")
        if request.query_params["owner"] == "assistant":
            owner.directory.mkdir(parents=True, exist_ok=True)
        item_id = MediaStore(owner.directory).save(query.id, revision, name, turns, notice, raw, parsed)
    return JSONResponse({"id": item_id, "name": name, "revision": revision + 1, "deleted": False,
                         "turns": turns, "notice": notice})


async def _store(request: Request) -> MediaStore:
    owner = await _owner(request)
    assert owner.directory is not None
    return MediaStore(owner.directory)


@router.get("/items")
async def items(request: Request) -> Response:
    return JSONResponse({"items": (await _store(request)).items()})


@router.get("/items/{item_id}/file")
async def download(item_id: str, request: Request) -> Response:
    row = (await _store(request)).read(item_id)
    return Response(row["original"], media_type="application/octet-stream", headers={
        "Content-Disposition": "attachment; filename*=UTF-8''" + quote(row["name"], safe=""),
        "X-Content-Type-Options": "nosniff",
    })


@router.delete("/items/{item_id}/file")
async def delete_file(item_id: str, request: Request) -> Response:
    (await _store(request)).delete(item_id, original_only=True)
    return Response(status_code=204)


@router.delete("/items/{item_id}")
async def delete_item(item_id: str, request: Request) -> Response:
    (await _store(request)).delete(item_id, original_only=False)
    return Response(status_code=204)


@router.post("/transcribe")
async def transcribe(request: Request) -> Response:
    host = request.app.state.host
    content_type = request.headers.get("content-type", "").lower().strip()
    match = re.fullmatch(r'(audio/(?:webm|ogg|mp4))(?:\s*;\s*codecs\s*=\s*"?[a-z0-9., _-]+"?)?', content_type)
    if not match:
        raise _Rejected(415, "invalid_audio", "仅支持 WebM、Ogg 或 MP4 录音。")
    audio = await _body(request, 10)
    model = transcription_model(host.router_config)
    if not model or model != request.query_params.get("expected_model"):
        raise _Rejected(409, "model_conflict", "转写模型已变更或不可用，请重新确认。")
    text = await host.llm_proxy.transcribe_media(model, audio, match[1])
    return JSONResponse({"text": text})
