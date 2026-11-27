import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from mkbot_channel_onebot.inbox import receive
from mkbot_channel_onebot.protocol import segment
from test_conversation_history import invoke
from test_internal_chat import model, png
from test_memory import remember
from test_model_gateway import ScriptedProvider
from test_onebot import ACCOUNT, ADMIN, PEER, config, connect, packet, signed
from test_onebot import platform as platform
from test_scheduler import choice, enable, setting

from mkbot.api.app import create_app
from mkbot.domain.errors import Conflict
from mkbot.domain.models import SleepRequest
from mkbot.runtime.kernel import Kernel
from mkbot.runtime.recovery import WorkResolution


def recall(message, *, operator=None):
    notice = {key: message[key] for key in ("self_id", "user_id", "message_id", "time")}
    notice["post_type"] = "notice"
    if "group_id" in message:
        notice.update(
            notice_type="group_recall",
            group_id=message["group_id"],
            operator_id=operator or message["user_id"],
        )
    else:
        notice["notice_type"] = "friend_recall"
    return notice


def post(client, event):
    response = client.post("/channels/onebot/events", **signed(event))
    assert response.status_code == 204, response.text


def test_later_qq_recall_clears_operator_archive_after_source_forgetting(tmp_path, clock, platform):
    original = packet(clock, "排练室旧门牌", group=61001, mid=9)
    with TestClient(create_app(tmp_path, ADMIN, clock=clock)) as client:
        k = client.app.state.kernel
        connect(k, platform)
        post(client, original)
        [row] = k.inbox.list()
        memory = remember(k, row["id"], subjects=[f"onebot-{ACCOUNT}/{PEER}"])
        k.scheduler.replies.forget_event(row["id"])
        assert k.inbox.list()[0]["payload"]["text"] == "排练室旧门牌"
        revision = k.memory.get(memory["id"])["revision"]
        notice = recall(original, operator=PEER + 3)
        post(client, notice)
        post(client, notice)
        [row] = k.inbox.list()
        assert row["payload"]["text"] == "" and row["qq_recall_operator"] == str(PEER + 3)
        assert k.memory.get(memory["id"])["revision"] == revision
        assert sum(r["event_type"] == "onebot.message_recalled" for r in k.audit()) == 1


@pytest.mark.parametrize("group", [None, 61001])
async def test_wake_after_platform_recall_answers_only_the_remaining_request(
    tmp_path, clock, platform, group
):
    path = tmp_path / "recall"
    old = "把蓝票的座位发给我。"
    new = "今天的集合时间是几点？"
    image = segment("image", file="seat", url=platform.url + "/media/seat")
    platform.media["/media/seat"] = png()
    original = packet(clock, [segment("text", text=old), image], group=group, mid=-14)
    remaining = packet(clock, new, group=group, mid=27)
    notice = recall(original, operator=PEER + 3)
    with TestClient(create_app(path, ADMIN, clock=clock)) as client:
        k = client.app.state.kernel
        connect(k, platform)
        k.lifecycle.request_sleep(
            SleepRequest(
                earliest_wake_at=clock.now() + timedelta(hours=1),
                latest_wake_at=clock.now() + timedelta(hours=1),
            )
        )
        for event in (original, remaining, notice, notice, original):
            post(client, event)
        assert k.lifecycle.state()["phase"] == "sleeping"
        assert not platform.requests
        assert not k.db.rows("SELECT id FROM model_calls")

    async def answer():
        prompt = "\n".join(m.content for m in provider.requests[-1].messages if m.role == "user")
        assert new in prompt
        return choice("reply", text="蓝票在前排" if old in prompt else "下午两点集合。")

    provider = ScriptedProvider(answer)
    with closing(Kernel(path, clock)) as k:
        setting(k, "scheduler", enabled=True, autonomous_enabled=False, debounce_seconds=0)
        model(k, provider, vision=True)
        clock.advance(seconds=3600)
        for _ in range(3):
            await k.scheduler.step()
            if provider.requests:
                break
        assert len(provider.requests) == 1
        assert (await k.onebot.dispatch_once())["status"] == "sent"
        [(endpoint, sent)] = platform.posts
        assert sent["message"] == [
            segment("reply", id="27"),
            segment("text", text="下午两点集合。"),
        ]
        assert endpoint == ("/send_group_msg" if group else "/send_private_msg")
        assert not any(method == "GET" for method, *_ in platform.requests)
        rows = {row["external_id"]: row for row in k.inbox.list()}
        recalled = next(item for key, item in rows.items() if key.endswith(":-14"))
        assert recalled["status"] == "ignored" and "撤回" in recalled["reason"]
        assert old not in recalled["payload"]["text"] and not recalled["payload"]["attachments"]
        assert recalled["qq_recalled_at"] == notice["time"]
        assert recalled["qq_recall_operator"] == str(PEER + 3 if group else PEER)
        assert len(rows) == 2 and await k.onebot.dispatch_once() is None


def test_signed_recall_before_original_survives_restart_and_respects_sender_route_and_time(
    tmp_path, clock, platform
):
    path = tmp_path / "out-of-order"
    original = packet(clock, "春季方案旧稿", group=61001, mid=7)
    notice = recall(original, operator=PEER + 4)
    with TestClient(create_app(path, ADMIN, clock=clock)) as client:
        connect(client.app.state.kernel, platform)
        bad = signed(notice)
        bad["content"] += b" "
        assert client.post("/channels/onebot/events", **bad).status_code == 401
        assert (
            client.post("/channels/onebot/events", **signed(notice | {"self_id": 111})).status_code
            == 422
        )
        assert (
            client.post(
                "/channels/onebot/events", **signed(notice | {"operator_id": 0})
            ).status_code
            == 422
        )
        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(lambda _: post(client, notice), range(6)))
        k = client.app.state.kernel
        assert not k.inbox.list() and not k.db.rows("SELECT id FROM channel_routes")
        assert not k.activities.list() and not platform.requests

    with TestClient(create_app(path, ADMIN, clock=clock)) as client:
        other_group = original | {"group_id": 61002}
        other_sender = original | {"message_id": 8, "user_id": PEER + 1}
        later = original | {"message_id": 9, "time": notice["time"] + 1}
        private = packet(clock, "同号私聊", mid=7)
        for event in (
            other_group,
            private,
            recall(original | {"message_id": 8}),
            other_sender,
            recall(original | {"message_id": 9}),
            later,
            original,
            notice,
            original,
            recall(other_sender) | {"user_id": PEER},
        ):
            post(client, event)
        k = client.app.state.kernel
        rows = {row["external_id"]: row for row in k.inbox.list()}
        assert len(rows) == 5
        withdrawn = rows["group:61001:7"]
        assert withdrawn["status"] == "ignored" and withdrawn["payload"]["text"] == ""
        assert sum(row["qq_recalled_at"] is not None for row in rows.values()) == 1
        assert sum(row["status"] == "pending" for row in rows.values()) == 4
        assert sum(entry["event_type"] == "onebot.message_recalled" for entry in k.audit()) == 1
        assert (
            client.post(
                "/channels/onebot/events", **signed(original | {"message": "换了内容"})
            ).status_code
            == 409
        )


@pytest.mark.parametrize("stage", ["claimed", "model", "awaiting_send"])
async def test_recall_during_batch_keeps_the_other_question_across_restart(
    tmp_path, clock, platform, stage
):
    path = tmp_path / stage
    # 原座位的完整编号应被撤回，随机事件 UUID 中也可能恰好含有 385。
    old_seat = "北厅-385"
    old = packet(clock, f"要回复的旧座位号是 {old_seat}。", group=810, mid=1)
    new = packet(clock, "另问集合时间。", group=810, mid=2)
    route = f"onebot:{ACCOUNT}:group:810"
    settings = config(platform)
    answer = "两点集合。"
    with closing(Kernel(path, clock)) as k:
        connect(k, platform)
        for event in (old, new):
            receive(k, settings, event)

        async def first_answer():
            if stage == "model":
                receive(k, settings, recall(old))
            return choice("reply", text=f"旧座位是 {old_seat}。")

        provider = ScriptedProvider(first_answer)
        enable(k, provider, debounce_seconds=0, conversation_cooldown_seconds=0)
        if stage == "claimed":
            k.scheduler._claim_batch(route)
            receive(k, settings, recall(old))
        else:
            await k.scheduler.step()
            assert len(provider.requests) == 1
            if stage == "awaiting_send":
                [draft] = k.outbox.list()
                platform.mode = "hold_login"
                pending = asyncio.create_task(k.onebot.dispatch_once())
                try:
                    assert await asyncio.to_thread(platform.waiting.wait, 3)
                    receive(k, settings, recall(old))
                finally:
                    platform.release.set()
                assert (await pending)["status"] == "cancelled"
                assert k.outbox.get(draft["id"])["attempts"] == 0
        [original_batch] = k.activities.list()
        assert not platform.posts
        assert [row["status"] for row in k.inbox.list() if row["external_id"].endswith(":2")] == [
            "pending"
        ]

    async def second_answer():
        prompt = "\n".join(m.content for m in provider.requests[-1].messages if m.role == "user")
        assert new["message"] in prompt and old_seat not in prompt
        return choice("reply", text=answer)

    platform.mode = "ok"
    provider = ScriptedProvider(second_answer)
    clock.advance(seconds=5)
    with closing(Kernel(path, clock)) as k:
        k.models.register("primary", provider)
        await k.scheduler.step()
        confirmed = await k.onebot.dispatch_once()
        assert confirmed["status"] == "sent" and len(provider.requests) == 1
        recovered = k.activities.get(confirmed["activity_id"])
        assert recovered["root_id"] == original_batch["root_id"] and recovered["parent_id"] is None
        assert platform.posts == [
            (
                "/send_group_msg",
                {
                    "group_id": 810,
                    "message": [segment("reply", id="2"), segment("text", text=answer)],
                },
            )
        ]
        if stage == "model":
            setting(k, "scheduler", autonomous_enabled=True)
            clock.advance(seconds=3600)
            until = (clock.now() + timedelta(hours=2)).isoformat(timespec="microseconds")
            provider.steps.append(
                invoke("life__wait_until", {"until": until, "reason": "下次再看"})
            )
            await k.scheduler.step()
            assert k.scheduler.state()["next_idle_at"] == until
            assert len(provider.requests) == 2 and len(platform.posts) == 1
        assert (
            next(j for j in k.scheduler.jobs() if j["activity_id"] == original_batch["id"])[
                "status"
            ]
            == "done"
        )


@pytest.mark.parametrize("mode", ["ok", "disconnect"])
async def test_late_recall_retires_sources_and_preserves_the_original_delivery_receipt(
    tmp_path, clock, platform, mode
):
    path = tmp_path / "late"
    msg = packet(clock, "请确认旧排练地点。", mid=19)
    with closing(Kernel(path, clock)) as k:
        connect(k, platform)
        receive(k, config(platform), msg)
        [inbox] = k.inbox.list()
        memory = remember(
            k, inbox["id"], text="原排练在东楼", subjects=[f"onebot-{ACCOUNT}/{PEER}"]
        )
        enable(k, ScriptedProvider(choice("reply", text="已确认。")), debounce_seconds=0)
        await k.scheduler.step()
        platform.mode = mode
        original = await k.onebot.dispatch_once()
        assert original["status"] == ("sent" if mode == "ok" else "unknown")
    with closing(Kernel(path, clock)) as k:
        receive(k, config(platform), recall(msg))
        receive(k, config(platform), recall(msg))
        assert k.memory.get(memory["id"])["status"] == "forgotten"
        with pytest.raises(Conflict):
            remember(k, inbox["id"], text="再提炼旧地点")
        assert k.outbox.get(original["id"])["status"] == original["status"]
        platform.mode = "ok"
        confirmed = await k.onebot.lookup(original["id"], platform.last)
        assert confirmed["status"] == "sent" and confirmed["attempts"] == 1
        assert confirmed["work_id"] == original["work_id"]
        assert len(platform.posts) == 1 and await k.onebot.dispatch_once() is None


async def test_requeued_question_keeps_spent_steps_and_fresh_question_has_its_own_budget(
    kernel, clock, platform
):
    k = kernel
    connect(k, platform)
    old = packet(clock, "此前的蓝票号是多少？", group=500, mid=1)
    other = packet(clock, "集合地点呢？", group=500, mid=2)
    settings = config(platform)
    for message in (old, other):
        receive(k, settings, message)
    provider = ScriptedProvider(
        choice("reply", text="蓝票号已查到"), choice("reply", text="独立请求的答复")
    )
    enable(k, provider, debounce_seconds=0, conversation_cooldown_seconds=0)
    setting(k, "execution", max_steps=3)
    first = await k.scheduler.step()
    original = k.activities.get(first["activity_id"])
    assert original["steps"] == 3
    receive(k, settings, recall(old))
    fresh = packet(clock, "还有一件独立的新事。", group=500, mid=3)
    receive(k, settings, fresh)
    clock.advance(seconds=5)
    second = await k.scheduler.step()
    resumed = k.activities.get(second["activity_id"])
    assert resumed["root_id"] == original["id"] and len(provider.requests) == 1
    assert "步" in second["result"]["reason"]
    assert [
        row["external_id"] for row in k.inbox.list() if row["id"] in resumed["trigger_event_ids"]
    ] == ["group:500:2"]
    clock.advance(seconds=5)
    last = await k.scheduler.step()
    independent = k.activities.get(last["activity_id"])
    assert independent["root_id"] == independent["id"] != original["id"]
    assert (await k.onebot.dispatch_once())["status"] == "sent" and len(platform.posts) == 1


async def test_recall_while_image_is_downloading_discards_the_late_bytes(kernel, clock, platform):
    k = kernel
    connect(k, platform)
    setting(k, "scheduler", enabled=True, autonomous_enabled=False, debounce_seconds=0)
    provider = ScriptedProvider()
    model(k, provider, vision=True)
    platform.media["/media/cancelled"] = png()
    platform.mode = "hold_image"
    msg = packet(clock, [segment("image", file="image", url=platform.url + "/media/cancelled")])
    receive(k, config(platform), msg)
    processing = asyncio.create_task(k.scheduler.step())
    try:
        assert await asyncio.to_thread(platform.waiting.wait, 3)
        receive(k, config(platform), recall(msg))
    finally:
        platform.release.set()
    await processing
    assert k.db.rows("SELECT state,asset_id,locator FROM onebot_media") == [
        {"state": "withdrawn", "asset_id": None, "locator": None}
    ]
    assert not k.db.rows("SELECT id FROM assets") and not provider.requests and not platform.posts


async def test_recall_of_history_cancels_a_draft_based_on_that_source(kernel, clock, platform):
    k = kernel
    connect(k, platform)
    old = packet(clock, "旧门牌是西侧 45 号。", mid=21)
    new = packet(clock, "请再说一下门牌。", mid=22)
    receive(k, config(platform), old)

    async def revised():
        prompt = "\n".join(m.content for m in provider.requests[-1].messages if m.role == "user")
        assert new["message"] in prompt and "西侧 45" not in prompt
        return choice("reply", text="现在用哪个门牌？")

    provider = ScriptedProvider(choice(), choice("reply", text="西侧 45 号。"), revised)
    enable(k, provider, debounce_seconds=0, conversation_cooldown_seconds=0)
    await k.scheduler.step()
    receive(k, config(platform), new)
    clock.advance(seconds=5)
    await k.scheduler.step()
    [draft] = k.outbox.list()
    assert draft["status"] == "pending" and draft["payload"]["text"] == "西侧 45 号。"
    receive(k, config(platform), recall(old))
    assert k.outbox.get(draft["id"])["status"] == "cancelled"
    clock.advance(seconds=5)
    await k.scheduler.step()
    assert (await k.onebot.dispatch_once())["status"] == "sent"
    assert (
        len(platform.posts) == 1
        and platform.posts[0][1]["message"][-1]["data"]["text"] == "现在用哪个门牌？"
    )


async def test_withdrawn_batch_waits_for_unknown_work_then_releases_the_idle_lane(
    tmp_path, clock, platform
):
    path = tmp_path / "uncertain"
    msg = packet(clock, "先看一下排练单。")
    with closing(Kernel(path, clock)) as k:
        connect(k, platform)
        enable(k, ScriptedProvider(), debounce_seconds=0)
        receive(k, config(platform), msg)
        [event] = k.inbox.list()
        aid = k.scheduler._claim_batch(event["conversation_id"])
        k.activities.claim(aid)
        work = k.lifecycle.start_work("tool", aid)
        receive(k, config(platform), recall(msg))
        assert k.recovery.inspect(work)["work"]["status"] == "running"
    with closing(Kernel(path, clock)) as k:
        setting(k, "scheduler", autonomous_enabled=True)
        assert k.recovery.inspect(work)["work"]["status"] == "unknown"
        await k.scheduler.step()
        assert next(j for j in k.scheduler.jobs() if j["activity_id"] == aid)["status"] == "held"
        assert not k.scheduler._can_idle()
        k.recovery.resolve(work, WorkResolution(outcome="failed", detail="操作者已核对该测试工作"))
        await k.scheduler.step()
        assert k.activities.get(aid)["status"] == "cancelled"
        assert next(j for j in k.scheduler.jobs() if j["activity_id"] == aid)["status"] == "done"
        assert k.scheduler._can_idle() and not platform.posts
