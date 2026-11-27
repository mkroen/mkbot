import asyncio
import base64
import json
from contextlib import closing
from functools import partial

import httpx
import pytest
from test_api import client as client
from test_browser_workspace import chrome as chrome
from test_conversation_history import sent
from test_model_gateway import PRICES
from test_remote_jobs import serve_instance
from test_scheduler import setting
from test_spoken_replies import reply_using_memory, url

from mkbot.assets import speech, synthesis
from mkbot.channels.reply_speech import speech_route
from mkbot.domain.errors import BudgetExceeded, Conflict, NotFound
from mkbot.models.contracts import ModelUnavailable
from mkbot.models.http_chat import ChatCompletionProvider
from mkbot.runtime.kernel import Kernel
from mkbot.runtime.recovery import WorkResolution

WAVE = speech.wav_bytes(bytes([24, 1, 32, 10]) * 2400)


def configure(k, *, fallback=False, **extras):
    audio = {
        "provider": "voice",
        "model": "voice-a",
        "prices": PRICES,
        "supports_audio_output": True,
        "stream": True,
    }
    text = {"provider": "voice", "model": "ordinary", "prices": PRICES}
    settings = {
        "providers": {"voice": {"base_url": "https://voice.invalid/v1"}},
        "roles": {
            "speech-group": [text, audio] + ([audio | {"model": "voice-b"}] if fallback else []),
            "planner": [text],
        },
        "task_roles": {"speech": "speech-group"},
        "speech_voice": "nova",
    } | extras
    setting(k, "models", **settings)
    return speech_route(k.config.get("models")["content"])


def transport(monkeypatch, handler):
    monkeypatch.setattr(
        "mkbot.models.gateway.ChatCompletionProvider",
        partial(ChatCompletionProvider, transport=httpx.MockTransport(handler)),
    )


def response(message, *, finish="stop"):
    return httpx.Response(
        200,
        headers={"x-request-id": "voice-request"},
        json={
            "model": "served-voice",
            "choices": [{"message": message, "finish_reason": finish}],
            "usage": {"prompt_tokens": 13, "completion_tokens": 8},
        },
    )


def clip(text, audio=WAVE):
    return {"audio": {"transcript": text, "data": base64.b64encode(audio).decode("ascii")}}


def test_normal_web_route_binds_source_voice_usage_and_segment_cache(client, monkeypatch):
    k = client.app.state.kernel
    configure(k)
    chat, other = [k.chat.create()["id"] for _ in range(2)]
    original = "一段已经送达的回复。"
    ref = sent(k, chat, original)
    bodies = []

    def receive(request):
        assert request.url.path == "/v1/chat/completions"
        body = json.loads(request.content)
        assert body["messages"][-1] == {"role": "user", "content": original}
        assert body["modalities"] == ["text", "audio"] and body["audio"] == {
            "voice": "nova",
            "format": "wav",
        }
        assert body["model"] == "voice-a" and body["stream"] is False and "tools" not in body
        bodies.append(body)
        return response(clip(original))

    transport(monkeypatch, receive)
    state = k.chat.snapshot(chat, speech=ref)
    assert state["messages"][-1]["speech_mode"] == "model"
    query = {"version": state["speech_version"], "playback": "first"}
    result = client.post(url(chat, ref), params=query, json={"text": "另一段文字"})
    assert result.status_code == 200, result.text[:180] if result.status_code != 200 else ""
    assert result.content == WAVE and result.headers["X-Speech-Origin"] == "model"
    assert result.headers["X-Speech-Version"] == state["speech_version"]
    again = client.post(url(chat, ref), params=query | {"playback": "second"})
    assert again.content == WAVE and len(bodies) == 1
    assert client.post(url(other, ref)).status_code == 404
    assert client.post(url("onebot-group", ref)).status_code == 404
    assert client.post(url(chat, ref), params={"start": len(original)}).status_code == 422
    (record,) = k.models.calls()
    assert (
        record["activity_kind"],
        record["operation"],
        record["role"],
        record["served_model"],
        record["stream"],
    ) == ("reply_speech", "speech", "speech-group", "served-voice", 0)
    assert record["provider_request_id"] == "voice-request" and record["calculated_micro_usd"] == 29
    stored = k.db.rows("SELECT response FROM model_calls")[0]["response"]
    assert (
        original not in stored
        and "audio" not in stored
        and not k.db.rows("SELECT * FROM model_input_snapshots")
    )
    client.headers.pop("Authorization")
    assert client.post(url(chat, ref), params=query).status_code == 401


@pytest.mark.parametrize(
    ("variant", "kind"),
    [
        ("only_text", "missing_audio"),
        ("different", "speech_mismatch"),
        ("invalid_base64", "invalid_response"),
        ("short", "invalid_response"),
        ("silent", "invalid_response"),
        ("partial", "invalid_response"),
    ],
)
def test_remote_failure_never_renders_local_voice(client, monkeypatch, variant, kind):
    k = client.app.state.kernel
    configure(k, circuit_threshold=1)
    chat = k.chat.create()["id"]
    ref = sent(k, chat, "去图书馆。")
    data = {
        "only_text": {"content": "去图书馆。"},
        "different": clip("去食堂。"),
        "invalid_base64": {"audio": {"data": "????", "transcript": "去图书馆。"}},
        "short": clip("去图书馆。", WAVE[:-2]),
        "silent": clip("去图书馆。", speech.wav_bytes(bytes(4000))),
        "partial": clip("去图书馆。"),
    }[variant]
    transport(
        monkeypatch, lambda _: response(data, finish="length" if variant == "partial" else "stop")
    )
    monkeypatch.setattr(synthesis, "synthesize", lambda _: pytest.fail("擅自切换到本机朗读"))
    result = client.post(url(chat, ref))
    assert result.status_code == 503 and "x-speech-origin" not in result.headers
    (record,) = k.models.calls()
    assert record["error_kind"] == kind and record["usage"]["output_tokens"] == 8
    states = k.scheduler.chat_admission.snapshot()
    assert not states["all_degraded"]
    assert {r["operation"]: r["status"] for r in states["providers"]} == {
        "chat": "ready",
        "speech": "cooldown",
    }


async def test_fallback_concurrent_replay_and_restart_keep_the_original_speech_budget(
    tmp_path, clock, monkeypatch
):
    calls = []

    async def handle(req):
        payload = json.loads(req.content)
        calls.append(payload["model"])
        await asyncio.sleep(0)
        return response(
            clip("早上好。") if payload["model"] == "voice-b" else {"content": "早上好。"}
        )

    transport(monkeypatch, handle)
    path = tmp_path / "speech-restart"
    with closing(Kernel(path, clock)) as k:
        route = configure(k, fallback=True, root_call_limit=2)
        chat = k.chat.create()["id"]
        delivery = sent(k, chat, "早上好。").removeprefix("delivery:")

        async def speak(key):
            return await k.chat.model_speech.render(chat, delivery, route, 0, None, key)

        first, another = await asyncio.gather(speak("one"), speak("two"))
        assert first == another and first[0] == WAVE
        assert calls == ["voice-a", "voice-b"]
    with closing(Kernel(path, clock)) as k:
        with pytest.raises(Conflict, match="释放"):
            await speak("one")
        with pytest.raises(BudgetExceeded):
            await speak("new")
        assert len(calls) == 2
        roots = k.db.rows("SELECT DISTINCT root_id FROM activities WHERE kind='reply_speech'")
        assert len(roots) == 1


@pytest.mark.parametrize("change", ["forget", "voice"])
async def test_late_voice_and_cached_voice_obey_current_source_and_config(
    kernel, monkeypatch, change
):
    k = kernel
    chat = k.chat.create()["id"]
    ref, memory, _ = await reply_using_memory(k, chat, "明天在东门集合。")
    route = configure(k)
    delivery = ref.removeprefix("delivery:")
    entered, resume = asyncio.Event(), asyncio.Event()

    async def handle(_):
        entered.set()
        await resume.wait()
        return response(clip("明天在东门集合。"))

    transport(monkeypatch, handle)
    pending = asyncio.create_task(
        k.chat.model_speech.render(chat, delivery, route, 0, None, "play")
    )
    await asyncio.wait_for(entered.wait(), 3)
    if change == "forget":
        k.memory.forget(memory["id"], memory["revision"])
    else:
        setting(k, "models", speech_voice="alloy")
    resume.set()
    with pytest.raises((NotFound, Conflict)):
        await pending
    assert not k.chat.model_speech.cache
    assert (
        k.models.calls()[0]["status"] == "invalidated"
        and k.models.calls()[0]["calculated_micro_usd"] == 29
    )


async def test_unknown_speech_requires_review_before_new_playback(kernel, monkeypatch):
    k = kernel
    route = configure(k)
    chat = k.chat.create()["id"]
    delivery = sent(k, chat, "你好。").removeprefix("delivery:")

    def lost(req):
        raise httpx.ReadTimeout("no receipt", request=req)

    transport(monkeypatch, lost)

    async def speak(key):
        return await k.chat.model_speech.render(chat, delivery, route, 0, None, key)

    with pytest.raises(ModelUnavailable, match="待核对"):
        await speak("one")
    with pytest.raises(Conflict, match="待核对"):
        await speak("two")
    work = k.db.rows("SELECT work_id FROM model_calls")[0]["work_id"]
    args = {
        "detail": "已核对供应商的完成回执",
        "outcome": "succeeded",
        "usage": {"input_tokens": 13, "output_tokens": 8},
    }
    with pytest.raises(ValueError, match="旧音频"):
        k.recovery.resolve(work, WorkResolution(**args, model_reply={"text": "替换内容"}))
    k.recovery.resolve(work, WorkResolution(**args))
    with pytest.raises(Conflict, match="释放"):
        await speak("one")
    assert k.models.calls()[0]["calculated_micro_usd"] == 29
    transport(monkeypatch, lambda _: response(clip("你好。")))
    assert (await speak("new"))[0] == WAVE


async def test_chrome_distinguishes_playable_model_audio_and_text_only(
    tmp_path, clock, chrome, monkeypatch
):
    from playwright.async_api import async_playwright, expect

    original = "请大家到图书馆集合。"
    path = tmp_path / "browser-voice"
    try:
        waveform = synthesis.synthesize(original)
    except synthesis.VoiceUnavailable:
        waveform = WAVE

    def receive(req):
        text = json.loads(req.content)["messages"][-1]["content"]
        return response(clip(text, waveform)) if text == original else response({"content": text})

    transport(monkeypatch, receive)
    async with serve_instance(path, clock, 0) as (k, port), async_playwright() as playwright:
        configure(k)
        chat = k.chat.create("试听")["id"]
        good = sent(k, chat, original)
        bad = sent(k, chat, "另一条已送达的回复。")
        browser = await playwright.chromium.launch(
            channel="chrome", headless=True, chromium_sandbox=True
        )
        try:
            page = await browser.new_page(viewport={"width": 390, "height": 840})
            await page.goto(f"http://127.0.0.1:{port}/#chat")
            await page.locator("#token").fill("isolated-test-admin-token")
            await page.locator("#login-form button").click()
            button = page.locator(f'[data-speak="{good}"]')
            await expect(button).to_have_text("模型朗读")
            await button.click()
            panel = page.locator("#chat-speech")
            player = panel.locator("audio")
            await expect(panel.get_by_role("status")).to_contain_text("模型合成")
            await player.evaluate("el => el.play()")
            assert await player.evaluate("el => el.readyState >= 2 && el.duration > 0")
            await page.locator(f'[data-speak="{bad}"]').click()
            await expect(panel.get_by_role("status")).to_contain_text("没有可播放的音频")
            await expect(player).to_be_hidden()
            assert await player.get_attribute("src") is None
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        finally:
            await browser.close()
