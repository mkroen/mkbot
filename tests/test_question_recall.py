import json
from datetime import timedelta

import pytest
from test_conversation_history import invoke
from test_curiosity import actor, question, record_reply
from test_model_gateway import ScriptedProvider, answer
from test_outreach import decision, proposal, target
from test_reading import last_tool, send
from test_scheduler import enable, setting

from mkbot.domain.errors import AdmissionDenied, ContextInvalidated
from mkbot.domain.models import ActivityRequest
from mkbot.memory.contracts import MemoryProposal
from mkbot.runtime.kernel import Kernel


async def completed(k):
    turn = await k.scheduler.step()
    assert turn.get("result", {}).get("status") == "completed", turn
    return turn["activity_id"]


async def test_new_reading_returns_to_original_question_across_days_and_shares_result(
    tmp_path, clock
):
    path = tmp_path / "interest"
    title = "那枚空心圆为什么画在地图边上？"
    mark = "LANTERN47"
    first_line = f"地图右缘画着一枚空心圆，旁印 {mark}。"
    new_line = f"{mark} 是潮位刻度的起读标记。"
    provider = ScriptedProvider()
    k = Kernel(path, clock)
    try:
        chat = target(k, topics="潮汐图")
        other = target(k)
        enable(k, provider)
        setting(k, "execution", max_steps=24)
        setting(k, "outreach", enabled=True)
        first = k.assets.store(chat, "随手记.html", f"<p>{first_line}</p>".encode())
        send(k, chat, "我在旧图背面抄了一段，你看看。", first)

        async def cite_first():
            read = last_tool(provider)
            return invoke("reader__cite", {"source_ref": read["source_ref"], "quote": first_line})

        async def ask():
            citation = last_tool(provider)
            return invoke(
                "curiosity__open",
                {
                    "question": title,
                    "reason": "图边符号没有图例。",
                    "next_step": "等另一份图例再比较。",
                    "source_refs": [citation["source_ref"]],
                    "due_at": (clock.now() + timedelta(minutes=5)).isoformat(),
                },
            )

        provider.steps.extend(
            [
                invoke("reader__read", {"asset_id": first["id"]}),
                cite_first,
                ask,
                answer("我想弄清这个符号。"),
            ]
        )
        root = await completed(k)
        (original,) = k.curiosity.list(chat)
        assert original["question"] == title and original["plan"]["root_id"] == root
        (first_ref,) = original["basis_refs"]
        assert k.consolidation.source(first_ref)["text"] == first_line
        clock.advance(seconds=300)
        provider.steps.append(
            record_reply(
                original, kind="unresolved", resolves_question=False, statement="现有记录缺少图例。"
            )
        )
        await completed(k)
        assert k.curiosity.get(original["id"])["state"] == "paused"
        clock.advance(seconds=86400)
        for topic in ["星图颜色", "邮票齿孔", "书脊烫金", "竹笛调音", "盆栽剪枝", "织物纹路"]:
            question(k, clock, due=False, conversation_id=chat, question=topic)
    finally:
        k.close()

    clock.advance(seconds=2 * 86400)
    k = Kernel(path, clock)
    try:
        k.models.register("primary", provider)
        second = k.assets.store(chat, "补页.html", f"<p>{new_line}</p>".encode())
        send(k, chat, "整理抽屉时又找到一张。", second)

        async def look_back():
            request = provider.requests[-1]
            prompt = next(
                m.content
                for m in request.messages
                if m.content.startswith("当前受众可用的兴趣与问题")
            )
            assert original["id"] not in prompt
            assert last_tool(provider)["data"]["text"] == new_line
            if "curiosity__recall" not in {t.name for t in request.tools}:
                return answer("我读到了补页，但没找到先前的问题。")
            return invoke("curiosity__recall", {"query": new_line.split()[0]})

        async def schedule():
            result = last_tool(provider)
            assert result["ok"], result
            (old,) = result["data"]["items"]
            assert old["id"] == original["id"] and old["state"] == "paused"
            assert old["reading"]["asset_id"] == first["id"]
            assert old["reading"]["source_ref"] == first_ref
            return invoke(
                "curiosity__pursue",
                {
                    "question_id": old["id"],
                    "expected_revision": old["revision"],
                    "expected_plan_version": old["plan_version"],
                    "next_step": "用补页核对图例。",
                    "due_at": (clock.now() + timedelta(minutes=5)).isoformat(),
                },
            )

        provider.steps.extend(
            [
                invoke("reader__read", {"asset_id": second["id"]}),
                look_back,
                schedule,
                answer("我会把补页和先前的观察对照。"),
            ]
        )
        await completed(k)
        saved = k.curiosity.get(original["id"])
        assert saved["state"] == "scheduled" and saved["plan"]["root_id"] == root
        assert not k.outreach.list()
        clock.advance(seconds=300)

        async def read_original():
            (hit,) = last_tool(provider)["data"]["items"]
            reading = hit["reading"]
            return invoke(
                "reader__read", {"asset_id": reading["asset_id"], "offset": reading["start"]}
            )

        async def find_supplement():
            assert last_tool(provider)["data"]["text"] == first_line
            return invoke("reader__list", {"query": "补页"})

        async def read_supplement():
            (item,) = last_tool(provider)["data"]["items"]
            return invoke("reader__read", {"asset_id": item["id"], "offset": 0})

        async def resolve():
            reads = [
                json.loads(m.content) for m in provider.requests[-1].messages if m.role == "tool"
            ]
            evidence = [r for r in reads if r.get("data", {}).get("text") in (first_line, new_line)]
            assert [r["data"]["text"] for r in evidence] == [first_line, new_line]
            return record_reply(
                saved,
                statement="旧图的空心圆标出潮位刻度的起读位置。",
                source_refs=[r["source_ref"] for r in evidence],
            )

        provider.steps.extend(
            [
                invoke("curiosity__recall", {"query": title}),
                read_original,
                find_supplement,
                read_supplement,
                resolve,
            ]
        )
        await completed(k)
        result = k.curiosity.get(original["id"])
        assert result["state"] == "resolved" and result["plan"]["root_id"] == root
        assert len(result["plan"]["runs"]) == 2
        learned = result["resolution"]
        documents = [k.consolidation.source(ref) for ref in learned["evidence_refs"]]
        assert sorted(d["text"] for d in documents) == sorted([first_line, new_line])
        assert first_ref in learned["scope_refs"] and first_ref not in learned["evidence_refs"]
        assert all(d["reading"]["original_verified"] for d in documents)
        assert not k.outreach.list()

        # 原会话给过分享许可，其它会话即使允许主动联系，也拿不到这两份资料。
        with pytest.raises(ContextInvalidated):
            k.outreach.propose(proposal(k, other, learned))
        clock.advance(seconds=12)
        send(k, chat, "以后发现有关这张图的新线索也可以发给我。")

        async def propose():
            records = last_tool(provider)["data"]["items"]
            memory = next(r for r in records if r["content"] == learned["content"])
            return invoke(
                "outreach__propose",
                {
                    "conversation_id": chat,
                    "kind": "share",
                    "rationale": "对方在整理这张旧图，关心它的图例。",
                    "memories": [{"id": memory["id"], "revision": memory["revision"]}],
                },
            )

        provider.steps.extend(
            [
                invoke("memory__recall", {"query": "潮位刻度", "subjects": ["self"]}),
                propose,
                answer("记下了。"),
            ]
        )
        await completed(k)
        (pending,) = k.outreach.list()
        assert pending["status"] == "waiting"
        provider.steps.append(decision(text=learned["content"]))
        clock.advance(seconds=12)
        await completed(k)
        k.chat.deliver()
        assert k.outreach.get(pending["id"])["delivery"]["status"] == "sent"
        assert (
            sum(m.get("text") == learned["content"] for m in k.chat.snapshot(chat)["messages"]) == 1
        )
        assert not k.chat.snapshot(other)["messages"]
        later = actor(k, chat)
        assert not k.curiosity.recall(later, mark)["items"]
        setting(k, "curiosity", context_questions=10, context_chars=12000)
        remembered = next(
            q for q in k.curiosity.context(later)["items"] if q["id"] == original["id"]
        )
        assert remembered["resolution"]["source_refs"] == learned["evidence_refs"]
        assert "scope_refs" not in remembered["resolution"]
    finally:
        k.close()


def test_lookup_limits_only_select_matching_open_questions(kernel, clock):
    k = kernel
    local, other = "private:alice", "private:bob"
    first = question(k, clock, due=False, question="铜版编号", conversation_id=local)
    second = question(k, clock, due=False, question="铜版颜色", conversation_id=local)
    question(k, clock, due=False, question="铜版私稿", conversation_id=other)
    question(k, clock, due=False, question="铜版自用")
    question(k, clock, due=False, question="乐谱节拍", conversation_id=local)
    setting(k, "curiosity", context_questions=1)
    activity = actor(k, local)
    hits = k.curiosity.recall(activity, "铜版")
    assert hits["has_more"] and [h["id"] for h in hits["items"]] == [second["id"]]
    assert k.curiosity.recall(activity, "不存在的线索") == {"items": [], "has_more": False}
    assert k.db.rows(
        "SELECT question_id FROM curiosity_selections WHERE activity_id=?", (activity,)
    ) == [{"question_id": second["id"]}]
    assert k.curiosity.get(first["id"])["state"] == "open"
    long_question = question(
        k, clock, due=False, conversation_id=local, question="双引号" + '"' * 1450
    )
    setting(k, "curiosity", context_chars=500)
    bounded = k.curiosity.recall(activity, "双引号")
    assert [r["id"] for r in bounded["items"]] == [long_question["id"]]
    assert len(json.dumps(bounded, ensure_ascii=False, separators=(",", ":"))) <= 500
    setting(k, "curiosity", context_questions=0)
    assert k.curiosity.recall(activity, "铜版") == {"items": [], "has_more": False}
    setting(k, "curiosity", enabled=False)
    with pytest.raises(AdmissionDenied, match="关闭"):
        k.curiosity.recall(activity, "铜版")


async def test_lookup_respects_original_citation_event_boundary_and_forgetting(kernel, clock):
    k = kernel
    chat, foreign = k.chat.create()["id"], k.chat.create()["id"]
    provider = ScriptedProvider(answer("收到了。"))
    enable(k, provider)
    old_event = send(k, chat, "这是第一封信。")
    await completed(k)
    earlier = k.activities.create(
        ActivityRequest(
            kind="chat", goal="回看第一封信", conversation_id=chat, trigger_event_ids=[old_event]
        )
    )["id"]
    clock.advance(seconds=20)
    before_quote = "没有引用的页眉 HIDDEN77。"
    quoted = "铭牌标记 SIGMA78。"
    source = k.assets.store(chat, "观察.html", f"<p>{before_quote}</p><p>{quoted}</p>".encode())
    event = send(k, chat, "第二封信附上抄件。", source)

    async def quote():
        return invoke(
            "reader__cite", {"source_ref": last_tool(provider)["source_ref"], "quote": quoted}
        )

    async def open_question():
        return invoke(
            "curiosity__open",
            {
                "question": "SIGMA78 对应哪一册？",
                "reason": "需要查目录",
                "next_step": "对照目录",
                "source_refs": [last_tool(provider)["source_ref"]],
            },
        )

    provider.steps.extend(
        [
            invoke("reader__read", {"asset_id": source["id"]}),
            quote,
            open_question,
            answer("还需要目录。"),
        ]
    )
    await completed(k)
    k.activities.claim(earlier)
    assert k.curiosity.recall(earlier, "SIGMA78") == {"items": [], "has_more": False}
    assert not k.curiosity.context(earlier)["items"]
    assert k.curiosity.recall(actor(k, foreign), "SIGMA78") == {"items": [], "has_more": False}
    current = actor(k, chat)
    assert k.curiosity.recall(current, "HIDDEN77") == {"items": [], "has_more": False}
    (hit,) = k.curiosity.recall(current, "铭牌")["items"]
    offset = len(before_quote) + 1
    assert (hit["reading"]["start"], hit["reading"]["end"]) == (offset, offset + len(quoted))
    assert "previous_readings" not in k.curiosity.context(current)["items"][0]
    continuation = k.activities.create(
        ActivityRequest(
            kind="plan_step", goal="核对铭牌", conversation_id=chat, parent_id=hit["id"]
        )
    )["id"]
    k.activities.claim(continuation)
    question_view = k.curiosity.context(continuation)["items"][0]
    (previous,) = question_view["previous_readings"]
    assert previous["excerpt"] == quoted
    assert previous["source_ref"] == hit["reading"]["source_ref"]
    assert previous["start"] == offset
    setting(
        k,
        "curiosity",
        context_chars=500
        + len(
            json.dumps(
                {key: value for key, value in question_view.items() if key != "previous_readings"},
                ensure_ascii=False,
                separators=(",", ":"),
            )
        ),
    )
    assert "previous_readings" not in k.curiosity.context(continuation)["items"][0]
    assert k.curiosity.get(hit["id"])["plan"]["runs"] == []
    record = k.memory.propose(
        MemoryProposal(
            kind="fact", subjects=["档案"], content="第二封信", source_refs=["event:" + event]
        ),
        operator=True,
    )
    k.memory.forget(record["id"], record["revision"])
    assert k.curiosity.recall(actor(k, chat), "SIGMA78") == {"items": [], "has_more": False}
    with pytest.raises(ContextInvalidated):
        k.assert_context(current)
    with pytest.raises(ContextInvalidated):
        k.assert_context(continuation)
