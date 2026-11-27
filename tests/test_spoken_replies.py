import asyncio
import io
import os
import re
import shutil
import subprocess
import sys
import wave
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta
from threading import Event

import pytest
from test_api import client as client
from test_browser_workspace import chrome as chrome
from test_conversation_history import fact, reviewed, sent
from test_internal_chat import model
from test_model_gateway import ScriptedProvider, answer
from test_remote_jobs import serve_instance

from mkbot.assets import speech, synthesis
from mkbot.channels.internal import ChatMessage
from mkbot.domain.errors import NotFound
from mkbot.memory.contracts import MemoryEdit
from mkbot.runtime.kernel import Kernel


def url(chat, ref):
    return f"/api/chat/conversations/{chat}/replies/{ref.split(':', 1)[-1]}/speech"


async def reply_using_memory(k, chat, text, *, valid_until=None):
    (source,) = reviewed(k, chat, ["约在东门见"])
    memory = fact(k, source, "约在东门见", valid_until=valid_until)
    provider = ScriptedProvider(answer(text))
    model(k, provider)
    k.chat.send(chat, ChatMessage(request_id="ask", text="请确认集合通知。", reply_to=source))
    await k.scheduler.step()
    reply = k.chat.snapshot(chat)["messages"][-1]
    assert reply["role"] == "assistant" and reply["text"] == text
    return reply["id"], memory, provider


@pytest.mark.parametrize(
    "body",
    [
        "中文段落🌿安好。" * 131 + "最后一行。",
        "不带标点" * 250,
        " " * 3000 + "开头！" + "\n" * 1000 + "结尾" + " " * 2000,
        "a long English sentence " * 46 + "end.",
    ],
)
def test_passages_reach_the_last_character(body):
    start, parts = 0, []
    while start < len(body):
        part, end = synthesis.passage(body, start)
        assert part == body[start:end].strip()
        assert 0 < len(part) <= synthesis.CHUNK_CHARS
        assert start < end <= len(body)
        parts.append(part)
        start = end
    assert "".join("".join(parts).split()) == "".join(body.split())


def test_web_playback_stops_when_the_declared_plugin_is_unavailable(client, monkeypatch):
    from test_scheduler import setting

    k = client.app.state.kernel
    chat = k.chat.create()["id"]
    ref = sent(k, chat, "已经送达")
    monkeypatch.setattr(synthesis, "synthesize", lambda _: pytest.fail("没有启用朗读插件"))
    for plugin in (None, "uninstalled"):
        setting(k, "models", playback_plugin=plugin)
        message = k.chat.snapshot(chat, speech=ref)
        assert message["speech_version"] is None and not message["messages"][-1]["can_read_aloud"]
        assert client.post(url(chat, ref)).status_code == 503


def test_only_current_sent_text_is_read_and_retries_do_not_create_work(client, monkeypatch):
    k = client.app.state.kernel
    chat, other = (k.chat.create()["id"] for _ in range(2))
    body = "送达后的正文。" * 58
    ref = sent(k, chat, body)
    (incoming,) = reviewed(k, chat, ["用户的来信"])
    audio = speech.wav_bytes(b"\x01\x00" * 3200)
    calls = []

    def synthesize(text):
        calls.append(text)
        return audio

    monkeypatch.setattr(synthesis, "synthesize", synthesize)
    base = f"/api/chat/conversations/{chat}"
    item = client.get(base, params={"speech": ref}).json()
    assert item["speech_version"] == synthesis.version(body)
    assert next(row for row in item["messages"] if row["id"] == ref)["can_read_aloud"]
    first = client.post(url(chat, ref), json={"text": "绝不能被读出的替换内容"})
    assert first.content == audio and first.headers["content-type"] == "audio/wav"
    assert "no-store" in first.headers["cache-control"]
    version = first.headers["x-speech-version"]
    end = int(first.headers["x-speech-end"])
    assert first.headers["x-speech-start"] == "0" and 0 < end < len(body)
    assert first.headers["x-speech-total"] == str(len(body))
    for _ in range(2):
        again = client.post(url(chat, ref), params={"start": end, "version": version})
        assert again.content == audio and again.headers["x-speech-end"] == str(len(body))
    assert calls == [body[:end], body[end:], body[end:]]
    assert (
        client.post(url(chat, ref), params={"start": end, "version": "f" * 64}).status_code == 409
    )
    for start in (-1, len(body), len(body) + 9):
        assert client.post(url(chat, ref), params={"start": start}).status_code == 422
    for target in (url(other, ref), url(chat, incoming)):
        assert client.post(target).status_code == 404
    assert (
        client.get(f"/api/chat/conversations/{other}", params={"speech": ref}).json()[
            "speech_version"
        ]
        is None
    )
    assert len(k.models.calls()) == 0 and len(k.outbox.list()) == 1
    client.headers.pop("Authorization")
    assert client.post(url(chat, ref)).status_code == 401
    assert len(calls) == 3


def test_break_after_markdown_divider_includes_the_following_text():
    body = "---\n" + "中文" * synthesis.CHUNK_CHARS
    part, end = synthesis.passage(body, 0)
    assert "中文" in part and part == body[:end]


def test_espeak_uses_plain_utf8_and_streamed_sample_count(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/espeak-ng")
    monkeypatch.delenv("MKBOT_TTS_VOICE", raising=False)
    raw = bytearray(speech.wav_bytes(b"\x12\x34" * 3200))
    raw[4:8] = (0x7FFFF024).to_bytes(4, "little")
    raw[40:44] = (0x7FFFF000).to_bytes(4, "little")
    text = "请朗读 <audio>，包含引号和换行。\n第二行"

    def run(args, **options):
        assert args == ["/usr/bin/espeak-ng", "--stdin", "--stdout", "-b", "1", "-v", "cmn"]
        assert options["input"] == text.encode("utf-8")
        return subprocess.CompletedProcess(args, 0, bytes(raw), b"")

    monkeypatch.setattr(subprocess, "run", run)
    with wave.open(io.BytesIO(synthesis.synthesize(text))) as reader:
        assert reader.getnframes() == 3200
        assert reader.readframes(3200) == raw[44:]


def test_pending_and_textless_deliveries_never_reach_the_voice(kernel, monkeypatch):
    chat = kernel.chat.create()["id"]
    empty = sent(kernel, chat, "   ")
    draft = kernel.outbox.enqueue("pending", chat, {"text": "尚未送达"})["id"]
    monkeypatch.setattr(synthesis, "synthesize", lambda _: pytest.fail("不可读消息调用了声音"))
    for key in (draft, empty.removeprefix("delivery:")):
        with pytest.raises(NotFound):
            kernel.chat.spoken_reply(chat, key)
    (visible,) = kernel.chat.snapshot(chat)["messages"]
    assert not visible["can_read_aloud"]


def test_forget_while_synthesizing_withholds_already_generated_bytes(client, monkeypatch):
    k = client.app.state.kernel
    chat = k.chat.create()["id"]
    ref, memory, provider = asyncio.run(reply_using_memory(k, chat, "明天在东门集合。"))
    entered, resume = Event(), Event()

    def delayed(_):
        entered.set()
        assert resume.wait(10)
        return speech.wav_bytes(b"\x01\x00" * 3200)

    monkeypatch.setattr(synthesis, "synthesize", delayed)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(client.post, url(chat, ref))
        try:
            assert entered.wait(6)
            k.memory.forget(memory["id"], memory["revision"])
        finally:
            resume.set()
        response = pending.result(timeout=6)
    assert response.status_code == 404 and response.headers["content-type"] != "audio/wav"
    result = client.get(f"/api/chat/conversations/{chat}", params={"speech": ref}).json()
    assert result["speech_version"] is None
    assert not next(row for row in result["messages"] if row["id"] == ref)["can_read_aloud"]
    assert client.post(url(chat, ref)).status_code == 404
    assert len(provider.requests) == 1


@pytest.mark.parametrize("change", ["correct", "expire"])
async def test_corrected_or_expired_basis_removes_only_its_read_aloud_button(kernel, clock, change):
    chat = kernel.chat.create()["id"]
    expiry = clock.now() + timedelta(minutes=30)
    ref, memory, _ = await reply_using_memory(kernel, chat, "约在东门见。", valid_until=expiry)
    other = sent(kernel, chat, "请带一把雨伞。")

    def buttons():
        items = kernel.chat.snapshot(chat)["messages"]
        return {m["id"] for m in items if m.get("can_read_aloud")}

    assert buttons() == {ref, other}
    if change == "correct":
        kernel.memory.revise(
            memory["id"], MemoryEdit(expected_revision=memory["revision"], content="改在西门见。")
        )
    else:
        clock.advance(seconds=1800)
    assert buttons() == {other}
    with pytest.raises(NotFound):
        kernel.chat.spoken_reply(chat, ref.removeprefix("delivery:"))


def test_unavailable_timeout_and_silent_engines_return_no_audio(client, monkeypatch):
    k = client.app.state.kernel
    chat = k.chat.create()["id"]
    ref = sent(k, chat, "请检查声音。")
    monkeypatch.setattr(shutil, "which", lambda _: "/test/espeak-ng")

    def no_voice(*args, **kwargs):
        raise FileNotFoundError

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("speech", 35)

    monkeypatch.setattr(subprocess, "run", no_voice)
    assert client.post(url(chat, ref)).status_code == 503
    monkeypatch.setattr(subprocess, "run", timeout)
    assert "超时" in client.post(url(chat, ref)).json()["detail"]
    for raw in (
        b"broken",
        speech.wav_bytes(bytes(6400)),
        speech.wav_bytes(b"\x01\x00" * 200)[:-10],
    ):
        with pytest.raises(ValueError):
            synthesis.playable_wave(raw)


def test_legacy_delivery_survives_restart_and_is_spoken_by_an_installed_voice(
    tmp_path, clock, monkeypatch
):
    path = tmp_path / "older-chat"
    body = "今天下午三点开会。请大家到图书馆集合。"
    with closing(Kernel(path, clock)) as k:
        chat = k.chat.create()["id"]
        ref = sent(k, chat, body)
    with closing(Kernel(path, clock)) as k:
        try:
            audio, end, total, version = k.chat.spoken_reply(chat, ref.removeprefix("delivery:"))
        except synthesis.VoiceUnavailable as exc:
            pytest.skip(str(exc))
        assert end == total == len(body) and version == synthesis.version(body)
        with wave.open(io.BytesIO(audio)) as reader:
            assert 1 < reader.getnframes() / reader.getframerate() < 20
        if model_path := os.environ.get("MKBOT_TEST_ZH_VOSK_MODEL"):
            monkeypatch.setenv("MKBOT_VOSK_MODEL", model_path)
        elif os.name != "nt" and not os.environ.get("MKBOT_VOSK_MODEL"):
            pytest.skip("需要本机中文识别器来核对生成的语音")
        else:
            monkeypatch.setenv("MKBOT_SPEECH_LANG", "zh-CN")
        try:
            heard = speech.transcribe(audio, "wav", 0)
        except speech.SpeechUnavailable as exc:
            pytest.skip(str(exc))
        words = "".join(segment[2] for segment in heard["segments"]).replace(" ", "")
        assert "开会" in words and "图书馆" in words, words
        assert len(k.outbox.list()) == 1 and not k.models.calls()


@pytest.mark.parametrize(("width", "change"), [(390, "correct"), (1280, "forget")])
async def test_chrome_plays_continuation_and_releases_revoked_reply(
    tmp_path, clock, chrome, width, change, monkeypatch
):
    from playwright.async_api import async_playwright, expect

    path = tmp_path / "speaker"
    with closing(Kernel(path, clock)) as k:
        chat = k.chat.create("语音测试")["id"]
        body = "请去图书馆集合。" + " " * synthesis.CHUNK_CHARS + "请带蓝色雨衣。"
        _, memory, _ = await reply_using_memory(k, chat, body)
    if os.name != "nt" and not shutil.which("espeak-ng"):
        monkeypatch.setattr(
            synthesis, "synthesize", lambda _: speech.wav_bytes(b"\x01\x00" * 32_000)
        )
    async with serve_instance(path, clock, 0) as (active, port), async_playwright() as pw:
        browser = await pw.chromium.launch(channel="chrome", headless=True, chromium_sandbox=True)
        try:
            page = await browser.new_page(viewport={"width": width, "height": 840})
            await page.goto(f"http://127.0.0.1:{port}/#chat")
            await page.locator("#token").fill("isolated-test-admin-token")
            await page.locator("#login-form button").click()
            await page.get_by_role("button", name="朗读这条回复").click()
            panel = page.locator("#chat-speech")
            player = panel.locator("audio")
            await expect(player).to_be_visible(timeout=15000)
            await player.evaluate("el => el.play()")
            await expect(panel.get_by_role("status")).to_contain_text("第 2 段", timeout=20000)
            await expect(panel.get_by_role("button", name="下一段")).to_be_disabled()
            await panel.get_by_role("button", name="上一段").click()
            await expect(panel.get_by_role("status")).to_contain_text("字，共", timeout=15000)
            assert "第 1 段" in await panel.get_by_role("status").inner_text()
            await player.evaluate("el => el.pause()")
            bounds = await player.bounding_box()
            assert bounds["x"] >= 0 and bounds["x"] + bounds["width"] <= width
            original = await player.get_attribute("src")
            if change == "forget":
                active.memory.forget(memory["id"], memory["revision"])
            else:
                active.memory.revise(
                    memory["id"],
                    MemoryEdit(expected_revision=memory["revision"], content="集合地点改为西门。"),
                )
            await expect(panel).to_be_hidden(timeout=6500)
            await expect(page.get_by_role("button", name="朗读这条回复")).to_have_count(0)
            await expect(player).not_to_have_attribute("src", re.compile(".+"))
            assert not await page.evaluate("u => fetch(u).then(() => true, () => false)", original)
        finally:
            await browser.close()


async def test_switching_chats_during_synthesis_and_retrying_the_new_reply(
    tmp_path, clock, chrome, monkeypatch
):
    from playwright.async_api import async_playwright, expect

    path = tmp_path / "switch"
    with closing(Kernel(path, clock)) as k:
        first = k.chat.create("旧会话")["id"]
        second = k.chat.create("新会话")["id"]
        sent(k, first, "旧回复")
        sent(k, second, "新的回复")
    started, resume, finished = Event(), Event(), Event()
    calls = []

    def synthesize(text):
        calls.append(text)
        if text == "旧回复":
            started.set()
            assert resume.wait(15)
            finished.set()
        elif calls.count(text) == 1:
            raise synthesis.VoiceUnavailable("声音暂时不可用")
        return speech.wav_bytes(b"\x01\x00" * 32000)

    monkeypatch.setattr(synthesis, "synthesize", synthesize)
    async with serve_instance(path, clock, 0) as (_, port), async_playwright() as pw:
        browser = await pw.chromium.launch(channel="chrome", headless=True, chromium_sandbox=True)
        try:
            page = await browser.new_page(viewport={"width": 1280, "height": 840})
            await page.goto(f"http://127.0.0.1:{port}/#chat")
            await page.locator("#token").fill("isolated-test-admin-token")
            await page.locator("#login-form button").click()
            speak = page.get_by_role("button", name="朗读这条回复")
            panel = page.locator("#chat-speech")
            await page.locator(f'[data-conversation="{first}"]').click()
            await speak.click()
            assert await asyncio.to_thread(started.wait, 5)
            await page.locator(f'[data-conversation="{second}"]').click()
            await expect(panel).to_be_hidden()
            await speak.click()
            await expect(panel.get_by_role("status")).to_have_text("声音暂时不可用")
            await panel.get_by_role("button", name="重试").click()
            await expect(panel.locator("audio")).to_have_js_property("duration", 2)
            resume.set()
            assert await asyncio.to_thread(finished.wait, 5)
            await expect(panel.get_by_role("status")).to_contain_text("共 4 字")
            await panel.get_by_role("button", name="关闭朗读").click()
            await expect(panel.locator("audio")).not_to_have_attribute("src", re.compile(".+"))
            assert calls == ["旧回复", "新的回复", "新的回复"]
        finally:
            resume.set()
            await browser.close()
