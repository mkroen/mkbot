import asyncio
from contextlib import closing
from datetime import timedelta

from fastapi.testclient import TestClient
from test_model_gateway import ScriptedProvider
from test_onebot import ACCOUNT, ADMIN, config, connect, packet, receive_at, signed
from test_onebot import platform as platform
from test_outreach import decision, proposal
from test_scheduler import choice, enable, setting

from mkbot.api.app import create_app
from mkbot.domain.models import ReviewDecision
from mkbot.runtime.clock import timestamp
from mkbot.runtime.kernel import Kernel
from mkbot.runtime.outreach_contracts import ContactPolicy


def group_contact(k, peer, *, after_minutes=0):
    connect(k, peer)
    route = receive_at(k, peer, group=801, mid=1, body="群成员的原留言")
    k.inbox.resolve(
        ReviewDecision(event_ids=[k.inbox.list()[0]["id"]], decision="no_reply", reason="已看过")
    )
    setting(k, "outreach", enabled=True)
    k.outreach.edit_target(
        route,
        ContactPolicy(
            expected_revision=0,
            label="允许联系的群",
            enabled=True,
            allow_check_ins=True,
            quiet_enabled=False,
            after_message_minutes=after_minutes,
        ),
    )
    return k.outreach.propose(proposal(k, route))


def echo(k, peer, mid):
    for _ in range(2):
        receive_at(k, peer, group=801, mid=mid, sender=int(ACCOUNT), body="机器人群消息回显")


async def test_ignored_echo_preserves_quiet_period_review_and_original_send_after_restart(
    tmp_path, clock, platform
):
    path = tmp_path / "approved"
    with closing(Kernel(path, clock)) as k:

        async def reviewing():
            echo(k, platform, 3)
            return decision(text="这是一条已经评估的问候")

        provider = ScriptedProvider(reviewing)
        enable(k, provider, debounce_seconds=0)
        request = group_contact(k, platform, after_minutes=2)
        due = timestamp(clock.now() + timedelta(minutes=2))
        clock.advance(seconds=119)
        echo(k, platform, 2)
        assert k.outreach.get(request["id"])["ready_at"] == due
        assert (await k.scheduler.step())["status"] == "waiting" and not provider.requests
        clock.advance(seconds=1)
        assert (await k.scheduler.step())["result"]["status"] == "completed"
        approved = k.outreach.get(request["id"])
        assert approved["reviews"] == 1 and approved["delivery"]["status"] == "pending"
        echo(k, platform, 4)

    with closing(Kernel(path, clock)) as k:
        k.models.register("primary", provider)
        k.outreach.tick()
        assert k.outreach.get(request["id"])["delivery_id"] == approved["delivery_id"]
        platform.mode = "hold_login"
        sending = asyncio.create_task(k.onebot.dispatch_once())
        try:
            assert await asyncio.to_thread(platform.waiting.wait, 3)
            echo(k, platform, 5)
        finally:
            platform.release.set()
            delivered = await sending
        assert (delivered["id"], delivered["status"]) == (approved["delivery_id"], "sent")
        k.outreach.tick()
        saved = k.outreach.get(request["id"])
        assert (saved["status"], saved["reviews"], saved["root_id"]) == (
            "sent",
            1,
            request["root_id"],
        )
        assert sum(r["status"] == "ignored" for r in k.inbox.list()) == 4
        assert len(provider.requests) == len(platform.posts) == 1
        assert platform.posts[0][1]["message"][-1]["data"]["text"] == "这是一条已经评估的问候"


async def test_real_group_message_during_login_still_withdraws_only_the_old_draft(
    kernel, clock, platform
):
    k = kernel
    provider = ScriptedProvider(decision(), choice(), decision("skip", reason="群成员已取消"))
    enable(k, provider, debounce_seconds=0, conversation_cooldown_seconds=0)
    request = group_contact(k, platform)
    await k.agent.run(request["activity_id"])
    approved = k.outreach.get(request["id"])
    platform.mode = "hold_login"
    sending = asyncio.create_task(k.onebot.dispatch_once())
    try:
        assert await asyncio.to_thread(platform.waiting.wait, 3)
        receive_at(k, platform, group=801, mid=9, body="今天不用发问候")
        echo(k, platform, 10)
    finally:
        platform.release.set()
        await sending
    k.outreach.tick()
    assert k.outbox.get(approved["delivery_id"])["status"] == "cancelled"
    await k.scheduler.step()
    clock.advance(seconds=3)
    await k.scheduler.step()
    revised = k.outreach.get(request["id"])
    assert (revised["root_id"], revised["reviews"], revised["status"]) == (
        request["root_id"],
        2,
        "skipped",
    )
    assert len(provider.requests) == 3 and not platform.posts


async def test_mixed_signed_group_callbacks_batch_real_messages_and_keep_chat_cooldown(
    tmp_path, clock, platform
):
    path = tmp_path / "group-events"
    groups = range(801, 807)
    with TestClient(create_app(path, ADMIN, clock=clock)) as client:
        response = client.put(
            "/api/config/onebot",
            headers={"Authorization": "Bearer " + ADMIN},
            json={"expected_revision": 1, "content": config(platform).model_dump()},
        )
        assert response.status_code == 200

        def post(event):
            assert client.post("/channels/onebot/events", **signed(event)).status_code == 204

        for group in groups:
            for i in range(12):
                message = packet(clock, f"群成员留言 {i}", group=group, mid=i + 1)
                post(message)
                post(message)
                if i % 3 == 0:
                    own = packet(clock, "机器人回显", group=group, mid=50 + i, sender=int(ACCOUNT))
                    post(own)
                    post(own)
            post(packet(clock, group=group, post_type="meta_event"))
        help_request = packet(clock, "[CQ:at,qq=19001] 请确认收到", group=801, mid=90)
        post(help_request)
        post(help_request)
        k = client.app.state.kernel
        assert k.db.rows("SELECT status,count(*) AS n FROM inbox GROUP BY status") == [
            {"status": "ignored", "n": 24},
            {"status": "pending", "n": 73},
        ]
        assert not k.models.calls() and not platform.requests

    with closing(Kernel(path, clock)) as k:
        provider = ScriptedProvider(
            choice("reply", text="收到群里的求助"), *(choice() for _ in groups)
        )
        enable(
            k, provider, debounce_seconds=0, max_batch_events=80, conversation_cooldown_seconds=60
        )
        first_at = clock.now()
        first = await k.scheduler.step()
        activity = k.activities.get(first["activity_id"])
        assert activity["conversation_id"] == f"onebot:{ACCOUNT}:group:801"
        [help_id] = activity["trigger_event_ids"]
        assert k.db.rows("SELECT message_id FROM onebot_events WHERE event_id=?", (help_id,)) == [
            {"message_id": 90}
        ]
        assert (await k.onebot.dispatch_once())["status"] == "sent"
        for i in range(2):
            receive_at(k, platform, group=801, mid=91 + i, body="群成员后续补充")
        for _ in range(len(groups) - 1):
            clock.advance(seconds=1)
            turn = await k.scheduler.step()
            assert len(k.activities.get(turn["activity_id"])["trigger_event_ids"]) == 12
        assert len(provider.requests) == 6
        clock.advance(seconds=(first_at + timedelta(seconds=59) - clock.now()).total_seconds())
        assert (await k.scheduler.step())["status"] == "waiting" and len(provider.requests) == 6
        clock.advance(seconds=1)
        followup = await k.scheduler.step()
        assert len(k.activities.get(followup["activity_id"])["trigger_event_ids"]) == 14
        assert len(provider.requests) == 7 and len(platform.posts) == 1
        assert platform.posts[0][1]["group_id"] == 801 and not k.outreach.list()
        assert k.db.rows("SELECT count(*) AS n FROM inbox WHERE review_count>1") == [{"n": 0}]
