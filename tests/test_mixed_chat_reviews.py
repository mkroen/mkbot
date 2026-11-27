import json
from contextlib import closing
from datetime import timedelta

import pytest
from test_browser_workspace import chrome as chrome
from test_model_gateway import ScriptedProvider
from test_remote_jobs import serve_instance
from test_scheduler import choice, enable, receive

from mkbot.channels.internal import ChatMessage
from mkbot.domain.errors import Conflict
from mkbot.domain.models import ReviewDecision, SleepRequest
from mkbot.memory.contracts import ManualMemory, MemoryEdit
from mkbot.runtime.clock import timestamp
from mkbot.runtime.inbox_handling import message_handling
from mkbot.runtime.kernel import Kernel
from mkbot.runtime.scheduling import ChatChoice


def assigned(request):
    recent = next(m for m in request.messages if m.content.startswith("当前会话的最近记录：\n"))
    return {r["text"]: r for r in json.loads(recent.content.split("\n", 1)[1]) if r["assigned"]}


def group(ref, decision, reason, **fields):
    return {"source_refs": [ref], "decision": decision, "reason": reason, **fields}


def inbox(k):
    return {r["payload"]["text"]: r for r in k.inbox.list()}


@pytest.mark.parametrize(
    "invalid", ["other_chat", "followup", "twice", "missing_text", "extra_text"]
)
def test_invalid_message_choices_leave_all_leases_and_reviews_intact(kernel, invalid):
    k = kernel
    enable(k, ScriptedProvider(), debounce_seconds=0, max_batch_events=2)
    ids = [receive(k, str(i)) for i in range(3)]
    other = receive(k, "另一会话的请求", "private:other")
    aid = k.scheduler._claim_batch("private:alice")
    k.activities.claim(aid)
    assert k.db.rows("SELECT event_id FROM chat_batch_followups") == [{"event_id": ids[2]}]
    ref = "event:" + {"other_chat": other, "followup": ids[2]}.get(invalid, ids[0])
    groups = [group(ref, "reply" if invalid == "missing_text" else "expired", "已核对")]
    if invalid == "twice":
        groups.append(group(ref, "no_reply", "重复"))
    selection = ChatChoice(
        decision="no_reply",
        reason="其余无需回复",
        overrides=groups,
        text="不应发出" if invalid == "extra_text" else "",
    )
    with pytest.raises(ValueError):
        k.scheduler.choose_chat(aid, selection)
    assert k.scheduler.decision(aid) is None
    assert all(r["status"] == "pending" for r in k.inbox.list())
    assert len(k.db.rows("SELECT event_id FROM inbox_leases WHERE activity_id=?", (aid,))) == 2
    assert k.outbox.list() == []


def test_deferral_count_applies_only_to_messages_being_deferred(kernel, clock):
    k = kernel
    enable(k, ScriptedProvider(), debounce_seconds=0, max_deferrals=1)
    old = receive(k, "原问题")
    k.inbox.resolve(
        ReviewDecision(
            event_ids=[old],
            decision="defer",
            reason="等明细",
            revisit_at=clock.now() + timedelta(minutes=1),
        )
    )
    clock.advance(seconds=60)
    fresh = receive(k, "新事项")
    aid = k.scheduler._claim_batch("private:alice")
    k.activities.claim(aid)
    due = timestamp(clock.now() + timedelta(minutes=2))

    def decide(key, until):
        return ChatChoice(
            decision="reply",
            reason="已可答复",
            text="查到了。",
            overrides=[group("event:" + key, "defer", "稍后核对", revisit_at=until)],
        )

    with pytest.raises(Conflict, match="暂缓次数上限"):
        k.scheduler.choose_chat(aid, decide(old, due))
    with pytest.raises(ValueError, match="时间过近"):
        k.scheduler.choose_chat(aid, decide(fresh, timestamp(clock.now())))
    assert k.scheduler.decision(aid) is None
    assert k.scheduler.choose_chat(aid, decide(fresh, due))["accepted"]
    assert k.scheduler.choose_chat(aid, decide(fresh, due))["accepted"]
    assert len(k.db.rows("SELECT * FROM activity_decisions")) == 1


async def test_all_mail_can_close_without_reply_or_default_deferral(kernel, clock):
    k = kernel
    ids = [receive(k, "演出已结束"), receive(k, "我已买票")]
    groups = [
        group("event:" + key, decision, reason)
        for key, decision, reason in zip(
            ids, ("expired", "no_reply"), ("演出已结束", "对方已自行办理"), strict=True
        )
    ]
    enable(
        k,
        ScriptedProvider(
            choice(
                "defer", revisit_at=timestamp(clock.now() + timedelta(hours=1)), overrides=groups
            )
        ),
        debounce_seconds=0,
    )
    turn = await k.scheduler.step()
    assert turn["result"]["status"] == "completed"
    assert {r["decision"] for r in k.inbox.list()} == {"expired", "no_reply"}
    assert all(r["revisit_at"] is None for r in k.inbox.list())
    assert k.outbox.list() == []


@pytest.mark.parametrize("change", ["forget", "restrict"])
async def test_invalidating_review_sources_removes_only_the_derived_reasons(
    tmp_path, clock, change
):
    path = tmp_path / "retention"
    marker, manual = "槐花柜编号六", "管理员已独立结案"
    with closing(Kernel(path, clock)) as k:
        chat = k.chat.create()["id"]
        memory = k.memory.create_manual(
            ManualMemory(
                kind="fact", subjects=["self"], content="存放位置是" + marker, scope=[chat, "@self"]
            )
        )
        wake = clock.now() + timedelta(hours=1)
        due = timestamp(wake + timedelta(minutes=5))
        k.lifecycle.request_sleep(SleepRequest(earliest_wake_at=wake, latest_wake_at=wake))
        ids = [
            k.chat.send(chat, ChatMessage(request_id=str(i), text=text))["id"]
            for i, text in enumerate(
                ["确认存放位置。", "旧安排我已取消。", "晚点再核票。", "取件稍后处理。"]
            )
        ]
        enable(
            k,
            ScriptedProvider(
                choice(
                    "reply",
                    text="收到。",
                    reason="已核过" + marker,
                    overrides=[
                        group("event:" + ids[1], "no_reply", "已取消去" + marker),
                        {
                            "source_refs": ["event:" + key for key in ids[2:]],
                            "decision": "defer",
                            "reason": "待核" + marker,
                            "revisit_at": due,
                        },
                    ],
                )
            ),
            debounce_seconds=0,
        )
        clock.advance(seconds=3600)
        aid = (await k.scheduler.step())["activity_id"]
        assert marker in json.dumps(k.chat.snapshot(chat)["messages"], ensure_ascii=False)
        k.inbox.resolve(ReviewDecision(event_ids=ids[-1:], decision="no_reply", reason=manual))

        def reviews(k):
            return [
                r["data"]
                for r in k.audit(500)
                if r["event_type"] == "inbox.reviewed" and r["data"].get("activity_id") == aid
            ]

        before = reviews(k)
        assert len(before) == 3 and all(marker in r["reason"] for r in before)
        if change == "restrict":
            k.memory.revise(
                memory["id"],
                MemoryEdit(
                    expected_revision=memory["revision"],
                    use_scope=["@self"],
                    disclosure_scope=["@self"],
                ),
            )
        else:
            k.memory.forget(memory["id"], memory["revision"])
    with closing(Kernel(path, clock)) as k:
        rows = {r["id"]: r for r in k.inbox.list()}
        assert [rows[key]["decision"] for key in ids] == ["reply", "no_reply", "defer", "no_reply"]
        assert rows[ids[2]]["revisit_at"] == due and rows[ids[3]]["reason"] == manual
        assert [rows[key]["reason"] for key in ids[:3]] == ["原审阅依据已失效"] * 3
        after = reviews(k)
        assert [r | {"reason": ""} for r in before] == [r | {"reason": ""} for r in after]
        assert all(r["reason"] == "原审阅依据已失效" for r in after)
        for data in (
            rows,
            k.chat.snapshot(chat),
            k.diagnostics.activity(aid),
            k.audit(500),
            [message_handling(k, event) for event in ids],
        ):
            assert marker not in json.dumps(data, ensure_ascii=False)
        assert not k.db.rows("PRAGMA foreign_key_check")


@pytest.mark.parametrize("width", [390, 1280])
async def test_real_chrome_mixed_reviews_in_chat_inbox_and_diagnostics(
    tmp_path, clock, chrome, width
):
    from playwright.async_api import async_playwright, expect

    path = tmp_path / "panel"
    with closing(Kernel(path, clock)) as k:
        chat = k.chat.create()["id"]
        wake = clock.now() + timedelta(hours=1)
        k.lifecycle.request_sleep(SleepRequest(earliest_wake_at=wake, latest_wake_at=wake))
        refs = []
        for key, text in enumerate(["集合在哪里？", "不用查名单了。", "晚些再核票。"]):
            saved = k.chat.send(chat, ChatMessage(request_id=str(key), text=text))
            refs.append("event:" + saved["id"])
        enable(
            k,
            ScriptedProvider(
                choice(
                    "reply",
                    text="在北门集合。",
                    reason="回答地点",
                    overrides=[
                        group(refs[1], "no_reply", "名单已解决"),
                        group(
                            refs[2],
                            "defer",
                            "等待票号",
                            revisit_at=timestamp(wake + timedelta(minutes=5)),
                        ),
                    ],
                )
            ),
            debounce_seconds=0,
        )
        clock.advance(seconds=3600)
        turn = await k.scheduler.step()
        assert turn["result"]["status"] == "completed", turn
        aid = turn["activity_id"]
        assert [
            r["text"] for r in k.chat.snapshot(chat)["messages"] if r["role"] == "assistant"
        ] == ["在北门集合。"]
    async with serve_instance(path, clock, 0) as (_, port), async_playwright() as play:
        address = f"http://127.0.0.1:{port}/"
        browser = await play.chromium.launch(channel="chrome", headless=True)
        page = await browser.new_page(viewport={"width": width, "height": 840})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        await page.goto(address + "#chat")
        await page.locator("#token").fill("isolated-test-admin-token")
        await page.locator("#login-form button").click()
        for snippet, result in [
            ("集合在哪里", "已选择回复"),
            ("不用查名单", "名单已解决"),
            ("晚些再核票", "下次审阅"),
        ]:
            await expect(page.locator(".chat-user").filter(has_text=snippet)).to_contain_text(
                result
            )
        await expect(page.locator(".chat-assistant").filter(has_text="在北门集合。")).to_have_count(
            1
        )
        await page.goto(address + "#inbox")
        waiting = page.locator("#inbox-list article").filter(has_text="晚些再核票")
        await expect(waiting).to_contain_text("等待票号")
        await expect(waiting).to_contain_text("下次审阅")
        await page.goto(address + "#diagnostics")
        await page.locator("#diagnostics [data-activity]").select_option(aid)
        panel = page.locator("#diagnostics [data-activity-report]")
        await panel.get_by_text("执行与消息回执", exact=True).click()
        await expect(panel.get_by_text("留言审阅记录", exact=True)).to_be_visible()
        await expect(panel.get_by_text("无需回复 · 1 条 · 名单已解决")).to_be_visible()
        await expect(panel.get_by_text("已暂缓 · 1 条 · 等待票号", exact=False)).to_be_visible()
        assert await page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        assert not errors
        await browser.close()
