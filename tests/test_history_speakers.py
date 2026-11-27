import json
from contextlib import closing
from datetime import timedelta
from types import SimpleNamespace

import pytest
from test_conversation_history import fact, invoke, section
from test_memory_review import resolution
from test_model_gateway import ScriptedProvider
from test_reading import last_tool
from test_scheduler import choice, enable
from test_scheduler_pressure import put, records

from mkbot.domain.models import ReviewDecision
from mkbot.memory.contracts import MemoryProposal
from mkbot.memory.review import ReviewRequest
from mkbot.runtime.kernel import Kernel

GROUP = "group:印坊"


def earlier(k, lines, *, chat=GROUP, source="test"):
    with k.db.transaction() as tx:
        ids = [put(k, tx, chat, text, who, source=source) for who, text in lines]
    k.inbox.resolve(ReviewDecision(event_ids=ids, decision="no_reply", reason="已阅来信"))
    return ["event:" + key for key in ids]


def ask(k, *people):
    with k.db.transaction() as tx:
        return [
            put(k, tx, GROUP, text, author, addressed=addressed)
            for author, text, addressed in people
        ]


def claim(k):
    aid = k.scheduler._claim_batch(GROUP)
    k.activities.claim(aid)
    return aid


async def test_two_members_asking_different_things_get_their_own_matching_statements(kernel):
    k = kernel
    ink, time = earlier(k, [("lin", "INKLINE 我的墨色是秋棕"), ("liu", "BELLTIME 我的钟点是九时")])
    earlier(k, [("lin", "BELLTIME 我的钟点是三时"), ("liu", "INKLINE 我的墨色是深蓝")])
    earlier(k, [("yan", f"INKLINE BELLTIME 排版 {i}") for i in range(15)])
    earlier(k, [("lu", f"日常收件 {i}") for i in range(48)])
    ask(k, ("lin", "INKLINE", False), ("liu", "BELLTIME", False))

    async def reply_from_each_members_words():
        request = provider.requests[-1]
        questions = [row for row in records(request.messages) if row["assigned"]]
        prior = section(request)["items"]
        answers = [
            row["text"]
            for question in questions
            for row in prior
            if row.get("subject_id") == question["subject_id"]
            and question["text"] in row.get("text", "")
        ]
        return choice(
            "reply",
            text="。".join(answers) or "没有找到相应的原话",
            reason="分别核对两位发言人所问的话题",
        )

    provider = ScriptedProvider(reply_from_each_members_words)
    enable(k, provider, debounce_seconds=0)
    turn = await k.scheduler.step()
    assert turn["result"]["status"] == "completed", turn
    selected = {r["source_ref"] for r in section(provider.requests[0])["items"]}
    assert {ink, time} <= selected
    assert (
        k.outbox.list()[0]["payload"]["text"] == "INKLINE 我的墨色是秋棕。BELLTIME 我的钟点是九时"
    )


def test_long_history_excerpt_centres_on_what_its_speaker_asked(kernel):
    k = kernel
    ink, time = earlier(
        k,
        [
            ("lin", "BELLTIME 钟点另有登记。" + "排样" * 900 + " INKLINE 本人的墨色是秋棕。"),
            ("liu", "INKLINE 墨色另有登记。" + "校对" * 900 + " BELLTIME 本人的钟点是九时。"),
        ],
    )
    earlier(k, [("yan", f"今天收纸 {n}") for n in range(48)])
    ask(k, ("lin", "INKLINE", False), ("liu", "BELLTIME", False))
    aid = claim(k)
    incoming = k.context.build(k.activities.get(aid))
    snippets = {
        row["source_ref"]: row for row in section(SimpleNamespace(messages=incoming))["items"]
    }
    for ref, question in [(ink, "INKLINE 本人的墨色是秋棕"), (time, "BELLTIME 本人的钟点是九时")]:
        selected = snippets[ref]
        assert selected["offset"] > 1000 and question in selected["text"] and selected["truncated"]
        start = selected["match"]["start"] - selected["offset"]
        end = selected["match"]["end"] - selected["offset"]
        assert selected["text"][start:end] == question.split()[0]
        reread = k.history.read(aid, ref, offset=selected["offset"], width=len(selected["text"]))
        assert reread["text"] == selected["text"]


def test_middle_members_questions_still_count_when_the_combined_query_is_truncated(kernel):
    k = kernel
    ink, time = earlier(k, [("lin", "INKLINE 墨色秋棕"), ("liu", "BELLTIME 九时到场")])
    earlier(k, [("yan", f"今天收纸 {i}") for i in range(52)])
    ask(
        k,
        ("wu", "题头长信" * 430, False),
        ("lin", "INKLINE", False),
        ("liu", "BELLTIME", False),
        ("wu", "题末长信" * 430, False),
    )
    aid = claim(k)
    activity = k.activities.get(aid)
    whole_batch_query = k.context.memory_query(activity)
    assert len(activity["trigger_event_ids"]) == 4 and all(
        word not in whole_batch_query for word in ("INKLINE", "BELLTIME")
    )
    archive = section(SimpleNamespace(messages=k.context.build(activity)))["items"]
    assert {ink, time} <= {row["source_ref"] for row in archive}
    assert len(archive) == 6


async def test_two_group_members_find_their_own_earlier_words_after_restart(tmp_path, clock):
    path = tmp_path / "print-room"
    with closing(Kernel(path, clock)) as k:
        green, ochre = earlier(k, [("lin", "票夹封面我选石绿"), ("liu", "票夹封面我选赭黄")])
        earlier(k, [("lin", "票夹封面我选群青")], chat="private:lin")
        earlier(k, [("lin", "票夹封面我选朱砂")], source="another")
        others = earlier(k, [("yan", f"票夹封面第 {i} 种印法") for i in range(14)])
        change, promise = earlier(k, [("mu", "更正，周日闭馆"), ("lu", "我答应带尺子")])
        earlier(k, [("lu", f"今天收到了信 {i}") for i in range(48)])
        assigned = ask(k, ("lin", "票夹封面", False), ("liu", "票夹封面", False))

    with closing(Kernel(path, clock)) as k:

        async def answer_from_receipt():
            hits = last_tool(provider)["data"]["items"]
            return choice("reply", text=hits[-1]["text"], reason="按发言人的原话核对颜色")

        provider = ScriptedProvider(
            invoke("history__search", {"query": "票夹封面", "subject_id": "test/lin"}),
            answer_from_receipt,
        )
        enable(k, provider, debounce_seconds=0)
        turn = await k.scheduler.step()
        request = provider.requests[0]
        incoming = records(request.messages)
        assert [item["subject_id"] for item in incoming if item["assigned"]] == [
            "test/lin",
            "test/liu",
        ]
        archive = section(request)["items"]
        found = {item["source_ref"]: item for item in archive}
        assert green in found and ochre in found, [item.get("text") for item in archive]
        assert found[green]["subject_id"] == "test/lin" and found[ochre]["subject_id"] == "test/liu"
        assert {change, promise} <= found.keys() and found.keys() & set(others)
        assert len(archive) <= 6 and len(found) == len(archive)
        assert "群青" not in json.dumps(archive, ensure_ascii=False)
        assert turn["result"]["status"] == "completed", turn
        assert [item["source_ref"] for item in last_tool(provider)["data"]["items"]] == [
            "event:" + assigned[0],
            green,
        ]
        assert [d["payload"]["text"] for d in k.outbox.list()] == ["票夹封面我选石绿"]
        assert len(provider.requests) == 2


def test_author_pages_keep_the_turn_boundary_and_bind_only_visible_hits(kernel, clock):
    k = kernel
    refs = earlier(k, [("lin", f"纸纹归档 {i}") for i in range(9)])
    gone, expired = earlier(k, [("lin", "纸纹旧草样"), ("lin", "纸纹临时样")])
    memory = fact(k, gone, "旧草样")
    k.memory.forget(memory["id"], memory["revision"])
    fact(k, expired, "临时样", kind="current_state", valid_until=clock.now() + timedelta(seconds=1))
    earlier(k, [("lin", "纸纹别处的样本")], chat="group:别处")
    earlier(k, [("lin", "纸纹其他平台")], source="other")
    earlier(k, [("liu", "纸纹另一位成员")])
    clock.advance(seconds=2)
    ask(k, ("liu", "查一查", True))
    aid = claim(k)
    earlier(k, [("lin", "纸纹后来补的")])

    first = k.history.find(aid, "纸纹", subject_id="test/lin")
    assert [r["source_ref"] for r in first["items"]] == list(reversed(refs[-6:]))
    assert first["next_offset"] == 6
    assert set(k.memory.source_references(aid)) == set(refs[-6:])
    second = k.history.find(aid, "", subject_id="test/lin", offset=6)
    assert [r["source_ref"] for r in second["items"]] == refs[:3][::-1]
    assert second["next_offset"] is None and not second["more"]
    assert set(k.memory.source_references(aid)) == set(refs)
    assert not k.history.find(aid, "纸纹", subject_id="absent/lin")["items"]


def test_authors_old_words_keep_the_actual_source_of_a_third_party_update(kernel):
    k = kernel
    old, reported = earlier(k, [("lin", "我选原版蓝笺"), ("liu", "我听说小林最后选了松花笺")])
    previous = MemoryProposal(
        kind="preference", subjects=["test/lin"], content="小林选蓝笺", source_refs=[old]
    )
    first = k.memory.propose(previous, operator=True)
    current = k.memory.propose(
        previous.model_copy(update={"content": "小林选松花笺", "source_refs": [reported]}),
        operator=True,
    )
    review = k.memory_review.create(
        ReviewRequest(
            candidate_id=current["id"],
            candidate_revision=current["revision"],
            existing_id=first["id"],
            existing_revision=first["revision"],
            relation="update",
            reason="核对后来转述的选纸结果",
        )
    )
    k.memory_review.resolve(review["id"], resolution(review, "replace"))
    ask(k, ("lin", "之前怎么说的", True))
    aid = claim(k)
    [item] = k.history.find(aid, "原版", subject_id="test/lin")["items"]
    assert item["source_ref"] == old and item["subject_id"] == "test/lin" and "text" not in item
    [updated] = item["current_memories"]
    assert updated["id"] == current["id"] and updated["confidence"] == "third_party"
    assert updated["source_refs"] == [reported] and updated["content"] == "小林选松花笺"
    assert k.history.read(aid, reported)["subject_id"] == "test/liu"


@pytest.mark.parametrize("addressed", [True, False])
def test_older_usable_words_survive_an_unavailable_newer_hit(kernel, clock, addressed):
    k = kernel
    (own,) = earlier(k, [("lin", "排样我用了长纹纸")])
    (timed,) = earlier(k, [("lin", "排样用短纹纸")])
    fact(k, timed, "短纹纸", kind="current_state", valid_until=clock.now() + timedelta(seconds=1))
    earlier(k, [("liu", f"排样用的是第 {i} 种纸") for i in range(13)])
    earlier(k, [("lu", f"手稿到件 {i}") for i in range(44)])
    clock.advance(seconds=2)
    ask(k, ("lin", "排样", addressed))
    aid = claim(k)
    messages = k.context.build(k.activities.get(aid))
    visible = {item["source_ref"] for item in section(SimpleNamespace(messages=messages))["items"]}
    assert own in visible and timed not in visible
    assert timed not in k.memory.source_references(aid)
