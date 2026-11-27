"""QQ 原生语音沿着签名收件、受众审阅、原句引用及渠道撤回流转。"""

import asyncio
import base64
import json
import os
import re
import sqlite3
from contextlib import closing
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from mkbot_channel_onebot.inbox import prepare_media, receive
from mkbot_channel_onebot.protocol import client_for, native_message, proof, segment
from mkbot_channel_onebot.records import fetch_record
from test_audio_reading import NOTICE, frames, hearing, utterance
from test_browser_workspace import chrome as chrome
from test_internal_chat import model, png
from test_model_gateway import ScriptedProvider
from test_onebot import ACCOUNT, ADMIN, PEER, TOKEN, config, connect, packet, receive_at, signed
from test_onebot import platform as platform
from test_onebot_recall import post, recall
from test_pdf_reading import cite, read
from test_reading import last_tool
from test_remote_jobs import serve_instance
from test_scheduler import choice, enable, setting

from mkbot.api.app import create_app
from mkbot.assets import speech
from mkbot.domain.errors import Conflict, NotFound
from mkbot.domain.models import SleepRequest
from mkbot.runtime.kernel import Kernel
from mkbot.storage.database import SCHEMA_VERSION, encode


def inline(raw):
    return "base64://" + base64.b64encode(raw).decode()


def assigned(request):
    body = next(m.content for m in request.messages if m.content.startswith("当前会话的最近记录"))
    return [row for row in json.loads(body.split("\n", 1)[1]) if row["assigned"]]


@pytest.mark.parametrize("group", [None, 61009], ids=["private-asr", "group-converted"])
async def test_signed_voice_survives_sleep_and_restart_and_withdraws_original_quote(
    tmp_path, clock, platform, monkeypatch, group
):
    path = tmp_path / "voice"
    secret_suffix = "local-signature-placeholder"
    headers = {"Authorization": "Bearer " + ADMIN}
    if group is None:
        if model_path := os.environ.get("MKBOT_TEST_ZH_VOSK_MODEL"):
            monkeypatch.setenv("MKBOT_VOSK_MODEL", model_path)
        else:
            monkeypatch.delenv("MKBOT_VOSK_MODEL", raising=False)
            monkeypatch.setenv("MKBOT_SPEECH_LANG", "zh-CN")
            try:
                speech.recognize(frames(NOTICE))
            except speech.SpeechUnavailable as exc:
                pytest.skip(str(exc))
        body = [
            segment("record", file="opaque.silk", url=platform.url + "/direct?" + secret_suffix)
        ]
        platform.media["/direct"] = NOTICE
    else:
        hearing(monkeypatch, lambda _: [utterance("图书馆集合", 2400, 3900)])
        platform.media["/source"] = b"\x02#!SILK_V3"
        platform.media["/converted"] = NOTICE
        platform.voice_files["opaque.silk"] = {"url": platform.url + "/converted?" + secret_suffix}
        body = [
            segment("at", qq=ACCOUNT),
            segment("record", file="opaque.silk", url=platform.url + "/source?" + secret_suffix),
        ]
    original = packet(clock, body, group=group, mid=-45)
    with TestClient(create_app(path, ADMIN, clock=clock)) as client:
        k = client.app.state.kernel
        connect(k, platform)
        wake = clock.now() + timedelta(hours=1)
        k.lifecycle.request_sleep(SleepRequest(earliest_wake_at=wake, latest_wake_at=wake))
        post(client, original)
        body[-1]["data"]["url"] += "-renewed"
        post(client, original)
        [inbox] = client.get("/api/inbox", headers=headers).json()
        assert inbox["voice_records"] == ["pending"] and "[语音]" in inbox["payload"]["text"]
        assert secret_suffix not in str(inbox) and not platform.requests
        assert not k.db.rows("SELECT id FROM assets") and not k.db.rows(
            "SELECT id FROM model_calls"
        )

    async def listen():
        request = provider.requests[-1]
        assert "reader__read" in {tool.name for tool in request.tools}
        [event] = assigned(request)
        [attachment] = event["attachments"]
        assert attachment["model_access"] == "reader" and attachment["reading_format"] == "audio"
        assert secret_suffix not in str(request) and "opaque.silk" not in str(request)
        return read(attachment)

    async def quote():
        receipt = last_tool(provider)
        assert receipt["ok"], receipt
        spoken = receipt["data"]["text"]
        if group is None:
            assert "开会" in spoken
        return cite(receipt, next(line for line in spoken.splitlines() if "集合" in line))

    async def reply():
        receipt = last_tool(provider)
        assert receipt["ok"] and "集合" in receipt["data"]["text"]
        return choice("reply", text="听到了，你说的是“" + receipt["data"]["text"] + "”。")

    provider = ScriptedProvider(listen, quote, reply)
    with closing(Kernel(path, clock)) as k:
        enable(k, provider, debounce_seconds=0, conversation_cooldown_seconds=0)
        clock.advance(seconds=3600)
        for _ in range(3):
            await k.scheduler.step()
            if provider.requests:
                break
        assert len(provider.requests) == 3, k.activities.list()
        assert k.inbox.list()[0]["voice_records"] == ["transcribed"]
        assert (await k.onebot.dispatch_once())["status"] == "sent"
        [(endpoint, message)] = platform.posts
        assert endpoint == ("/send_private_msg" if group is None else "/send_group_msg")
        assert message["user_id" if group is None else "group_id"] == (
            PEER if group is None else group
        )
        assert message["message"][0] == segment("reply", id="-45")
        assert "集合" in message["message"][1]["data"]["text"]
        assert all(
            auth is None if method == "GET" else auth == "Bearer " + TOKEN
            for method, _, auth in platform.requests
        )
        assert platform.conversions == (
            [] if group is None else [{"file": "opaque.silk", "out_format": "wav"}]
        )
        [stored] = k.db.rows("SELECT asset_id,locator FROM onebot_media")
        assert stored["locator"] is None
        assert k.assets.read(stored["asset_id"], inbox["conversation_id"]) == NOTICE
        with pytest.raises(NotFound):
            k.assets.read(stored["asset_id"], "onebot:" + ACCOUNT + ":private:99")
        setting(k, "scheduler", enabled=False)

    with TestClient(create_app(path, ADMIN, clock=clock)) as client:
        k = client.app.state.kernel

        def channel_delivery():
            return client.get("/api/channels/onebot", headers=headers).json()["deliveries"][0]

        [source] = channel_delivery()["voice_quotes"]
        location = source["audio"]
        clip_url = "/api/reading/audio-clip/" + source["source_ref"]
        clip = client.get(clip_url, headers=headers)
        assert clip.status_code == 200
        assert (
            frames(clip.content)
            == frames(NOTICE)[
                location["clip_start_ms"] * speech.BYTES_PER_MS : location["clip_end_ms"]
                * speech.BYTES_PER_MS
            ]
        )
        post(client, recall(original))
        post(client, original)
        assert k.inbox.list()[0]["voice_records"] == ["withdrawn"]
        assert not channel_delivery()["voice_quotes"]
        assert client.get(clip_url, headers=headers).status_code == 404
        assert not k.db.rows("SELECT * FROM audio_transcripts")
        with pytest.raises(NotFound):
            k.assets.read(stored["asset_id"])
        assert len(platform.posts) == 1


async def test_shared_conversion_requires_configured_directory_and_account(
    tmp_path, platform, kernel
):
    cfg = config(platform)
    connect(kernel, platform)
    root = tmp_path / "shared"
    root.mkdir()
    file = root / "result.wav"
    file.write_bytes(NOTICE)
    locator = encode({"file": "reply.silk", "url": None})
    platform.voice_files["reply.silk"] = {"file": str(file)}
    async with client_for(cfg) as client:

        async def fetch(value):
            async def verify():
                await kernel.onebot.verify_account(client, cfg, kernel.onebot.config()[1])

            return await fetch_record(client, cfg, value, lambda: None, verify)

        with pytest.raises(ValueError, match="共享目录"):
            await fetch(locator)
        cfg = cfg.model_copy(update={"record_directory": str(root)})
        assert await fetch(locator) == ("QQ语音.wav", NOTICE)
        outside = tmp_path / "other.wav"
        outside.write_bytes(NOTICE)
        platform.voice_files["reply.silk"] = {"file": str(outside)}
        with pytest.raises(ValueError, match="共享目录"):
            await fetch(locator)
        before = list(platform.requests)
        with pytest.raises(ValueError):
            await fetch(encode({"file": str(file)}))
        assert platform.requests == before
        platform.account += 1
        with pytest.raises(Conflict, match="账号"):
            await fetch(locator)
        assert platform.requests[len(before) :] == [("POST", "/get_login_info", "Bearer " + TOKEN)]


async def test_invalid_record_stays_unheard_while_other_media_remain_in_order(kernel, platform):
    connect(kernel, platform)
    body = [
        segment("record", file=inline(b"not audio")),
        segment("image", file=inline(png())),
        segment("record", file=inline(NOTICE)),
    ]
    receive_at(kernel, platform, body=body)
    provider = ScriptedProvider(choice())
    setting(kernel, "scheduler", enabled=True, autonomous_enabled=False, debounce_seconds=0)
    model(kernel, provider, vision=True)
    assert (await kernel.scheduler.step())["result"]["status"] == "completed"
    [bad, image, voice] = assigned(provider.requests[0])[0]["attachments"]
    assert bad["model_access"] == "unavailable" and "id" not in bad
    assert image["kind"] == "image" and voice["reading_format"] == "audio"
    assert kernel.inbox.list()[0]["voice_records"] == ["unavailable", "ready"]
    assert not kernel.db.rows("SELECT * FROM audio_transcripts") and not platform.requests


async def test_expired_unopened_record_drops_locator_and_ignores_late_replay(
    kernel, clock, platform
):
    connect(kernel, platform)
    original = packet(clock, [segment("record", file="expired.silk")])
    receive(kernel, config(platform), original)
    provider = ScriptedProvider()
    enable(kernel, provider, debounce_seconds=0, max_message_age_hours=1)
    clock.advance(seconds=3601)
    await kernel.scheduler.step()
    receive(kernel, config(platform), original)
    assert kernel.inbox.list()[0]["decision"] == "expired"
    assert kernel.db.rows("SELECT state,locator FROM onebot_media") == [
        {"state": "unavailable", "locator": None}
    ]
    assert not platform.requests and not provider.requests


@pytest.mark.parametrize("change", ["recall", "settings"])
async def test_stop_between_platform_conversion_and_content_download(kernel, platform, change):
    k = kernel
    connect(k, platform)
    event = packet(k.clock, [segment("record", file="clip.silk")])
    platform.voice_files["clip.silk"] = {"url": platform.url + "/converted"}
    platform.media["/converted"] = NOTICE
    receive(k, config(platform), event)
    route = k.inbox.list()[0]["conversation_id"]
    activity = k.activities.claim(k.scheduler._claim_batch(route))
    platform.mode = "hold_record"
    pending = asyncio.create_task(prepare_media(k, activity))
    try:
        assert await asyncio.to_thread(platform.waiting.wait, 3)
        if change == "recall":
            receive(k, config(platform), recall(event))
        else:
            setting(k, "onebot", enabled=False)
    finally:
        platform.release.set()
        await pending
    assert not any(method == "GET" for method, *_ in platform.requests)
    assert not k.db.rows("SELECT id FROM assets")
    assert k.inbox.list()[0]["voice_records"] == ["withdrawn" if change == "recall" else "pending"]


async def test_deferred_conversion_recovers_after_shared_account_cooldown_without_replay(
    tmp_path, platform, clock
):
    path = tmp_path / "wait"
    with closing(Kernel(path, clock)) as k:
        connect(k, platform)
        platform.mode = "login_outage"
        parts = [segment("record", file=name) for name in ("first.silk", "second.silk")]
        route = receive_at(k, platform, body=parts)
        revisit = (clock.now() + timedelta(minutes=1)).isoformat(timespec="microseconds")
        provider = ScriptedProvider(choice("defer", revisit_at=revisit))
        enable(k, provider, debounce_seconds=0)
        await k.scheduler.step()
        assert k.inbox.list()[0]["voice_records"] == ["retry", "retry"]
        assert platform.requests == [("POST", "/get_login_info", "Bearer " + TOKEN)]
        k.outbox.enqueue("reply", route, {"text": "另一份已准备好的回复"})
        assert await k.onebot.dispatch_once() is None
        assert len(platform.requests) == 1
    with closing(Kernel(path, clock)) as k:
        platform.mode = "ok"
        platform.voice_files.update(
            dict.fromkeys(["first.silk", "second.silk"], {"base64": inline(NOTICE)})
        )
        clock.advance(seconds=61)
        provider = ScriptedProvider(choice())
        k.models.register("primary", provider)
        assert (await k.scheduler.step())["result"]["status"] == "completed"
        [entry] = assigned(provider.requests[0])
        assert [a["reading_format"] for a in entry["attachments"]] == ["audio", "audio"]
        assert k.inbox.list()[0]["voice_records"] == ["ready", "ready"]
        assert [v["file"] for v in platform.conversions] == ["first.silk", "second.silk"]
        assert all(row["locator"] is None for row in k.db.rows("SELECT locator FROM onebot_media"))
        assert (await k.onebot.dispatch_once())["status"] == "sent"


def test_v48_signed_replay_recovers_only_unreviewed_voice_without_replacing_images(
    tmp_path, clock, platform
):
    path = tmp_path / "upgrade"
    audio = segment("record", file="old.silk", url=platform.url + "/audio")
    image = segment("image", file=inline(png()))
    old = packet(clock, [audio, image], mid=24)
    reviewed = old | {"message_id": 25}
    legacy_fingerprint = proof(
        [str(PEER), old["time"], native_message(old["message"], ACCOUNT, legacy_records=True)[1]]
    )
    with closing(Kernel(path, clock)) as k:
        connect(k, platform)
        receive(k, config(platform), old)
        receive(k, config(platform), reviewed)
        db_path = k.db.path
    with closing(sqlite3.connect(db_path)) as db:
        db.execute("DELETE FROM onebot_media WHERE kind='record'")
        db.execute("ALTER TABLE onebot_media DROP COLUMN kind")
        db.execute("UPDATE onebot_events SET fingerprint=?", (legacy_fingerprint,))
        db.execute(
            "UPDATE events SET payload=json_set(payload,'$.text','[record][图片]',"
            "'$.attachments',json(?))",
            (encode([{"onebot_image": 0}]),),
        )
        db.execute(
            "UPDATE inbox SET status='reviewed',decision='no_reply' WHERE event_id="
            "(SELECT event_id FROM onebot_events WHERE message_id=25)"
        )
        db.execute("PRAGMA user_version=48")
        db.commit()
    with TestClient(create_app(path, ADMIN, clock=clock)) as client:
        k = client.app.state.kernel
        assert k.db.rows("PRAGMA user_version") == [{"user_version": SCHEMA_VERSION}]
        assert [row["kind"] for row in k.db.rows("SELECT kind FROM onebot_media")] == [
            "image",
            "image",
        ]
        for event in (old, reviewed, old, reviewed):
            post(client, event)
        rows = {row["external_id"].rsplit(":", 1)[1]: row for row in k.inbox.list()}
        assert rows["24"]["payload"]["attachments"] == [{"onebot_record": 4}, {"onebot_image": 0}]
        assert rows["24"]["voice_records"] == ["pending"]
        assert rows["25"]["payload"]["text"] == "[record][图片]" and not rows["25"]["voice_records"]
        bad = old | {"message": [segment("record", file="different.silk"), image]}
        assert client.post("/channels/onebot/events", **signed(bad)).status_code == 409
        assert not platform.requests


@pytest.mark.parametrize("width", [390, 1280])
async def test_channel_page_replays_a_qq_quote_and_saves_shared_directory(
    tmp_path, clock, chrome, platform, monkeypatch, width
):
    from playwright.async_api import async_playwright, expect

    path = tmp_path / "browser"
    event = packet(clock, [segment("record", file=inline(NOTICE))])
    hearing(monkeypatch, lambda _: [utterance("去图书馆集合", 2200, 3600)])
    with closing(Kernel(path, clock)) as k:
        connect(k, platform)
        receive(k, config(platform), event)

        async def listen():
            return read(assigned(provider.requests[-1])[0]["attachments"][0])

        async def quote():
            return cite(last_tool(provider), "去图书馆集合")

        provider = ScriptedProvider(listen, quote, choice("reply", text="好，到图书馆集合。"))
        enable(k, provider, debounce_seconds=0)
        assert (await k.scheduler.step())["result"]["status"] == "completed"
        assert (await k.onebot.dispatch_once())["status"] == "sent"
        setting(k, "scheduler", enabled=False)
    async with serve_instance(path, clock, 0) as (k, port), async_playwright() as pw:
        browser = await pw.chromium.launch(channel="chrome", headless=True, chromium_sandbox=True)
        try:
            page = await browser.new_page(viewport={"width": width, "height": 840})
            base = f"http://127.0.0.1:{port}"
            await page.goto(base + "/#channels")
            await page.locator("#token").fill("isolated-test-admin-token")
            await page.locator("#login-form button").click()
            await page.locator("#channel-settings summary").click()
            field = page.get_by_label("语音共享目录", exact=False)
            await field.fill(str(tmp_path))
            await page.get_by_role("button", name="保存渠道设置").click()
            await expect(page.get_by_text("渠道设置已保存", exact=True)).to_be_visible()
            assert k.onebot.config()[0].record_directory == str(tmp_path)
            button = page.get_by_role("button", name=re.compile("回听引用"))
            await button.click()
            await expect(page.locator("#memory-source-text")).to_have_text("去图书馆集合")
            await page.get_by_text("回听这段原声", exact=True).click()
            player = page.locator("#memory-audio-player")
            await expect(player).to_have_js_property("duration", 1.4)
            await player.evaluate("el => el.play()")
            await expect(player).to_have_js_property("ended", True, timeout=8000)
            bounds = await player.bounding_box()
            assert bounds["x"] + bounds["width"] <= width
            await page.locator("#memory-source-close").click()
            await expect(player).not_to_have_attribute("src", re.compile(".+"))
            await page.goto(base + "/#inbox")
            await expect(page.locator("#inbox-list")).to_contain_text("语音 · 已有转写")
            await page.goto(base + "/#channels")
            await button.click()
            await page.get_by_text("回听这段原声", exact=True).click()
            await expect(player).to_have_js_property("duration", 1.4)
            withdrawn = signed(recall(event))
            response = await page.request.post(
                base + "/channels/onebot/events",
                headers=withdrawn["headers"],
                data=withdrawn["content"],
            )
            assert response.status == 204
            await expect(page.locator("#memory-source-dialog")).not_to_be_visible(timeout=10_000)
            await expect(player).not_to_have_attribute("src", re.compile(".+"))
            await expect(page.locator("#channel-deliveries")).to_contain_text("已送达")
            await expect(button).to_have_count(0)
            await expect(field).to_have_value(str(tmp_path))
            await page.goto(base + "/#inbox")
            await expect(page.locator("#inbox-list")).to_contain_text("QQ 已撤回")
        finally:
            await browser.close()
