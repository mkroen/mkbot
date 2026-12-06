import asyncio
import hashlib
from contextlib import closing
from datetime import timedelta

import httpx
import pytest
from mkbot_channel_tencent.media import DEFAULT_ORIGIN, LEGACY_NOTICE
from test_audio_reading import NOTICE
from test_internal_chat import model, png
from test_model_gateway import ScriptedProvider
from test_onebot_records import assigned
from test_pdf_ocr import SCAN
from test_scheduler import choice, setting
from test_tencent_evidence import ADMIN, AT, PRIVATE, SECRET, admin, packet, signed

from mkbot.domain.errors import Conflict
from mkbot.domain.models import ReviewDecision
from mkbot.runtime.kernel import Kernel
from mkbot.storage.database import encode


def address(key, signature="fixture-media-key"):
    return DEFAULT_ORIGIN + "/download?appid=example&fileid=" + key + "&rkey=" + signature


def media_packet(clock, mid="three", typ=AT):
    original = packet(clock, typ, mid, "请核对这批附件")
    original["d"]["attachments"] = [
        {"content_type": "image/png", "url": address("picture")},
        {
            "content_type": "voice",
            "url": address("silk"),
            "voice_wav_url": address("wave"),
            "asr_refer_text": "平台参考答案不应作为原声",
        },
        {"content_type": "file", "filename": "原件.pdf", "url": address("document")},
    ]
    return original


def setup(k, provider):
    setting(k, "tencent", enabled=True, app_id="101")
    setting(
        k,
        "scheduler",
        enabled=True,
        autonomous_enabled=False,
        debounce_seconds=0,
        conversation_cooldown_seconds=0,
    )
    model(k, provider, vision=True)
    roles = k.config.get("models")["content"]["roles"]
    roles["planner"][0]["supports_audio"] = True
    setting(k, "models", roles=roles, local_media_fallback=False)


def peer(requests):
    async def serve(req):
        if req.url.host in {"api.bot.qq.com", "bots.qq.com"}:
            if req.url.path == "/app/getAppAccessToken":
                return httpx.Response(
                    200, json={"access_token": "fixture-issued", "expires_in": 7200}
                )
            return httpx.Response(200, json={"id": "receipt-one"})
        assert "Authorization" not in req.headers and req.url.host == "multimedia.nt.qq.com.cn"
        key = req.url.params["fileid"]
        requests.append(key)
        return httpx.Response(
            200, content={"picture": png(), "wave": NOTICE, "document": SCAN}[key]
        )

    return httpx.MockTransport(serve)


async def seed_media(k, path, clock):
    provider = ScriptedProvider(choice("reply", text="已核对原件"))
    setup(k, provider)
    adapter = k.channels.get("tencent")
    requests = []
    adapter.transport = peer(requests)
    async with admin(path, k) as client:
        original = media_packet(clock)
        assert (await signed(client, original)).is_success
        assert (await signed(client, original)).is_success
    assert not requests and len(k.db.rows("SELECT * FROM tencent_media_pending")) == 3
    turn = await k.scheduler.step()
    assert turn["result"]["status"] == "completed", turn
    assert (await adapter.dispatch_once())["status"] == "sent"
    return k.inbox.list()[0], provider, requests


async def test_verified_originals_reach_the_correct_model_and_operator(
    tmp_path, clock, monkeypatch
):
    monkeypatch.setenv("MKBOT_TENCENT_SECRET", SECRET)
    with closing(Kernel(tmp_path, clock)) as k:
        row, provider, requests = await seed_media(k, tmp_path, clock)
        assert requests == ["picture", "wave", "document"]
        assert not k.db.rows("SELECT * FROM tencent_media_pending")
        original = row["payload"]["attachments"]
        assert [item["media_state"] for item in original] == ["ready"] * 3
        image, audio, pdf = [item["id"] for item in original]
        req = provider.requests[0]
        assert [i.asset_id for m in req.messages for i in m.images] == [image]
        assert [i.asset_id for m in req.messages for i in m.audio] == [audio]
        assert assigned(req)[0]["attachments"][2]["reading_format"] == "pdf"
        prompt = "\n".join(m.content for m in req.messages)
        assert all(value not in prompt for value in ("rkey", "fixture-media-key", "平台参考答案"))
        assert not k.db.rows("SELECT * FROM audio_transcripts")
        url = f"/api/inbox/{row['id']}/attachments/"
        async with admin(tmp_path, k) as client:
            assert (await client.get(url + image)).status_code == 401
            client.headers["Authorization"] = "Bearer " + ADMIN
            for asset, original_bytes in ((image, png()), (audio, NOTICE), (pdf, SCAN)):
                response = await client.get(url + asset)
                assert (
                    response.content == original_bytes
                    and "attachment" in response.headers["content-disposition"]
                )
            assert (await client.get(f"/api/inbox/other/attachments/{image}")).status_code == 404
            original_event = media_packet(clock)
            assert (await signed(client, original_event)).is_success
        assert not k.db.rows("SELECT * FROM tencent_media_pending")
    with closing(Kernel(tmp_path, clock)) as reopened:
        assert reopened.assets.inbox_original(row["id"], audio)[2] == NOTICE
        reopened.scheduler.replies.forget_event(row["id"])
        assert reopened.inbox.list()[0]["payload"]["attachments"] == []
        async with admin(tmp_path, reopened) as client:
            client.headers["Authorization"] = "Bearer " + ADMIN
            assert (await client.get(url + pdf)).status_code == 404
            assert (await signed(client, media_packet(clock))).is_success
        assert not reopened.db.rows("SELECT * FROM tencent_media_pending")


async def test_rejected_unavailable_and_unread_media_never_become_model_input(kernel, clock):
    provider = ScriptedProvider(choice())
    setup(kernel, provider)
    adapter = kernel.channels.get("tencent")
    calls = []

    def fetch(req):
        calls.append(req.url.path)
        if req.url.path == "/redirect":
            return httpx.Response(302, headers={"Location": DEFAULT_ORIGIN + "/unused"})
        return httpx.Response(200, content=b"not a picture")

    adapter.transport = httpx.MockTransport(fetch)
    event = media_packet(clock)
    event["d"]["attachments"] = [
        {
            "content_type": "image/jpeg",
            "url": "https://unconfigured.example/file?signature=private-parameter",
        },
        {"content_type": "image/png", "url": DEFAULT_ORIGIN + "/redirect"},
        {"content_type": "image/png", "url": DEFAULT_ORIGIN + "/bad"},
        {"content_type": "voice", "asr_refer_text": "不能当作听到的话"},
        {"content_type": "video/mp4", "url": DEFAULT_ORIGIN + "/unused"},
    ]
    adapter.receive(*adapter.config(), event)
    assert (await kernel.scheduler.step())["result"]["status"] == "completed"
    assert calls == ["/redirect", "/bad"]
    req = provider.requests[0]
    records = assigned(req)[0]["attachments"]
    assert all(i["model_access"] == "unavailable" for i in records)
    assert all(not (m.images or m.audio) for m in req.messages)
    assert "https://unconfigured.example" in records[0]["notice"]
    assert all(secret not in str(records) for secret in ("private-parameter", "听到的话"))
    assert not kernel.db.rows("SELECT 1 FROM assets")


@pytest.mark.parametrize("change", ["account", "forget", "receipt"])
async def test_inflight_download_rechecks_original_before_publication(kernel, clock, change):
    setup(kernel, ScriptedProvider())
    adapter = kernel.channels.get("tencent")
    event = media_packet(clock)
    event["d"]["attachments"] = event["d"]["attachments"][:1]
    adapter.receive(*adapter.config(), event)
    row = kernel.inbox.list()[0]
    work = kernel.activities.claim(kernel.scheduler._claim_batch(row["conversation_id"]))
    arrived, release = asyncio.Event(), asyncio.Event()
    keys = []

    async def delay(req):
        keys.append(req.url.params["rkey"])
        arrived.set()
        await release.wait()
        if change == "receipt" and len(keys) == 1:
            return httpx.Response(403)
        return httpx.Response(200, content=png())

    adapter.transport = httpx.MockTransport(delay)
    job = asyncio.create_task(adapter.prepare(work))
    try:
        await asyncio.wait_for(arrived.wait(), 3)
        if change == "account":
            setting(kernel, "tencent", app_id="999")
        elif change == "forget":
            kernel.scheduler.replies.forget_event(row["id"])
        else:
            event["d"]["attachments"][0]["url"] = address("picture", "next-signature")
            adapter.receive(*adapter.config(), event)
    finally:
        release.set()
        await job
    if change == "receipt":
        assert keys == ["fixture-media-key", "next-signature"]
        assert len(kernel.db.rows("SELECT id FROM assets")) == 1
    else:
        assert not kernel.db.rows("SELECT 1 FROM assets")
    if change == "forget":
        assert not kernel.db.rows("SELECT 1 FROM tencent_media_pending")


@pytest.mark.parametrize("parallel", [False, True])
async def test_old_pending_media_upgrades_only_on_signed_replay_and_ends_with_original(
    kernel, clock, parallel
):
    provider = ScriptedProvider()
    setup(kernel, provider)
    adapter = kernel.channels.get("tencent")
    event = media_packet(clock, typ=PRIVATE)
    data = event["d"]
    original_files = data["attachments"]
    old_text = data["content"]
    if parallel:
        data.update(message_type=101, msg_elements=[{"attachments": data.pop("attachments")}])
    else:
        old_text += "\n" + LEGACY_NOTICE
    old = packet(clock, PRIVATE, data["id"], old_text)
    adapter.receive(*adapter.config(), old)
    eid = kernel.inbox.list()[0]["id"]
    with kernel.db.transaction() as tx:
        tx.execute(
            "UPDATE tencent_messages SET fingerprint=? WHERE event_id=?",
            (hashlib.sha256(encode(["USER_test", old["d"]["content"]]).encode()).hexdigest(), eid),
        )
    adapter.receive(*adapter.config(), event)
    assert kernel.inbox.list()[0]["payload"]["text"] == data["content"]
    assert len(kernel.db.rows("SELECT * FROM tencent_media_pending")) == 3
    original_files[0]["url"] = address("different")
    with pytest.raises(Conflict):
        adapter.receive(*adapter.config(), event)
    kernel.inbox.resolve(ReviewDecision(event_ids=[eid], decision="no_reply", reason="已人工审阅"))
    assert not kernel.db.rows("SELECT * FROM tencent_media_pending")
    assert all(
        i["media_state"] == "unavailable" for i in kernel.inbox.list()[0]["payload"]["attachments"]
    )
    assert not provider.requests


@pytest.mark.parametrize("temporary_status", [403, 503])
async def test_deferred_review_retries_the_same_original_after_restart(
    tmp_path, clock, temporary_status
):
    revisit = (clock.now() + timedelta(minutes=1)).isoformat()
    with closing(Kernel(tmp_path, clock)) as k:
        first = ScriptedProvider(choice("defer", revisit_at=revisit))
        setup(k, first)
        adapter = k.channels.get("tencent")
        packet = media_packet(clock, typ=PRIVATE)
        packet["d"]["attachments"] = packet["d"]["attachments"][:1]
        adapter.receive(*adapter.config(), packet)
        adapter.transport = httpx.MockTransport(lambda req: httpx.Response(temporary_status))
        await k.scheduler.step()
        assert k.inbox.list()[0]["status"] == "deferred"
        assert assigned(first.requests[0])[0]["attachments"][0]["model_access"] == "pending"
        assert not any(m.images for m in first.requests[0].messages)
    with closing(Kernel(tmp_path, clock)) as reopened:
        again = ScriptedProvider(choice())
        route = reopened.config.get("models")["content"]["roles"]["planner"][0]
        reopened.models.register(route["provider"], again)
        adapter = reopened.channels.get("tencent")
        packet["d"]["attachments"][0]["url"] = address("picture", "new-key")
        adapter.receive(*adapter.config(), packet)
        seen = []

        def download(req):
            seen.append(req.url.params["rkey"])
            return httpx.Response(200, content=png())

        adapter.transport = httpx.MockTransport(download)
        clock.advance(seconds=60)
        await reopened.scheduler.step()
        assert seen == ["new-key"] and any(m.images for m in again.requests[0].messages)
        assert not reopened.db.rows("SELECT 1 FROM tencent_media_pending")
        assert reopened.inbox.list()[0]["status"] == "reviewed"


async def test_text_only_chat_cannot_describe_an_image(kernel, clock):
    provider = ScriptedProvider()
    setup(kernel, provider)
    roles = kernel.config.get("models")["content"]["roles"]
    roles["planner"][0]["supports_images"] = False
    setting(kernel, "models", roles=roles)
    adapter = kernel.channels.get("tencent")
    event = media_packet(clock)
    event["d"]["attachments"] = event["d"]["attachments"][:1]
    adapter.receive(*adapter.config(), event)
    adapter.transport = peer([])
    result = await kernel.scheduler.step()
    assert "supports_images" in result["result"]["reason"]
    assert kernel.scheduler.jobs()[0]["status"] == "held" and not provider.requests
    assert not kernel.outbox.list()


async def test_parallel_message_uses_own_text_and_originals(kernel, clock):
    provider = ScriptedProvider(choice())
    setup(kernel, provider)
    adapter = kernel.channels.get("tencent")
    seen = []
    adapter.transport = peer(seen)
    event = media_packet(clock)
    data = event["d"]
    picture = data.pop("attachments")[0]
    data.update(
        content="",
        message_type=101,
        msg_elements=[
            {
                "message_type": 101,
                "msg_elements": [
                    {"content": "请看附图"},
                    {"attachments": [picture]},
                ],
            },
            {
                "message_type": 103,
                "msg_elements": [{"content": "引用正文", "attachments": [picture]}],
            },
            {"message_type": 102, "attachments": [picture]},
        ],
    )
    adapter.receive(*adapter.config(), event)
    await kernel.scheduler.step()
    assert seen == ["picture"]
    record = assigned(provider.requests[0])[0]
    assert record["text"] == "请看附图" and len(record["attachments"]) == 1
