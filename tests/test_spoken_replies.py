import asyncio
import io
import os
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
from test_conversation_history import fact, reviewed, sent
from test_internal_chat import model
from test_model_gateway import ScriptedProvider, answer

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
