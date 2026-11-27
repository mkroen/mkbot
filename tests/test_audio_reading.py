import asyncio
import json
import os
import re
import subprocess
import wave
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from io import BytesIO
from threading import Event

import pytest
from test_api import TOKEN
from test_api import client as client
from test_browser_workspace import chrome as chrome
from test_conversation_history import invoke
from test_curiosity import actor
from test_internal_chat import model
from test_model_gateway import ScriptedProvider, answer
from test_pdf_reading import FIXTURES, cite, read
from test_reading import confirmed, last_tool, send
from test_remote_jobs import serve_instance

from mkbot.assets import speech
from mkbot.domain.errors import Conflict, ContextInvalidated, NotFound
from mkbot.memory.contracts import MemoryEdit, MemoryProposal
from mkbot.runtime.kernel import Kernel

# Fictional Mandarin notice synthesized locally for this test with Microsoft Huihui Desktop.
NOTICE = (FIXTURES / "library-notice.wav").read_bytes()


def utterance(text, start, end):
    return {"text": text, "start_ms": start, "end_ms": end}


def hearing(monkeypatch, segments):
    seen = []

    def recognize(pcm):
        seen.append(len(pcm))
        return {"engine": "fixture", "language": "zh-CN", "segments": segments(pcm)}

    monkeypatch.setattr(speech, "recognize", recognize)
    return seen


async def chat_quote(k, data=NOTICE, filename="图书馆留言.wav", where=None, expected="集合"):
    chat = k.chat.create("听图书馆留言")["id"]
    asset = k.assets.store(chat, filename, data)
    send(k, chat, "听这条留言，引用集合安排。", asset)

    async def quote():
        receipt = last_tool(provider)
        assert receipt["ok"], receipt
        line = next(line for line in receipt["data"]["text"].splitlines() if expected in line)
        return cite(receipt, line)

    provider = ScriptedProvider(
        read(asset, **(where or {})), quote, answer("我在回复里附了录音出处。")
    )
    model(k, provider)
    done = await k.scheduler.step()
    assert done["result"]["status"] == "completed", done
    assert "reader__read" in {tool.name for tool in provider.requests[0].tools}
    k.chat.deliver()
    source = k.chat.snapshot(chat)["messages"][-1]["reading_sources"][-1]
    assert source["quoted"]
    return chat, asset, source


def frames(wav):
    with wave.open(BytesIO(wav)) as recording:
        assert (recording.getnchannels(), recording.getsampwidth(), recording.getframerate()) == (
            1,
            2,
            speech.RATE,
        )
        return recording.readframes(recording.getnframes())


async def test_installed_mandarin_engine_hears_two_sentences_and_chat_plays_the_quote(
    kernel, monkeypatch
):
    if model_path := os.environ.get("MKBOT_TEST_ZH_VOSK_MODEL"):
        monkeypatch.setenv("MKBOT_VOSK_MODEL", model_path)
    else:
        monkeypatch.delenv("MKBOT_VOSK_MODEL", raising=False)
        if os.name != "nt":
            pytest.skip("需要 Windows 中文听写或 MKBOT_TEST_ZH_VOSK_MODEL 测试模型")
        monkeypatch.setenv("MKBOT_SPEECH_LANG", "zh-CN")
        try:
            heard = speech.recognize(frames(NOTICE))
        except speech.SpeechUnavailable as exc:
            pytest.skip(str(exc))
        assert len(heard["segments"]) >= 2
    chat, asset, source = await chat_quote(kernel)
    passage = kernel.consolidation.source(source["source_ref"])
    location = source["audio"]
    assert passage["reading"]["original_verified"] and "集合" in passage["text"]
    (call,) = confirmed(kernel)
    assert "开会" in json.loads(call["result"])["data"]["text"]
    assert kernel.assets.describe(asset["id"], chat)["reading_format"] == "audio"
    assert 0 < location["clip_start_ms"] < location["clip_end_ms"] <= location["end_ms"]
    pcm = frames(NOTICE)
    assert (
        frames(kernel.reading.audio_clip(source["source_ref"]))
        == pcm[
            location["clip_start_ms"] * speech.BYTES_PER_MS : location["clip_end_ms"]
            * speech.BYTES_PER_MS
        ]
    )


async def test_jump_silence_resume_after_restart_and_forget(tmp_path, clock, monkeypatch):
    path = tmp_path / "legacy"
    silent = bytes(speech.WINDOW_MS * speech.BYTES_PER_MS)
    raw = speech.wav_bytes(silent + frames(NOTICE))
    seen = hearing(
        monkeypatch, lambda pcm: [utterance("请到图书馆集合", 1500, 3000)] if any(pcm) else []
    )
    with closing(Kernel(path, clock)) as k:
        chat, asset, source = await chat_quote(k, raw, where={"audio_ms": 21_234})
        assert source["audio"]["clip_start_ms"] == 21_500
        assert len(seen) == 1
        ref = source["source_ref"]
        assert len(frames(k.reading.audio_clip(ref))) == 1500 * speech.BYTES_PER_MS
        with pytest.raises(NotFound):
            k.reading.read(actor(k, k.chat.create()["id"]), asset["id"], None)

    with closing(Kernel(path, clock)) as k:
        assert k.consolidation.source(ref)["reading"]["original_verified"]
        assert k.reading.audio_clip(ref)
        send(k, chat, "接着听先前漏掉的地方。")
        clock.advance(seconds=12)

        async def first():
            entry = last_tool(provider)["data"]["items"][0]
            assert entry["audio_position"] == {"audio_ms": 0, "offset": 0}
            return read(asset)

        async def catalog():
            receipt = last_tool(provider)["data"]
            assert receipt["next_audio_ms"] == speech.WINDOW_MS and receipt["text"] == ""
            assert "未识别到话语" in receipt["notice"]
            return invoke("reader__list", {})

        provider = ScriptedProvider(
            invoke("reader__list", {}), first, catalog, answer("已经听到末尾。")
        )
        k.models.register("primary", provider)
        done = await k.scheduler.step()
        assert done["result"]["status"] == "completed", done
        assert last_tool(provider)["data"]["items"][0]["audio_position"] == {
            "audio_ms": None,
            "offset": 0,
        }
        assert len(seen) == 2
        memory = k.memory.propose(
            MemoryProposal(kind="fact", subjects=["self"], content="集合安排", source_refs=[ref]),
            operator=True,
        )
        k.memory.forget(memory["id"], memory["revision"])
        assert k.consolidation.source(ref)["redacted"]
        with pytest.raises(NotFound):
            k.reading.audio_clip(ref)
        assert not k.db.rows("SELECT * FROM audio_transcripts")
        assert not k.db.rows("SELECT * FROM audio_transcript_reads")


async def test_receipt_and_utterance_timestamps_require_the_bound_recording(kernel, monkeypatch):
    k = kernel
    hearing(
        monkeypatch, lambda _: [utterance("今天开会", 0, 1800), utterance("图书馆集合", 2500, 4900)]
    )
    _, _, source = await chat_quote(k)
    call = k.db.rows("SELECT * FROM tool_calls WHERE tool='reader__read'")[0]
    original = json.loads(call["result"])["data"]
    with k.db.transaction() as tx:
        for bad in ({"audio": original["audio"] | {"clip_end_ms": 3500}}, {"text": "另外的安排"}):
            with pytest.raises(ValueError):
                k.reading.verify_receipt(tx, call, original | bad)
        k.reading.verify_receipt(tx, call, original)
        tx.execute("DELETE FROM audio_transcript_reads WHERE call_id=?", (call["id"],))
        with pytest.raises(ValueError):
            k.reading.verify_receipt(tx, call, original)
        tx.execute("UPDATE audio_transcripts SET body=replace(body,'集合','出发')")
    assert not k.consolidation.source(source["source_ref"])["reading"]["original_verified"]
    with pytest.raises(Conflict, match="无法核对"):
        k.reading.audio_clip(source["source_ref"])


def test_forget_during_recognition_discards_the_late_transcript(kernel, monkeypatch):
    k = kernel
    chat = k.chat.create()["id"]
    asset = k.assets.store(chat, "留言.wav", NOTICE)
    event = send(k, chat, "有一条留言。", asset)
    aid = actor(k, chat)
    memory = k.memory.propose(
        MemoryProposal(
            kind="fact", subjects=["self"], content="留言", source_refs=["event:" + event]
        ),
        operator=True,
    )
    entered, release = Event(), Event()

    def slow(_):
        entered.set()
        assert release.wait(10)
        return [utterance("集合", 1000, 2000)]

    hearing(monkeypatch, slow)
    with ThreadPoolExecutor(max_workers=1) as pool:
        work = pool.submit(k.reading.read, aid, asset["id"], None)
        try:
            assert entered.wait(10)
            k.memory.forget(memory["id"], memory["revision"])
        finally:
            release.set()
        with pytest.raises((ContextInvalidated, NotFound)):
            work.result(10)
    assert not k.db.rows("SELECT * FROM audio_transcripts")


async def test_unavailable_engine_preserves_bookmark_and_reports_failure(kernel, monkeypatch):
    def missing(_):
        raise speech.SpeechUnavailable("未安装离线语言包")

    monkeypatch.setattr(speech, "recognize", missing)
    chat = kernel.chat.create()["id"]
    asset = kernel.assets.store(chat, "留言.wav", NOTICE)
    send(kernel, chat, "请听留言。", asset)
    provider = ScriptedProvider(read(asset), answer("这次无法听写。"))
    model(kernel, provider)
    assert (await kernel.scheduler.step())["result"]["status"] == "completed"
    assert last_tool(provider)["error"] == "未安装离线语言包" and not confirmed(kernel)
    assert not kernel.db.rows("SELECT * FROM audio_transcripts")


@pytest.mark.parametrize(
    ("extension", "codec"),
    [
        ("mp3", "libmp3lame"),
        ("m4a", "aac"),
        ("aac", "aac"),
        ("ogg", "libopus"),
        ("webm", "libopus"),
        ("flac", "flac"),
        ("wav", "pcm_s24le"),
    ],
)
def test_decoded_windows_cover_every_sample_across_silence(tmp_path, extension, codec):
    from imageio_ffmpeg import get_ffmpeg_exe

    # AAC encoder priming used to shorten the first window to 19.968 s. Speech begins after it.
    source = tmp_path / "input.wav"
    source.write_bytes(
        speech.wav_bytes(
            bytes(22_500 * speech.BYTES_PER_MS)
            + frames(NOTICE)
            + bytes(16_000 * speech.BYTES_PER_MS)
        )
    )
    encoded = tmp_path / f"notice.{extension}"
    subprocess.run(
        [
            get_ffmpeg_exe(),
            "-loglevel",
            "error",
            "-i",
            str(source),
            "-c:a",
            codec,
            str(encoded),
        ],
        check=True,
    )
    reference = subprocess.run(
        [
            get_ffmpeg_exe(),
            "-loglevel",
            "error",
            "-i",
            str(encoded),
            "-ac",
            "1",
            "-ar",
            str(speech.RATE),
            "-f",
            "s16le",
            "pipe:1",
        ],
        capture_output=True,
        check=True,
    ).stdout
    raw, fmt = encoded.read_bytes(), speech.container(encoded.name, None)
    heard = []
    for start in (0, 20_000, 40_000):
        pcm, more = speech.decode(raw, fmt, start)
        assert more == (start < 40_000)
        heard.append(pcm)
    assert len(heard[0]) == len(heard[1]) == 20_000 * speech.BYTES_PER_MS
    assert not any(heard[0]) and any(heard[1])
    assert b"".join(heard) == reference


def test_audio_playback_checks_source_owner_audience_and_revision(client, monkeypatch):
    k = client.app.state.kernel
    hearing(
        monkeypatch,
        lambda _: [utterance("今天开会", 0, 1800), utterance("去图书馆集合", 2500, 4900)],
    )
    chat, _, source = asyncio.run(chat_quote(k))
    ref = source["source_ref"]
    memory = k.memory.propose(
        MemoryProposal(kind="fact", subjects=["self"], content="听了留言。", source_refs=[ref]),
        operator=True,
    )
    scoped = f"/api/originals/memory/{memory['id']}/{ref}"
    params = {"revision": memory["revision"], "audience": chat, "view": "audio-clip"}
    response = client.get(scoped, params=params)
    assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
    assert (
        frames(response.content)
        == frames(NOTICE)[2500 * speech.BYTES_PER_MS : 4900 * speech.BYTES_PER_MS]
    )
    assert client.get(scoped, params=params | {"audience": "other"}).status_code == 404
    client.headers.pop("Authorization")
    assert client.get("/api/reading/audio-clip/" + ref).status_code == 401
    k.memory.revise(
        memory["id"],
        MemoryEdit(
            expected_revision=memory["revision"],
            use_scope=["@self"],
            disclosure_scope=["@self"],
            allow_wider_sharing=True,
        ),
    )
    assert (
        client.get(scoped, params=params, headers={"Authorization": f"Bearer {TOKEN}"}).status_code
        == 404
    )


@pytest.mark.parametrize("width", [390, 1280])
async def test_chrome_replays_only_cited_audio_and_drops_it_on_close(
    tmp_path, clock, chrome, width, monkeypatch
):
    from playwright.async_api import async_playwright, expect

    path = tmp_path / "listen"
    hearing(
        monkeypatch,
        lambda _: [
            utterance("今天开会", 0, 1800),
            utterance("去图书馆集合", 2500, 4900),
        ],
    )
    with closing(Kernel(path, clock)) as k:
        await chat_quote(k)
    async with serve_instance(path, clock, 0) as (_, port), async_playwright() as pw:
        browser = await pw.chromium.launch(channel="chrome", headless=True, chromium_sandbox=True)
        try:
            page = await browser.new_page(viewport={"width": width, "height": 840})
            await page.goto(f"http://127.0.0.1:{port}/#chat")
            await page.locator("#token").fill("isolated-test-admin-token")
            await page.locator("#login-form button").click()
            await page.get_by_text("本轮引用的资料（1 段）", exact=True).click()
            await page.get_by_role("button", name="图书馆留言.wav · 语音转写").click()
            await expect(page.locator("#memory-source-text")).to_have_text("去图书馆集合")
            await expect(page.locator("#memory-source-status")).to_contain_text("0:02.5–0:04.9")
            player = page.locator("#memory-audio-player")
            await page.get_by_text("回听这段原声", exact=True).click()
            await expect(player).to_be_visible()
            await expect(player).to_have_js_property("duration", 2.4)
            await player.evaluate("(el) => el.play()")
            await expect(player).to_have_js_property("ended", True, timeout=8000)
            assert await player.evaluate("(el) => el.currentTime") == pytest.approx(2.4)
            bounds = await player.bounding_box()
            assert bounds["x"] + bounds["width"] <= width
            await page.locator("#memory-source-close").click()
            await expect(player).not_to_have_attribute("src", re.compile(".+"))
        finally:
            await browser.close()
