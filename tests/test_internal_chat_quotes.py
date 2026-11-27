import json
from contextlib import closing
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from test_commitment_recall import other_promise, visible_plans
from test_conversation_history import fact, invoke, reviewed, sent
from test_internal_chat import model, png
from test_model_gateway import ScriptedProvider, answer
from test_plan_followup import promise_reply
from test_scheduler import enable

from mkbot.api.app import create_app
from mkbot.channels.internal import ChatMessage
from mkbot.domain.errors import Conflict, NotFound
from mkbot.domain.models import ReviewDecision, SleepRequest
from mkbot.memory.contracts import MemoryEdit
from mkbot.runtime.kernel import Kernel


def assigned(request):
    recent = next(m.content for m in request.messages if m.content.startswith("当前会话的最近记录"))
    return [row for row in json.loads(recent.split("\n", 1)[1]) if row["assigned"]]


@pytest.mark.parametrize("role", ["user", "assistant"])
async def test_selected_old_message_reaches_the_model_and_is_answered_once_after_restart(
    tmp_path, clock, role
):
    path = tmp_path / "chat"
    with closing(Kernel(path, clock)) as k:
        chat = k.chat.create()["id"]
        body = "蓝封面样书的交货处在东门。"
        ref = reviewed(k, chat, [body])[0] if role == "user" else sent(k, chat, body)
        for i in range(3):
            reviewed(k, chat, [f"第{i}排第{n}箱已收" for n in range(38)])
        assert ref not in {m["id"] for m in k.chat.snapshot(chat)["messages"]}
        private = k.chat.create()["id"]
        (other,) = reviewed(k, private, ["另一会话的蓝封面样书走西门"])
        result = k.chat.quote_options(chat, query="蓝封面")
        assert [r["source_ref"] for r in result["items"]] == [ref]
        assert k.chat.quote_original(chat, ref)["text"] == body
        post = ChatMessage(request_id="quote", text="这份送到哪个门？", reply_to=ref)
        with pytest.raises(NotFound):
            k.chat.send(chat, post.model_copy(update={"reply_to": other}))
        original = k.chat.send(chat, post)
        assert k.chat.send(chat, post) == {"id": original["id"], "duplicate": True}
        with pytest.raises(Conflict):
            k.chat.send(chat, post.model_copy(update={"reply_to": None}))
        payload = k.db.rows("SELECT payload FROM events WHERE id=?", (original["id"],))[0][
            "payload"
        ]
        assert body not in payload and json.loads(payload)["reply_to"] == ref

    with closing(Kernel(path, clock)) as k:

        async def from_quote():
            [record] = assigned(provider.requests[-1])
            quote = record["quoted_message"]
            assert (quote["source_ref"], quote["role"]) == (ref, role)
            return answer(quote["text"])

        provider = ScriptedProvider(from_quote)
        model(k, provider)
        assert (await k.scheduler.step())["result"]["status"] == "completed"
        messages = k.chat.snapshot(chat)["messages"]
        assert messages[-2]["quote"]["source_ref"] == ref
        assert messages[-1]["text"] == body
        assert "另一会话" not in str(provider.requests)
        assert len(provider.requests) == 1
        assert ref in k.memory.source_references(messages[-1]["activity_id"])
    with closing(Kernel(path, clock)) as k:
        assert k.chat.send(chat, post)["duplicate"]
        await k.scheduler.step()
        assert not k.chat.has_work() and len(k.models.calls()) == 1
        assert len([m for m in k.chat.snapshot(chat)["messages"] if m.get("text") == body]) == 1


def test_search_pages_keep_received_and_sent_order_and_exclude_unavailable_sources(kernel):
    chat = kernel.chat.create()["id"]
    (old,) = reviewed(kernel, chat, ["归档 甲"])
    response = sent(kernel, chat, "归档 乙")
    (third, fourth) = reviewed(kernel, chat, ["归档 丙", "归档 丁"])
    pending = kernel.outbox.enqueue("unsent", chat, {"text": "归档 草稿"})
    first = kernel.chat.quote_options(chat, query="归档", limit=2)
    assert [r["source_ref"] for r in first["items"]] == [fourth, third]
    reviewed(kernel, chat, ["归档 戊"])
    # 翻页期间忘掉用作游标的消息，新记录和被遗忘的锚点都不影响下一页。
    removed = fact(kernel, third, "归档 丙")
    kernel.memory.forget(removed["id"], removed["revision"])
    second = kernel.chat.quote_options(chat, query="归档", before=first["next_before"], limit=2)
    assert [r["source_ref"] for r in second["items"]] == [response, old]
    assert second["next_before"] is None
    for ref in (third, "delivery:" + pending["id"]):
        with pytest.raises(NotFound):
            kernel.chat.quote_original(chat, ref)
    assert not kernel.db.rows("SELECT 1 FROM activity_sources")


async def test_corrected_and_forgotten_quotes_are_checked_again_between_selection_send_and_use(
    kernel, clock
):
    chat = kernel.chat.create()["id"]
    (old, corrected) = reviewed(kernel, chat, ["样书周五送", "样书改为周日送"])
    first = fact(kernel, old, "样书周五送")
    post = ChatMessage(request_id="original", text="这条时间能确认吗？", reply_to=old)
    mid = kernel.chat.send(chat, post)["id"]
    later = fact(kernel, corrected, "样书周日送", supersedes=first["id"], expected_revision=1)
    assert kernel.chat.quote_options(chat, query="周五")["items"] == []
    assert kernel.chat.quote_original(chat, old)["text"] == "样书周日送"
    provider = ScriptedProvider(answer("好"), answer("原消息已不可引用。"))
    model(kernel, provider)
    await kernel.scheduler.step()
    quote = assigned(provider.requests[0])[0]["quoted_message"]
    assert quote["current_memories"][0]["id"] == later["id"] and "text" not in quote
    assert "周五" not in str(provider.requests[0])
    clock.advance(seconds=3)
    kernel.chat.send(chat, post.model_copy(update={"request_id": "pending"}))
    kernel.memory.forget(later["id"], later["revision"])
    snap = kernel.chat.snapshot(chat, quote=old)
    assert snap["selected_quote"] is None
    assert [m for m in snap["messages"] if m["id"] == "event:" + mid][0]["quote"] is None
    with pytest.raises(NotFound):
        kernel.chat.send(chat, post.model_copy(update={"request_id": "too-late"}))
    assert kernel.chat.send(chat, post)["duplicate"]
    await kernel.scheduler.step()
    assert assigned(provider.requests[-1])[0]["quoted_message"] == {"available": False}
    assert "周五" not in str(provider.requests[-1]) and "周日" not in str(provider.requests[-1])


async def test_older_attachment_only_message_can_be_found_by_filename_and_read_in_new_turn(kernel):
    chat = kernel.chat.create()["id"]
    image = kernel.assets.store(chat, "东门封面.png", png())
    original = kernel.chat.send(chat, ChatMessage(request_id="pic", asset_ids=[image["id"]]))
    kernel.inbox.resolve(
        ReviewDecision(event_ids=[original["id"]], decision="no_reply", reason="已阅")
    )
    reviewed(kernel, chat, [f"新收到第{i}张校样" for i in range(48)])
    [option] = kernel.chat.quote_options(chat, query="封面.png")["items"]
    assert option["attachment_names"] == ["东门封面.png"] and not option["text"]
    kernel.chat.send(
        chat, ChatMessage(request_id="ask", text="这张是什么？", reply_to=option["source_ref"])
    )
    provider = ScriptedProvider(answer("收到了"))
    model(kernel, provider, vision=True)
    await kernel.scheduler.step()
    quote = assigned(provider.requests[0])[0]["quoted_message"]
    assert [a["id"] for a in quote["attachments"]] == [image["id"]]
    assert [im.asset_id for m in provider.requests[0].messages for im in m.images] == [image["id"]]


def test_http_quote_lookup_send_and_scope(tmp_path, clock):
    token = "local-operator-test"
    with TestClient(create_app(tmp_path, token, clock=clock)) as client:
        client.headers["Authorization"] = "Bearer " + token
        base = "/api/chat/conversations"
        chat = client.post(base, json={}).json()["id"]
        other = client.post(base, json={}).json()["id"]
        res = client.post(
            f"{base}/{chat}/messages", json={"request_id": "original", "text": "取件凭据 蓝雀"}
        )
        ref = "event:" + res.json()["id"]
        path = f"{base}/{chat}/quote-options"
        assert client.get(path, params={"query": "蓝雀"}).json()["items"][0]["source_ref"] == ref
        assert client.get(f"{path}/{ref}").json()["text"] == "取件凭据 蓝雀"
        assert client.get(f"{base}/{other}/quote-options/{ref}").status_code == 404
        body = {"request_id": "response", "text": "凭这条取？", "reply_to": ref}
        assert client.post(f"{base}/{other}/messages", json=body).status_code == 404
        assert client.post(f"{base}/{chat}/messages", json=body).status_code == 201
        assert client.post(f"{base}/{chat}/messages", json=body).json()["duplicate"]
        assert (
            client.get(f"{base}/{chat}", params={"quote": ref}).json()["selected_quote"][
                "source_ref"
            ]
            == ref
        )


async def test_exact_internal_quote_finds_the_earlier_commitment_among_same_title_plans(
    kernel, clock
):
    title = "整理蓝封面样书"
    peer = ScriptedProvider(
        promise_reply(
            clock,
            goal=title,
            beneficiary_id="internal-console/operator",
            acceptance_criteria="送到东门",
        ),
        answer("查到原来的那一份了"),
    )
    enable(kernel, peer, debounce_seconds=0, conversation_cooldown_seconds=0)
    chat = kernel.chat.create()["id"]
    kernel.chat.send(chat, ChatMessage(request_id="promise", text="请准备蓝封面样书"))
    await kernel.scheduler.step()
    [original] = kernel.plans.list()
    ref = "delivery:" + original["announcement"]["id"]
    for _ in range(7):
        clock.advance(seconds=1)
        other_promise(kernel, chat, title, clock.now() + timedelta(days=2))
    kernel.chat.send(chat, ChatMessage(request_id="ask", text="这份几点交？", reply_to=ref))
    await kernel.scheduler.step()
    plans = visible_plans(peer.requests[-1])
    assert len(plans) == 5 and plans[0]["id"] == original["id"]
    assert plans[0]["quoted_sources"] == [ref]
    assert kernel.plans.get(original["id"])["terms_revision"] == 1


async def test_quoted_document_can_be_read_from_its_original_file(kernel):
    chat = kernel.chat.create()["id"]
    text = "第三版样书的领取号为 W-615。"
    file = kernel.assets.store(chat, "送印单.txt", text.encode())
    seed = kernel.chat.send(chat, ChatMessage(request_id="original", asset_ids=[file["id"]]))
    kernel.inbox.resolve(ReviewDecision(event_ids=[seed["id"]], decision="no_reply", reason="存档"))
    reviewed(kernel, chat, [f"闲聊{i}" for i in range(47)])
    kernel.chat.send(
        chat,
        ChatMessage(
            request_id="quote", text="麻烦查一下这个附件的领取号。", reply_to="event:" + seed["id"]
        ),
    )

    async def read_quote():
        [item] = assigned(peer.requests[-1])[0]["quoted_message"]["attachments"]
        return invoke("reader__read", {"asset_id": item["id"]})

    async def respond():
        receipt = json.loads(peer.requests[-1].messages[-1].content)
        assert receipt["ok"] and receipt["data"]["asset_id"] == file["id"]
        assert receipt["data"]["origin_ref"] == "event:" + seed["id"]
        return answer(receipt["data"]["text"])

    peer = ScriptedProvider(read_quote, respond)
    model(kernel, peer)
    assert (await kernel.scheduler.step())["result"]["status"] == "completed"
    assert kernel.chat.snapshot(chat)["messages"][-1]["text"] == text


def test_keyword_in_later_corrected_fact_is_searchable_without_exposing_a_restricted_fact(kernel):
    chat = kernel.chat.create()["id"]
    [ref] = reviewed(kernel, chat, ["先前的校对表"])
    records = [fact(kernel, ref, f"第{i}栏 épreuve") for i in range(7)]
    last = records[-1]
    kernel.memory.revise(
        last["id"], MemoryEdit(expected_revision=1, content="最后一栏 ÉPREUVE 橘色")
    )
    options = kernel.chat.quote_options(chat, query="épreuve 橘色")
    assert len(options["items"]) == 1 and "橘色" in options["items"][0]["text"]
    assert "第6栏" not in kernel.chat.quote_original(chat, ref)["text"]
    kernel.memory.revise(
        last["id"],
        MemoryEdit(
            expected_revision=2,
            use_scope=["@self"],
            disclosure_scope=["@self"],
            allow_wider_sharing=True,
        ),
    )
    assert not kernel.chat.quote_options(chat, query="橘色")["items"]
    assert "橘色" not in kernel.chat.quote_original(chat, ref)["text"]


async def test_waking_batch_preserves_each_callers_exact_quote(kernel, clock):
    chat = kernel.chat.create()["id"]
    refs = reviewed(kernel, chat, [f"第{i}份独立交接单" for i in range(6)])
    wake = clock.now() + timedelta(hours=1)
    kernel.lifecycle.request_sleep(SleepRequest(earliest_wake_at=wake, latest_wake_at=wake))
    for index, ref in enumerate(refs):
        kernel.chat.send(
            chat, ChatMessage(request_id=str(index), text=f"核查第{index}件", reply_to=ref)
        )
    peer = ScriptedProvider(answer("核对完毕"))
    enable(kernel, peer, max_batch_events=10, debounce_seconds=0)
    await kernel.scheduler.step()
    assert not peer.requests
    clock.advance(seconds=3600)
    await kernel.scheduler.step()
    rows = assigned(peer.requests[0])
    assert [r["quoted_message"]["source_ref"] for r in rows] == refs
    assert [r["quoted_message"]["text"] for r in rows] == [f"第{i}份独立交接单" for i in range(6)]


async def test_forgetting_selected_source_during_generation_retires_late_reply(kernel):
    chat = kernel.chat.create()["id"]
    [ref] = reviewed(kernel, chat, ["只限内部的移交码 S-831"])
    record = fact(kernel, ref, "只限内部的移交码 S-831")
    kernel.chat.send(chat, ChatMessage(request_id="q", text="请核对这份", reply_to=ref))

    async def forget_before_reply():
        assert assigned(peer.requests[0])[0]["quoted_message"]["source_ref"] == ref
        kernel.memory.forget(record["id"], record["revision"])
        return answer("旧回复 S-831")

    peer = ScriptedProvider(forget_before_reply)
    model(kernel, peer)
    await kernel.scheduler.step()
    assert not [r for r in kernel.chat.snapshot(chat)["messages"] if r["role"] == "assistant"]
    [call] = kernel.models.calls()
    assert kernel.diagnostics.call(call["id"])["input"]["status"] == "redacted"
    assert kernel.chat.snapshot(chat)["messages"][-1]["quote"] is None
