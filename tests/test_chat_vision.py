import asyncio
import base64
import io
import json
from contextlib import closing
from datetime import timedelta
from functools import partial

import httpx
import pytest
from PIL import Image
from test_audio_reading import NOTICE
from test_internal_chat import model, png
from test_model_gateway import PRICES, ScriptedProvider, answer
from test_reading import send
from test_scheduler import setting

from mkbot.channels.internal import ChatMessage
from mkbot.domain.models import SleepRequest
from mkbot.models.contracts import ModelReply, ProviderError, Usage
from mkbot.models.http_chat import ChatCompletionProvider
from mkbot.runtime import chat_media
from mkbot.runtime.inbox_handling import message_handling
from mkbot.runtime.kernel import Kernel
from mkbot.storage.database import encode


def assigned(request):
    body = next(m.content for m in request.messages if m.content.startswith("当前会话的最近记录"))
    return [row for row in json.loads(body.split("\n", 1)[1]) if row["assigned"]]


def configure(k, talk, eyes=None, *, direct=False, audio=False):
    model(k, talk, vision=direct)
    roles = k.config.get("models")["content"]["roles"]
    roles["planner"][0]["supports_audio"] = audio
    roles["eyes"] = [
        {"provider": "vision", "model": "text-only", "prices": PRICES},
        {
            "provider": "vision",
            "model": "vision-selected",
            "prices": PRICES,
            "supports_images": True,
        },
    ]
    if eyes:
        k.models.register("vision", eyes)
    setting(k, "models", roles=roles, task_roles={"perception": "eyes"}, local_media_fallback=False)


def sight(text, **extras):
    return ModelReply(text=encode({"observation": text}), served_model="actual-eyes", **extras)


async def test_image_pixels_only_reach_eyes_and_chat_keeps_audio(kernel, clock, monkeypatch):
    talk = ScriptedProvider(answer("图中编号为 7324。"))
    configure(kernel, talk, audio=True)
    setting(kernel, "models", providers={"vision": {"base_url": "https://fixture.invalid/v1"}})
    setting(kernel, "diagnostics", enabled=True)
    cid = kernel.chat.create()["id"]
    wake = clock.now() + timedelta(minutes=30)
    kernel.lifecycle.request_sleep(SleepRequest(earliest_wake_at=wake, latest_wake_at=wake))
    unrelated = send(kernel, cid, "同批的私事不要发给视觉模型")
    image = kernel.assets.store(cid, "sample.png", png())
    sound = kernel.assets.store(cid, "notice.wav", NOTICE)
    eid = kernel.chat.send(
        cid,
        ChatMessage(
            request_id="pics", text="读出盒子上的编号", asset_ids=[image["id"], sound["id"]]
        ),
    )["id"]
    seen = []

    def native(req):
        body = json.loads(req.content)
        assert body["model"] == "vision-selected" and "tools" not in body
        assert len(body["messages"]) == 2 and "同批的私事" not in str(body)
        parts = body["messages"][1]["content"]
        assert len(parts) == 2 and "读出盒子上的编号" in parts[0]["text"]
        assert base64.b64decode(parts[1]["image_url"]["url"].partition(",")[2]) == png()
        seen.append(True)
        return httpx.Response(
            200,
            json={
                "model": "served-eyes",
                "choices": [
                    {
                        "message": {"content": '{"observation":"盒子上印着 7324"}'},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 55, "completion_tokens": 12},
            },
        )

    monkeypatch.setattr(
        "mkbot.models.gateway.ChatCompletionProvider",
        partial(ChatCompletionProvider, transport=httpx.MockTransport(native)),
    )
    clock.advance(seconds=1800)
    turn = await kernel.scheduler.step()
    assert turn["result"]["status"] == "completed", turn
    assert kernel.activities.get(turn["activity_id"])["trigger_event_ids"] == [unrelated, eid]
    assert seen == [True] and len(talk.requests) == 1
    req = talk.requests[0]
    assert not any(m.images for m in req.messages) and any(m.audio for m in req.messages)
    assert assigned(req)[-1]["attachments"][0]["model_access"] == "vision_observation"
    report = next(m for m in req.messages if m.content.startswith(chat_media.OBSERVATIONS))
    assert "盒子上印着 7324" in report.content and "served-eyes" in report.content
    evidence = message_handling(kernel, eid)["vision"]
    assert evidence["observation"] == "盒子上印着 7324" and evidence["status"] == "observed"
    assert evidence["role"] == "eyes" and evidence["model"] == "vision-selected"
    assert evidence["served_model"] == "served-eyes"
    assert not message_handling(kernel, unrelated)["vision"]
    view = kernel.chat.snapshot(cid)
    assert view["image_perception_role"] == "eyes" and not view["supports_images"]
    assert [c["role"] for c in reversed(kernel.models.calls())] == ["eyes", "planner"]
    assert len({c["activity_id"] for c in kernel.models.calls()}) == 1
    assert len(kernel.db.rows("SELECT 1 FROM model_input_snapshots WHERE status='captured'")) == 2


async def test_quote_reads_original_with_new_question_and_unrelated_followup_stays_text(
    kernel, clock
):
    eyes = ScriptedProvider(sight("有两只杯子"), sight("右边的杯子是蓝色"))
    talk = ScriptedProvider(answer("两只"), answer("收到"), answer("蓝色"))
    configure(kernel, talk, eyes)
    cid = kernel.chat.create()["id"]
    original = send(kernel, cid, "数一数杯子", kernel.assets.store(cid, "杯子.png", png()))
    await kernel.scheduler.step()
    clock.advance(seconds=5)
    other = send(kernel, cid, "谢谢")
    await kernel.scheduler.step()
    assert len(eyes.requests) == 1 and not message_handling(kernel, other)["vision"]
    clock.advance(seconds=5)
    followup = kernel.chat.send(
        cid,
        ChatMessage(request_id="quote", text="右边杯子什么颜色？", reply_to="event:" + original),
    )["id"]
    await kernel.scheduler.step()
    assert len(eyes.requests) == 2
    assert "右边杯子什么颜色" in eyes.requests[1].messages[-1].content
    assert eyes.requests[0].messages[-1].images == eyes.requests[1].messages[-1].images
    assert message_handling(kernel, original)["vision"]["observation"] == "有两只杯子"
    assert message_handling(kernel, followup)["vision"]["observation"] == "右边的杯子是蓝色"
    kernel.scheduler.replies.forget_event(original)
    assert not message_handling(kernel, original)["vision"]
    assert not message_handling(kernel, followup)["vision"]


async def test_direct_chat_precedes_eyes_and_an_unread_quote_waits_for_vision(kernel, clock):
    eyes, talk = ScriptedProvider(), ScriptedProvider(answer("一把椅子"))
    configure(kernel, talk, eyes, direct=True)
    cid = kernel.chat.create()["id"]
    eid = send(kernel, cid, "这是什么", kernel.assets.store(cid, "sample.png", png()))
    assert (await kernel.scheduler.step())["result"]["status"] == "completed"
    assert not eyes.requests and any(m.images for m in talk.requests[0].messages)
    assert not message_handling(kernel, eid)["vision"]
    roles = kernel.config.get("models")["content"]["roles"]
    roles["planner"][0]["supports_images"] = roles["eyes"][1]["supports_images"] = False
    setting(kernel, "models", roles=roles)
    clock.advance(seconds=12)
    kernel.chat.send(
        cid, ChatMessage(request_id="color", text="再看原图，什么颜色", reply_to="event:" + eid)
    )
    held = await kernel.scheduler.step()
    assert "supports_images" in held["result"]["reason"] and len(talk.requests) == 1
    assert kernel.scheduler.jobs()[0]["status"] == "held"


async def test_batched_letters_keep_questions_pictures_and_receipts_together(kernel, clock):
    talk = ScriptedProvider(answer("两个问题都处理了。"))
    eyes = ScriptedProvider(sight("前两幅分别是蓝色和红色"), sight("绿底"))
    configure(kernel, talk, eyes)
    cid = kernel.chat.create()["id"]
    wake = clock.now() + timedelta(minutes=30)
    kernel.lifecycle.request_sleep(SleepRequest(earliest_wake_at=wake, latest_wake_at=wake))
    ids = []
    for color in ("blue", "red", "green"):
        with Image.new("RGB", (16, 16), color) as picture, io.BytesIO() as out:
            picture.save(out, format="PNG")
            ids.append(kernel.assets.store(cid, color + ".png", out.getvalue())["id"])
    events = [
        kernel.chat.send(cid, ChatMessage(request_id="two", text="按先后比较", asset_ids=ids[:2])),
        kernel.chat.send(cid, ChatMessage(request_id="one", text="什么底色", asset_ids=ids[2:])),
    ]
    clock.advance(seconds=1800)
    turn = await kernel.scheduler.step()
    assert turn["result"]["status"] == "completed", turn
    assert len(eyes.requests) == 2
    for event, ask, assets, request, reading in zip(
        events,
        ("按先后比较", "什么底色"),
        (ids[:2], ids[2:]),
        eyes.requests,
        ("前两幅分别是蓝色和红色", "绿底"),
        strict=True,
    ):
        media = request.messages[-1]
        assert json.loads(media.content) == {"随图提问": ask}
        assert [i.asset_id for i in media.images] == assets
        assert message_handling(kernel, event["id"])["vision"]["observation"] == reading
    report = next(
        m.content
        for m in talk.requests[0].messages
        if m.content.startswith(chat_media.OBSERVATIONS)
    )
    rows = json.loads(report.splitlines()[1])
    assert [(r["source_ref"], r["images"]) for r in rows] == [
        ("event:" + events[0]["id"], ids[:2]),
        ("event:" + events[1]["id"], ids[2:]),
    ]


@pytest.mark.parametrize("old_vision", [False, True], ids=["missing-vision", "failed-direct"])
async def test_held_raw_image_continues_under_new_roles(kernel, clock, old_vision):
    original = ScriptedProvider(
        ProviderError(
            "rate_limit", retry_after_seconds=5, usage=Usage(input_tokens=0, output_tokens=0)
        )
    )
    kernel.models.register("original", original)
    setting(
        kernel,
        "models",
        roles={
            "planner": [
                {
                    "provider": "original",
                    "model": "before",
                    "supports_images": old_vision,
                    "prices": PRICES,
                }
            ]
        },
    )
    cid = kernel.chat.create()["id"]
    eid = send(kernel, cid, "写了什么", kernel.assets.store(cid, "sample.png", png()))
    first = await kernel.scheduler.step()
    aid = first["activity_id"]
    assert len(original.requests) == int(old_vision) and not kernel.outbox.list()
    eyes, talk = ScriptedProvider(sight("柜号为 51")), ScriptedProvider(answer("51"))
    configure(kernel, talk, eyes)
    kernel.scheduler.resume(aid, models_revision=kernel.config.get("models")["revision"])
    clock.advance(seconds=90)
    final = await kernel.scheduler.step()
    assert final["result"]["status"] == "completed" and final["activity_id"] == aid, final
    calls = list(reversed(kernel.models.calls()))
    assert len(calls) == 2 + int(old_vision)
    assert [c["role"] for c in calls[-2:]] == ["eyes", "planner"]
    assert not any(m.images for m in talk.requests[0].messages)
    if old_vision:
        assert (
            calls[0]["status"] == "failed" and calls[0]["request_key"] != calls[-1]["request_key"]
        )
    assert message_handling(kernel, eid)["vision"]["observation"] == "柜号为 51"


async def test_held_picture_keeps_original_input_when_resumed_by_direct_chat(kernel, clock):
    talk = ScriptedProvider(answer("红底"))
    model(kernel, talk)
    cid = kernel.chat.create()["id"]
    eid = send(kernel, cid, "什么底色", kernel.assets.store(cid, "sample.png", png()))
    aid = (await kernel.scheduler.step())["activity_id"]
    roles = kernel.config.get("models")["content"]["roles"]
    roles["planner"][0]["supports_images"] = True
    setting(kernel, "models", roles=roles)
    kernel.scheduler.resume(aid, models_revision=kernel.config.get("models")["revision"])
    clock.advance(seconds=12)
    assert (await kernel.scheduler.step())["result"]["status"] == "completed"
    assert assigned(talk.requests[0])[0]["attachments"][0]["model_access"] == "image"
    assert any(m.images for m in talk.requests[0].messages)
    assert not message_handling(kernel, eid)["vision"]


async def test_recovery_after_paid_read_but_before_checkpoint_keeps_one_call(
    kernel, clock, monkeypatch
):
    eyes, talk = ScriptedProvider(sight("确认过的观察")), ScriptedProvider(answer("看到了"))
    configure(kernel, talk, eyes)
    cid = kernel.chat.create()["id"]
    eid = send(kernel, cid, "读图", kernel.assets.store(cid, "sample.png", png()))
    confirmed = chat_media._confirmed

    def interrupted(k, aid, key):
        if confirmed(k, aid, key):
            raise RuntimeError("测试识读后写检查点前中断")

    with monkeypatch.context() as patch:
        patch.setattr(chat_media, "_confirmed", interrupted)
        first = await kernel.scheduler.step()
    assert first["result"]["status"] == "held" and not talk.requests
    assert message_handling(kernel, eid)["vision"]["observation"] == "确认过的观察"
    kernel.scheduler.resume(first["activity_id"])
    clock.advance(seconds=12)
    assert (await kernel.scheduler.step())["result"]["status"] == "completed"
    assert len(eyes.requests) == len(talk.requests) == 1 and len(kernel.outbox.list()) == 1


@pytest.mark.parametrize(
    "reply,status",
    [
        (sight(""), "unreadable"),
        (answer("not JSON"), "incomplete"),
        (answer('{"observation":"有文字","extra":"unrelated"}'), "incomplete"),
        (sight("未发完", finish_reason="length"), "incomplete"),
    ],
)
async def test_unreadable_observation_reaches_chat_without_invented_details(kernel, reply, status):
    eyes, talk = ScriptedProvider(reply), ScriptedProvider(answer("请再发一张清楚的照片。"))
    configure(kernel, talk, eyes)
    cid = kernel.chat.create()["id"]
    eid = send(kernel, cid, "读图", kernel.assets.store(cid, "sample.png", png()))
    assert (await kernel.scheduler.step())["result"]["status"] == "completed"
    info = message_handling(kernel, eid)["vision"]
    assert info["status"] == status and info["observation"] == ""
    assert assigned(talk.requests[0])[0]["attachments"][0]["model_access"] == "metadata"
    observation = next(
        m.content
        for m in talk.requests[0].messages
        if m.content.startswith(chat_media.OBSERVATIONS)
    )
    assert status in observation and "not JSON" not in observation and "未发完" not in observation


async def test_shared_call_limit_can_hold_chat_after_successful_vision(kernel):
    eyes, talk = ScriptedProvider(sight("蓝" * 4200)), ScriptedProvider()
    configure(kernel, talk, eyes)
    setting(kernel, "models", root_call_limit=1)
    cid = kernel.chat.create()["id"]
    eid = send(kernel, cid, "读一次原图", kernel.assets.store(cid, "sample.png", png()))
    await kernel.scheduler.step()
    assert len(eyes.requests) == 1 and not talk.requests and not kernel.outbox.list()
    info = message_handling(kernel, eid)
    assert info["vision"]["status"] == "partial" and len(info["vision"]["observation"]) == 4000
    assert info["review"]["stopped_reason"]


async def test_unknown_vision_call_is_held_and_scoped_to_receipt(kernel):
    talk = ScriptedProvider()
    configure(kernel, talk, ScriptedProvider(ProviderError("timeout")))
    cid = kernel.chat.create()["id"]
    eid = send(kernel, cid, "读图", kernel.assets.store(cid, "sample.png", png()))
    await kernel.scheduler.step()
    handling = message_handling(kernel, eid)
    assert not talk.requests and not kernel.outbox.list()
    assert handling["vision"]["status"] == "unknown" and handling["review"]["stopped_reason"]


async def test_pause_after_vision_then_restart_uses_one_receipt(tmp_path, clock):
    with closing(Kernel(tmp_path, clock)) as k:

        async def pause_after():
            k.scheduler.request_pause(k.models.calls()[0]["activity_id"])
            return sight("蓝色")

        talk = ScriptedProvider()
        configure(k, talk, ScriptedProvider(pause_after))
        cid = k.chat.create()["id"]
        eid = send(k, cid, "哪种颜色？", k.assets.store(cid, "sample.png", png()))
        first = await k.scheduler.step()
        assert first["result"].get("yielded") == "activity_pause" and not talk.requests, first
        assert message_handling(k, eid)["vision"]["observation"] == "蓝色"
    with closing(Kernel(tmp_path, clock)) as reopened:
        talk, eyes = ScriptedProvider(answer("蓝色")), ScriptedProvider()
        reopened.models.register("primary", talk)
        reopened.models.register("vision", eyes)
        reopened.scheduler.resume(first["activity_id"])
        clock.advance(seconds=12)
        resumed = await reopened.scheduler.step()
        assert resumed["result"]["status"] == "completed", resumed
        assert not eyes.requests and len(talk.requests) == 1
        assert len(reopened.models.calls()) == 2 and len(reopened.outbox.list()) == 1
        reopened.chat.deliver()
        assert reopened.chat.snapshot(cid)["messages"][-1]["text"] == "蓝色"


async def test_forgetting_during_vision_discards_readout_and_accounts_for_attempt(kernel):
    started, release = asyncio.Event(), asyncio.Event()

    async def pending():
        started.set()
        await release.wait()
        return sight("隐藏的柜号")

    talk = ScriptedProvider()
    configure(kernel, talk, ScriptedProvider(pending))
    setting(kernel, "diagnostics", enabled=True)
    cid = kernel.chat.create()["id"]
    eid = send(kernel, cid, "读图", kernel.assets.store(cid, "原图.png", png()))
    job = asyncio.create_task(kernel.scheduler.step())
    try:
        await asyncio.wait_for(started.wait(), 5)
        kernel.scheduler.replies.forget_event(eid)
    finally:
        release.set()
        await job
    assert not talk.requests and not kernel.outbox.list()
    assert not message_handling(kernel, eid)["vision"]
    assert kernel.db.rows("SELECT status,response FROM model_calls") == [
        {"status": "invalidated", "response": None}
    ]
    assert not kernel.db.rows("SELECT 1 FROM model_input_snapshots WHERE payload IS NOT NULL")
