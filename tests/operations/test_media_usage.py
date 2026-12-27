"""D 的独立材料请求使用直接 HTTP 传输，只保留本机可核验的模型用量。"""

import json

import httpx
import pytest

from dotclaw.llm.media import MediaError
from dotclaw.operations.usage import UsageLedger
from tests.llm.test_media import media, response


async def test_unassigned_media_and_duration_only_transcription(installation, current, media):
    proxy, _, _, post = media
    ledger = UsageLedger(installation.database, installation.root / "operations-prices.json")
    proxy.bind_usage(ledger)
    post.return_value = response({
        "model": "image-1",
        "usage": {"prompt_tokens": 14, "completion_tokens": 2, "prompt_tokens_details": {"cached_tokens": 0}},
        "choices": [{"finish_reason": "stop", "message": {"content": "private-result"}}],
    })
    answer = await proxy.ask_media("picture", "private-question", [], "private-input", b"private-image", "image/png")
    assert answer == "private-result"
    post.return_value = response({"text": "private-result", "usage": {"type": "duration", "seconds": 7}})
    assert await proxy.transcribe_media("speech", b"private-audio", "audio/ogg") == "private-result"
    rows = {r["routed_model"]: r for r in ledger.attempts()}
    assert set(rows) == {"wire-image", "wire-speech"}
    assert rows["wire-image"]["input_tokens"] == 14 and rows["wire-image"]["cached_input_tokens"] == 0
    assert rows["wire-speech"]["input_tokens"] is None and rows["wire-speech"]["amount"] is None
    assert all(r["run_id"] is None and r["purpose"] == "unassigned" for r in rows.values())
    assert "private-" not in json.dumps(ledger.query())
    assert ledger.query()["totals"]["calls"] == 2
    ledger.close()


async def test_rejected_media_and_preflight_are_not_availability_failures(installation, current, media):
    proxy, _, _, post = media
    ledger = UsageLedger(installation.database, installation.root / "operations-prices.json")
    proxy.bind_usage(ledger)
    with pytest.raises(MediaError):
        await proxy.ask_media("plain", "问题", [], "", b"image", "image/png")
    assert not ledger.attempts() and not ledger.logical_calls()
    post.return_value = response({"error": "private-response"}, status=413)
    with pytest.raises(MediaError):
        await proxy.ask_media("picture", "问题", [], "", b"image", "image/png")
    row, = ledger.attempts()
    assert row["outcome"] == "failed" and row["http_status"] == 413 and row["input_tokens"] is None
    assert ledger.logical_calls()[0]["outcome"] == "error"
    ledger.close()


@pytest.mark.parametrize(("status", "code", "outcome"), [
    (413, "media_rejected", "error"), (503, "media_failed", "unavailable"),
])
async def test_media_http_error_preserves_verified_usage(tmp_path, media, status, code, outcome):
    proxy, _, _, post = media
    prices = tmp_path / "prices.json"
    prices.write_text(json.dumps({"prices": [{
        "provider": "selected", "model": "image-1", "match_by": "response", "version": "v1",
        "currency": "CNY", "effective_from": "2020-01-01T00:00:00Z",
        "input_per_million": "10", "cached_per_million": "2", "output_per_million": "30",
    }]}), encoding="utf-8")
    ledger = UsageLedger(tmp_path / "db", prices)
    proxy.bind_usage(ledger)
    post.return_value = response({
        "error": {"message": "private-error"}, "model": "image-1",
        "usage": {"prompt_tokens": 1000, "completion_tokens": 200,
                  "prompt_tokens_details": {"cached_tokens": 400}},
    }, status=status)
    with pytest.raises(MediaError) as caught:
        await proxy.ask_media("picture", "private-question", [], "", b"private-image", "image/png")
    assert caught.value.code == code and post.await_count == 1
    result = ledger.query()
    row, = result["attempts"]
    assert (row["outcome"], row["http_status"], row["response_model"]) == ("failed", status, "image-1")
    assert (row["input_tokens"], row["output_tokens"], row["cached_input_tokens"]) == (1000, 200, 400)
    assert row["usage_source"] == "provider" and row["missing_reason"] is None
    assert result["totals"]["amounts"] == {"CNY": "0.0128"} and result["totals"]["priced"] == 1
    assert ledger.logical_calls()[0]["outcome"] == outcome
    assert "private-" not in json.dumps(result)
    ledger.close()


async def test_rejected_transcription_keeps_reported_token_counts(tmp_path, media):
    proxy, _, _, post = media
    ledger = UsageLedger(tmp_path / "db", tmp_path / "prices")
    proxy.bind_usage(ledger)
    post.return_value = response({
        "error": "private-error",
        "usage": {"type": "tokens", "input_tokens": 11, "output_tokens": 0, "total_tokens": 11,
                  "input_token_details": {"audio_tokens": 10, "text_tokens": 1}},
    }, status=422)
    with pytest.raises(MediaError) as caught:
        await proxy.transcribe_media("speech", b"private-audio", "audio/ogg")
    assert caught.value.code == "media_rejected" and post.await_count == 1
    row, = ledger.attempts()
    assert (row["outcome"], row["http_status"], row["input_tokens"], row["output_tokens"]) == (
        "failed", 422, 11, 0,
    )
    assert row["usage_source"] == "provider" and row["missing_reason"] is None
    assert row["cached_input_tokens"] is None and row["amount"] is None
    ledger.close()


async def test_media_transport_failure_and_non_json_rejection_keep_unknown_usage(tmp_path, media):
    proxy, _, _, post = media
    ledger = UsageLedger(tmp_path / "db", tmp_path / "prices")
    proxy.bind_usage(ledger)
    post.side_effect = [
        httpx.Response(415, request=httpx.Request("POST", "https://mock.invalid"), content=b"private-response"),
        httpx.ConnectError("private-connection"),
    ]
    for code in ("media_rejected", "media_failed"):
        with pytest.raises(MediaError) as caught:
            await proxy.transcribe_media("speech", b"private-audio", "audio/ogg")
        assert caught.value.code == code
    rows = ledger.attempts()
    assert len(rows) == post.await_count == 2
    assert {row["http_status"] for row in rows} == {415, None}
    assert all(row["outcome"] == "failed" and row["missing_reason"] == "no_usage" for row in rows)
    assert ledger.query()["totals"]["amounts"] == {}
    assert "private-" not in json.dumps(ledger.query())
    ledger.close()


async def test_disabled_media_route_does_not_issue_request(tmp_path, media):
    proxy, _, _, post = media
    ledger = UsageLedger(tmp_path / "db", tmp_path / "prices")
    proxy.bind_usage(ledger)
    proxy.router_config.models["picture"].status = "disabled"
    with pytest.raises(MediaError):
        await proxy.ask_media("picture", "问题", [], "", b"image", "image/png")
    call, = ledger.logical_calls()
    assert (call["outcome"], call["reason_code"]) == ("error", "model_disabled")
    assert not ledger.attempts()
    post.assert_not_awaited()
    ledger.close()
