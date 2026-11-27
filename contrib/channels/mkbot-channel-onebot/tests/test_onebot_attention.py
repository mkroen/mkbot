import sqlite3
from contextlib import closing

import pytest
from fastapi.testclient import TestClient
from mkbot_channel_onebot.inbox import receive
from mkbot_channel_onebot.protocol import native_message, proof, segment
from test_model_gateway import ScriptedProvider
from test_onebot import ACCOUNT, ADMIN, PEER, config, connect, packet, receive_at, signed
from test_onebot import platform as platform
from test_scheduler import choice, enable

from mkbot.api.app import create_app
from mkbot.character.relationships import RelationshipEdit
from mkbot.runtime.kernel import Kernel


def test_face_id_is_visible_in_both_message_forms_and_keeps_the_old_fingerprint():
    for data, expected in [
        ({"id": "14"}, "[QQ表情 14]"),
        ({"id": 96}, "[QQ表情 96]"),
        ({"id": "0"}, "[QQ表情 0]"),
        ({}, "[face]"),
        ({"id": "未知"}, "[face]"),
    ]:
        text, parts, *_ = native_message([segment("face", **data)], ACCOUNT)
        assert text == expected and parts == [["face", proof(data)]]
    assert native_message("[CQ:face,id=14]", ACCOUNT) == native_message(
        [segment("face", id="14")], ACCOUNT
    )


@pytest.mark.parametrize("familiar_asks", [False, True])
async def test_familiar_face_and_new_persons_question_follow_content_across_restart(
    tmp_path, clock, platform, familiar_asks
):
    path = tmp_path / "pair"
    familiar, stranger = int(PEER), int(PEER) + 1
    asker, quiet = (familiar, stranger) if familiar_asks else (stranger, familiar)
    request = "请告诉我今天的合唱排练在哪间教室？"
    answer = "今天在二楼交流室排练。"
    private_note = "青桥的旧同学"
    routes = {pid: f"onebot:{ACCOUNT}:private:{pid}" for pid in (familiar, stranger)}
    with TestClient(create_app(path, ADMIN, clock=clock)) as client:
        changed = client.put(
            "/api/config/onebot",
            headers={"Authorization": "Bearer " + ADMIN},
            json={"expected_revision": 1, "content": config(platform).model_dump()},
        )
        assert changed.status_code == 200
        emoji = packet(clock, [segment("face", id="14")], sender=quiet, mid=24)
        help_request = packet(
            clock, [segment("face", id="96"), segment("text", text=request)], sender=asker, mid=25
        )
        for incoming in [emoji, help_request, emoji | {"message": "[CQ:face,id=14]"}, help_request]:
            assert client.post("/channels/onebot/events", **signed(incoming)).status_code == 204

    async def decide():
        text = "\n".join(m.content for m in provider.requests[-1].messages if m.role == "user")
        wants_answer = request in text
        assert ("[QQ表情 96]" in text) == wants_answer
        assert ("[QQ表情 14]" in text) != wants_answer
        assert (private_note in text) == ((asker if wants_answer else quiet) == familiar)
        if wants_answer:
            return choice("reply", text=answer, reason="明确询问排练地点")
        return choice("no_reply", reason="只发来了一个表情，没有需要答复的事项")

    provider = ScriptedProvider(decide, decide)
    with closing(Kernel(path, clock)) as k:
        k.relationships.edit(
            f"onebot-{ACCOUNT}/{familiar}",
            RelationshipEdit(
                expected_version=0,
                label="熟人",
                familiarity=100,
                affinity=100,
                trust=100,
                reason=private_note,
                scope=[routes[familiar]],
            ),
        )
        enable(k, provider, debounce_seconds=0, conversation_cooldown_seconds=0)
        ranked = {r["conversation_id"]: r["relationship_bonus"] for r in k.scheduler._candidates()}
        assert ranked == {routes[familiar]: 10, routes[stranger]: 0}
        first = await k.scheduler.step()
        assert first["result"]["status"] == "completed", first
        assert len(provider.requests) == 1
        assert k.activities.get(first["activity_id"])["conversation_id"] == routes[asker]
        sent = await k.onebot.dispatch_once()
        assert sent and sent["status"] == "sent" and sent["conversation_id"] == routes[asker]
    with closing(Kernel(path, clock)) as k:
        k.models.register("primary", provider)
        clock.advance(seconds=1)
        second = await k.scheduler.step()
        assert second["result"]["status"] == "completed" and len(provider.requests) == 2, second
        assert second["activity_id"] != first["activity_id"]
        inbox = {row["conversation_id"]: row for row in k.inbox.list()}
        assert len(inbox) == 2 and {r["status"] for r in inbox.values()} == {"reviewed"}
        assert (inbox[routes[asker]]["decision"], inbox[routes[asker]]["reason"]) == (
            "reply",
            "明确询问排练地点",
        )
        assert (inbox[routes[quiet]]["decision"], inbox[routes[quiet]]["reason"]) == (
            "no_reply",
            "只发来了一个表情，没有需要答复的事项",
        )
        for turn in [first, second]:
            activity = k.activities.get(turn["activity_id"])
            event = inbox[activity["conversation_id"]]["id"]
            assert activity["trigger_event_ids"] == [event]
            refs = k.memory.source_references(activity["id"])
            assert [r for r in refs if r.startswith("event:")] == ["event:" + event]
        assert await k.onebot.dispatch_once() is None
        [(endpoint, message)] = platform.posts
        assert endpoint == "/send_private_msg" and message["user_id"] == asker
        assert any(s == segment("text", text=answer) for s in message["message"])


def test_only_standalone_native_private_faces_leave_the_addressed_queue(kernel, platform):
    face = segment("face", id="14")
    messages = [
        ([face, segment("text", text="  "), segment("face", id=96)], True),
        ("[CQ:face,id=14]", True),
        ("[QQ表情 14]", False),
        ("🙂", False),
        ([face, segment("text", text="能帮忙吗")], False),
        ([segment("reply", id=-100), face], False),
        ([segment("at", qq=ACCOUNT), face], False),
        ([face, segment("image", file="photo.png")], False),
        ([segment("record", file="voice.silk")], False),
    ]
    expected = {}
    for index, (body, standalone) in enumerate(messages):
        route = receive_at(kernel, platform, body=body, sender=PEER + index)
        expected[route] = not standalone
    group = receive_at(kernel, platform, body=[segment("at", qq=ACCOUNT), face], group=77)
    expected[group] = True
    assert {
        r["conversation_id"]: r["first_addressed"] is not None
        for r in kernel.scheduler._candidates()
    } == expected
    assert all(item["status"] == "pending" for item in kernel.inbox.list())
    assert not kernel.models.calls()


async def test_reaction_can_receive_its_own_reply_between_successive_requests(
    kernel, clock, platform
):
    connect(kernel, platform)
    provider = ScriptedProvider(
        choice("reply", text="排练在二楼。"),
        choice("reply", text="看到你的笑脸了。"),
        choice("reply", text="门在东边。"),
    )
    enable(kernel, provider, debounce_seconds=0, dispatch_interval_seconds=60)
    face = receive_at(kernel, platform, body="[CQ:face,id=14]", sender=PEER)
    first = receive_at(kernel, platform, body="排练在哪里？", sender=PEER + 1)
    for index, expected in enumerate([first, face, f"onebot:{ACCOUNT}:private:{PEER + 2}"]):
        turn = await kernel.scheduler.step()
        assert kernel.activities.get(turn["activity_id"])["conversation_id"] == expected
        assert (await kernel.onebot.dispatch_once())["conversation_id"] == expected
        if index == 0:
            receive_at(kernel, platform, body="东门还是西门？", sender=PEER + 2)
        if index < 2:
            assert (await kernel.scheduler.step())["status"] == "waiting"
            clock.advance(seconds=60)
    assert [body["user_id"] for _, body in platform.posts] == [PEER + 1, PEER, PEER + 2]
    assert len(provider.requests) == 3


@pytest.mark.parametrize("limit,expected", [(1, [2]), (2, [2, 3]), (3, [1, 2, 3])])
async def test_question_and_the_same_senders_faces_share_the_available_batch(
    kernel, platform, limit, expected
):
    connect(kernel, platform)
    provider = ScriptedProvider(choice("reply", text="在东门集合。"))
    enable(kernel, provider, debounce_seconds=0, max_batch_events=limit)
    for mid, body in enumerate(("[CQ:face,id=14]", "告诉我集合地点好吗？", "[CQ:face,id=96]"), 1):
        receive_at(kernel, platform, body=body, mid=mid)
    turn = await kernel.scheduler.step()
    joined = kernel.activities.get(turn["activity_id"])["trigger_event_ids"]
    by_id = {r["event_id"]: r["message_id"] for r in kernel.db.rows("SELECT * FROM onebot_events")}
    assert [by_id[event_id] for event_id in joined] == expected
    assert len(provider.requests) == 1
    assert (await kernel.onebot.dispatch_once())["status"] == "sent"
    [(_, payload)] = platform.posts
    assert payload["message"][0] == segment("reply", id="2")


def test_v46_upgrades_verified_faces_and_replay_recovers_an_opaque_pending_face(
    tmp_path, clock, platform
):
    path = tmp_path / "old"
    bodies = [
        "[CQ:face,id=14]",
        [segment("face", id=96)],
        "[QQ表情 14]",
        [segment("face", id="14", variant="local")],
        [segment("reply", id=10), segment("face", id="14")],
    ]
    packets = [packet(clock, body, mid=10 + i, sender=PEER + i) for i, body in enumerate(bodies)]
    with closing(Kernel(path, clock)) as k:
        for event in packets:
            receive(k, config(platform), event)
    with closing(sqlite3.connect(path / "mkbot.sqlite3", isolation_level=None)) as old:
        old.execute("DROP INDEX onebot_private_faces")
        old.execute("ALTER TABLE onebot_events DROP COLUMN standalone_face")
        old.execute("PRAGMA user_version=46")
    with closing(Kernel(path, clock)) as k:

        def flags():
            return [
                r["standalone_face"]
                for r in k.db.rows("SELECT standalone_face FROM onebot_events ORDER BY message_id")
            ]

        assert flags() == [1, 1, 0, 0, 0]
        for event in packets:
            receive(k, config(platform), event)
        assert flags() == [1, 1, 0, 1, 0]
        assert len(k.inbox.list()) == 5 and not k.models.calls()
        assert k.db.rows("PRAGMA foreign_key_check") == []
