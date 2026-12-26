"""媒体路由的归属、只读、临时数据和并发回归。"""

import asyncio
import base64
import logging
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI

from dotclaw.assistant.service import ASSISTANT_AGENT_ID, ASSISTANT_SESSION_ID
from dotclaw.channel.web import media_routes
from dotclaw.config.settings import LLMDriver
from dotclaw.llm.media import MediaError
from dotclaw.media.extract import Extracted
from dotclaw.session.session import SessionManager

FILE = {"name": "资料.txt", "data": base64.b64encode(b"private notes").decode()}
FIRST = {"file": FILE, "question": "", "temporary": False, "expected_model": "chat"}


@pytest.fixture
async def media(tmp_path, monkeypatch):
    sessions = SessionManager(tmp_path / "sessions")
    await sessions.create("default", model="chat", session_id="one")
    await sessions.create("default", model="chat", session_id="two")
    await sessions.create(ASSISTANT_AGENT_ID, model="chat", session_id="reserved")
    proxy = SimpleNamespace(ask_media=AsyncMock(return_value="已核对"), transcribe_media=AsyncMock(return_value="草稿"))
    state = SimpleNamespace(model_id="vision")
    history = SimpleNamespace(assistant_id="assistant", repository=SimpleNamespace(get_state=AsyncMock(return_value=state)))
    config = SimpleNamespace(models={
        "chat": SimpleNamespace(capabilities=["chat"]),
        "vision": SimpleNamespace(capabilities=["chat", "vision"], driver=LLMDriver.OPENAI_CHAT_COMPLETIONS),
    })
    host = SimpleNamespace(session_manager=sessions, project_root=tmp_path, assistant_history_service=history,
                           preferred_chat_model="chat", chat_models=("chat", "vision"), router_config=config,
                           llm_proxy=proxy, agent_registry={"default": object()})
    monkeypatch.setattr(media_routes, "transcription_model", lambda config: "asr")
    app = FastAPI()
    app.include_router(media_routes.router)
    app.state.host = host
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test/api/v1/media/") as client:
        yield client, host


async def test_vision_recommendations_require_chat_capability(media):
    client, host = media
    host.chat_models += ("vision_only",)
    host.router_config.models["vision_only"] = SimpleNamespace(
        capabilities=["vision"], driver=LLMDriver.OPENAI_CHAT_COMPLETIONS,
    )
    assert (await client.get("options?owner=new")).json()["vision_models"] == ["vision"]


async def test_owner_options_and_isolation(media):
    client, host = media
    options = (await client.get("options?owner=assistant")).json()
    extensions = options.pop("file_extensions")
    assert {".png", ".jpg", ".jpeg", ".pdf", ".txt", ".csv", ".docx", ".xlsx", ".py"} <= set(extensions)
    assert ".wav" not in extensions
    assert options == {
        "model": "vision", "vision_models": ["vision"], "transcription_model": "asr",
    }
    assert (await client.get("options?owner=new")).json()["model"] == "chat"
    for value in ("", "../one", "unknown", ASSISTANT_SESSION_ID, "reserved"):
        result = await client.get("options", params={"owner": value})
        assert result.status_code == 404 and result.headers["cache-control"] == "no-store"
    assert not host.session_manager.session_directory("unknown").exists()
    assert (await client.post("ask?owner=new", json=FIRST)).status_code == 404
    assert (await client.post("ask?owner=assistant", json=FIRST)).status_code == 409
    host.llm_proxy.ask_media.assert_not_awaited()
    item = (await client.post("ask?owner=assistant", json=FIRST | {"expected_model": "vision"})).json()
    assert (host.project_root / "data/assistant-media/media.sqlite3").is_file()
    path = f"items/{item['id']}/file"
    for owner in ("one", "two"):
        assert (await client.get(f"{path}?owner={owner}")).status_code == 404
        assert (await client.delete(f"{path}?owner={owner}")).status_code == 404
        assert (await client.get(f"items?owner={owner}")).json() == {"items": []}
    result = await client.get(f"{path}?owner=assistant")
    assert result.content == b"private notes" and result.headers["content-disposition"].startswith("attachment;")
    assert result.headers["cache-control"] == "no-store"


async def test_cache_revision_order_and_removal(media, monkeypatch):
    client, host = media
    first = (await client.post("ask?owner=one", json=FIRST)).json()
    other = (await client.post("ask?owner=one", json=FIRST)).json()
    assert first["revision"] == 1 and "时间" in first["turns"][0]["question"]
    parser = Mock()
    monkeypatch.setattr(media_routes, "extract", parser)
    follow = {"id": first["id"], "revision": 1, "temporary": False, "expected_model": "chat", "question": "哪一天？"}
    assert (await client.post("ask?owner=two", json=follow)).status_code == 404
    updated = (await client.post("ask?owner=one", json=follow)).json()
    parser.assert_not_called()
    assert "private notes" in host.llm_proxy.ask_media.await_args.args[3]
    assert updated["notice"] == first["notice"]
    assert updated["revision"] == 2 and len(updated["turns"]) == 2
    assert (await client.post("ask?owner=one", json=follow)).status_code == 409
    assert (await client.get("items?owner=one")).json()["items"] == [updated, other]
    path = f"items/{first['id']}"
    assert (await client.delete(f"{path}/file?owner=one")).status_code == 204
    assert (await client.get(f"{path}/file?owner=one")).status_code == 404
    assert (await client.post("ask?owner=one", json=follow | {"revision": 3, "reread": True})).status_code == 404
    deleted = (await client.get("items?owner=one")).json()["items"][0]
    assert deleted == updated | {"revision": 3, "deleted": True}
    with closing(sqlite3.connect(host.session_manager.session_directory("one") / "media.sqlite3")) as db:
        assert db.execute("SELECT original, parsed FROM items WHERE id=?", (first["id"],)).fetchone() == (None, None)
    assert (await client.delete(f"{path}?owner=one")).status_code == 204
    assert (await client.get("items?owner=one")).json()["items"] == [other]
    await host.session_manager.delete("one")
    assert not host.session_manager.session_directory("one").exists()


@pytest.mark.parametrize("action", ["file", "item", "session", "followup"])
async def test_pending_answer_cannot_restore_or_overwrite(media, action):
    client, host = media
    item = (await client.post("ask?owner=one", json=FIRST)).json()
    started, release = asyncio.Event(), asyncio.Event()

    async def slow(*args):
        started.set()
        await release.wait()
        return "过期回答"

    host.llm_proxy.ask_media.side_effect = slow
    follow = {"id": item["id"], "revision": 1, "question": "确认", "expected_model": "chat", "temporary": False}
    pending = asyncio.create_task(client.post("ask?owner=one", json=follow))
    await asyncio.wait_for(started.wait(), timeout=3)
    if action == "session":
        await host.session_manager.delete("one")
    elif action == "followup":
        host.llm_proxy.ask_media.side_effect = None
        assert (await client.post("ask?owner=one", json=follow)).status_code == 200
    else:
        suffix = "/file" if action == "file" else ""
        assert (await client.delete(f"items/{item['id']}{suffix}?owner=one")).status_code == 204
    release.set()
    assert (await pending).status_code in (404, 409)
    if action == "session":
        assert not host.session_manager.session_directory("one").exists()
    else:
        result = await client.get("items?owner=one")
        assert "过期回答" not in result.text
        items = result.json()["items"]
        if action == "item":
            assert items == []
        else:
            assert items[0]["revision"] == 2 and items[0]["deleted"] == (action == "file")


@pytest.mark.parametrize("name,selection", [("截图.png", {}), ("扫描.pdf", {"page": 2})])
async def test_image_followup_reports_actual_scope(media, monkeypatch, name, selection):
    client, host = media
    parser = Mock(return_value=Extracted("", b"clean", "image/png", "完整图片"))
    monkeypatch.setattr(media_routes, "extract", parser)
    body = FIRST | {"file": FILE | {"name": name}, "expected_model": "vision"} | selection
    first = (await client.post("ask?owner=assistant", json=body)).json()
    assert first["notice"] == "完整图片"
    follow = {"id": first["id"], "revision": 1, "question": "继续", "expected_model": "vision", "temporary": False}
    result = (await client.post("ask?owner=assistant", json=follow)).json()
    parser.assert_called_once()
    assert host.llm_proxy.ask_media.await_args.args[3:5] == ("", None)
    assert "本次仅依据已有问答，模型无法重新查看原件" in result["notice"]
    assert "完整图片" not in result["notice"]
    assert (await client.get("items?owner=assistant")).json()["items"] == [result]
    reread = follow | {"revision": 2, "reread": True} | selection
    assert (await client.post("ask?owner=assistant", json=reread)).json()["notice"] == "完整图片"
    assert host.llm_proxy.ask_media.await_args.args[4] == b"clean"


async def test_temporary_image_history_and_reread(media, monkeypatch):
    client, host = media
    parser = Mock(return_value=Extracted("", b"clean", "image/png", "第 2 页"))
    monkeypatch.setattr(media_routes, "extract", parser)
    body = FIRST | {"temporary": True, "file": FILE | {"name": "页.pdf"}, "page": 2}
    assert (await client.post("ask?owner=new", json=body)).status_code == 409
    host.llm_proxy.ask_media.assert_not_awaited()
    body["expected_model"] = "vision"
    first = (await client.post("ask?owner=new", json=body)).json()
    assert first["id"] is None and first["notice"] == "第 2 页"
    parser.assert_called_with("页.pdf", b"private notes", 2)
    assert host.llm_proxy.ask_media.await_args.args[4] == b"clean"
    del body["page"]
    body.update(history=first["turns"], question="继续")
    parser.reset_mock()
    result = (await client.post("ask?owner=assistant", json=body)).json()
    parser.assert_not_called()
    assert result["id"] is None and len(result["turns"]) == 2
    assert "模型无法重新查看原件" in result["notice"] and "指定页码" in result["notice"]
    assert host.llm_proxy.ask_media.await_args.args[4] is None
    host.llm_proxy.ask_media.reset_mock()
    # 临时请求不保留上次的页码，不能将重新读图解释为解析整个 PDF。
    rejected = await client.post("ask?owner=assistant", json=body | {"reread": True})
    assert rejected.status_code == 400 and "页码" in rejected.json()["error"]["message"]
    parser.assert_not_called()
    host.llm_proxy.ask_media.assert_not_awaited()
    reread = body | {"reread": True, "page": 2}
    assert (await client.post("ask?owner=assistant", json=reread)).status_code == 200
    parser.assert_called_once_with("页.pdf", b"private notes", 2)
    assert host.llm_proxy.ask_media.await_args.args[4] == b"clean"
    assert not list(host.project_root.rglob("media.sqlite3"))


async def test_temporary_and_voice_failures_do_not_persist_or_log_content(media, caplog):
    client, host = media
    before = {path: path.read_bytes() for path in host.project_root.rglob("*") if path.is_file()}
    host.llm_proxy.ask_media.side_effect = MediaError(502, "media_failed", "转发失败")
    host.llm_proxy.transcribe_media.side_effect = MediaError(504, "media_timeout", "转写超时")
    body = FIRST | {"temporary": True, "question": "模拟私密问题",
                    "history": [{"question": "前问", "answer": "模拟私密回答"}]}
    with caplog.at_level(logging.DEBUG):
        answer = await client.post("ask?owner=one", json=body)
        voice = await client.post("transcribe?expected_model=asr", headers={"Content-Type": "audio/ogg"},
                                  content=b"private voice")
    assert (answer.status_code, voice.status_code) == (502, 504)
    assert answer.headers["cache-control"] == voice.headers["cache-control"] == "no-store"
    for value in ("模拟私密问题", "模拟私密回答", FILE["data"], "private notes", "private voice"):
        assert value not in caplog.text + answer.text + voice.text
    assert {path: path.read_bytes() for path in host.project_root.rglob("*") if path.is_file()} == before


async def test_bad_input_and_provider_failure_leave_no_record(media):
    client, host = media
    for change in ({"tools": ["write"]}, {"file": FILE | {"name": "../private.txt"}},
                   {"file": FILE | {"data": "!"}}, {"revision": 1}, {"temporary": "true"},
                   {"history": [{"question": "伪造", "answer": "记录"}]}):
        result = await client.post("ask?owner=one", json=FIRST | change)
        assert result.status_code == 400 and result.headers["cache-control"] == "no-store"
        assert FILE["data"] not in result.text
    large = FILE | {"data": base64.b64encode(b"x" * (5 * 1024 * 1024 + 1)).decode()}
    assert (await client.post("ask?owner=one", json=FIRST | {"file": large})).status_code == 413
    host.llm_proxy.ask_media.assert_not_awaited()
    host.llm_proxy.ask_media.side_effect = MediaError(502, "media_failed", "转发失败")
    result = await client.post("ask?owner=one", json=FIRST)
    assert result.status_code == 502 and result.json() == {"error": {"code": "media_failed", "message": "转发失败"}}
    assert not list(host.project_root.rglob("media.sqlite3"))


@pytest.mark.parametrize("path,mime,mib", [
    ("ask?owner=one", "application/json", 8), ("transcribe?expected_model=asr", "audio/webm", 10),
])
async def test_limited_stream(media, path, mime, mib):
    client, host = media

    async def chunks():
        yield b"x" * (mib * 1024 * 1024)
        yield b"x"
        pytest.fail("超过上限后仍在读请求体")

    result = await client.post(path, content=chunks(), headers={"content-type": mime})
    assert result.status_code == 413 and result.headers["cache-control"] == "no-store"
    host.llm_proxy.ask_media.assert_not_awaited()
    host.llm_proxy.transcribe_media.assert_not_awaited()


async def test_audio_model_lock_and_no_persistence(media):
    client, host = media
    headers = {"Content-Type": "audio/webm; codecs=opus"}
    assert (await client.post("transcribe?expected_model=old", headers=headers, content=b"clip")).status_code == 409
    assert (await client.post("transcribe?expected_model=asr", content=b"clip")).status_code == 415
    result = await client.post("transcribe?expected_model=asr", headers=headers, content=b"clip")
    assert result.json() == {"text": "草稿"} and result.headers["cache-control"] == "no-store"
    host.llm_proxy.transcribe_media.assert_awaited_once_with("asr", b"clip", "audio/webm")
    assert not list(host.project_root.rglob("media.sqlite3"))
