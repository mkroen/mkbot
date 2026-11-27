import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from test_conversation_history import invoke
from test_curiosity import memory
from test_model_gateway import ScriptedProvider, answer
from test_reading import last_tool, send
from test_scheduler import enable, setting
from test_self_context import memory as self_memory
from test_self_context import own_fragment

from mkbot.api.app import create_app
from mkbot.character.self_context import SelfContextQuery
from mkbot.memory.contracts import MemoryEdit
from mkbot.memory.review import ReviewRequest
from mkbot.runtime.kernel import Kernel

PREFERENCE = "我想继续试做手工版画里的错位套色。"
QUESTION = "薄纸和厚纸上的套色偏移有什么区别？"
PASSAGE = "试印时第二块色版右移了一毫米，纸面上多出一道蓝边。"


@pytest.mark.parametrize("personal", [True, False], ids=["idle", "chat"])
async def test_real_reading_interest_can_shape_a_new_goal_after_a_busy_week(
    tmp_path, clock, personal
):
    path = tmp_path / "studio"
    provider = ScriptedProvider()
    k = Kernel(path, clock)

    def finish(text):
        if personal:
            return invoke(
                "life__wait_until",
                {"until": (clock.now() + timedelta(days=1)).isoformat(), "reason": text},
            )
        return answer(text)

    async def remember():
        receipt = last_tool(provider)
        assert receipt["data"]["text"] == PASSAGE
        return invoke(
            "memory__remember",
            {
                "kind": "preference",
                "tier": "long",
                "subjects": ["self"],
                "content": PREFERENCE,
                "source_refs": [receipt["source_ref"]],
            },
        )

    try:
        enable(k, provider)
        audience = "@self" if personal else k.chat.create()["id"]
        other = k.chat.create()["id"]
        asset = k.assets.store(
            audience, "套色试印.txt", PASSAGE.encode(), personal_reading=personal
        )
        clock.advance(seconds=86400)
        if personal:
            setting(k, "scheduler", autonomous_enabled=True)
        else:
            send(k, audience, "这张试印你看看。", asset)
        provider.steps.extend(
            [invoke("reader__read", {"asset_id": asset["id"]}), remember, finish("看过试印了。")]
        )
        first = await k.scheduler.step()
        assert first["result"]["status"] == "completed", first
        k.chat.deliver()
        (interest,) = k.db.rows("SELECT id,revision FROM memories WHERE kind='preference'")
        (source,) = k.memory.get(interest["id"])["evidence_refs"]
        assert k.consolidation.source(source)["text"] == PASSAGE
        clock.advance(seconds=8 * 86400)
        for n in range(128):
            memory(k, f"展架上的纸盒编号为 R{n:03}。", scope=[audience])
    finally:
        k.close()

    k = Kernel(path, clock)
    try:
        k.models.register("primary", provider)
        if not personal:
            send(k, audience, "接下来你想做些什么？")

        async def choose():
            rows = own_fragment(provider.requests[-1].messages)["memories"]
            chosen = next((row for row in rows if row["kind"] == "preference"), None)
            if chosen is None:
                return finish("暂时没想好。")
            assert chosen["content"] == PREFERENCE and chosen["source_refs"] == [source]
            return invoke(
                "curiosity__open",
                {
                    "question": QUESTION,
                    "reason": "想接着比较试印时发现的色边。",
                    "next_step": "下次对照两种纸张的试印。",
                    "interest": {"id": chosen["id"], "revision": chosen["revision"]},
                    "due_at": (clock.now() + timedelta(days=1)).isoformat(),
                },
            )

        provider.steps.extend([choose, finish("我想对照两种纸张上的套色偏移。")])
        later = await k.scheduler.step()
        assert later["result"]["status"] == "completed", later
        k.chat.deliver()
        questions = k.curiosity.list(audience)
        assert [item["question"] for item in questions] == [QUESTION], [
            r["content"] for r in own_fragment(provider.requests[-1].messages)["memories"]
        ]
        goal = questions[0]
        assert goal["interest"]["content"] == PREFERENCE
        assert goal["interest"]["evidence_refs"] == [source]
        assert (goal["interest_id"], goal["interest_revision"]) == (
            interest["id"],
            interest["revision"],
        )
        assert goal["plan"]["root_id"] == later["activity_id"] and goal["state"] == "scheduled"
        assert not k.curiosity.list(other)
        assert not k.self_context.inspect(SelfContextQuery(audience=other))["memories"]["interest"]
        assert k.memory.get(interest["id"])["revision"] == interest["revision"]
        if not personal:
            assert (
                k.chat.snapshot(audience)["messages"][-1]["text"]
                == "我想对照两种纸张上的套色偏移。"
            )
        assert not k.chat.snapshot(other)["messages"]
    finally:
        k.close()


def test_management_can_find_an_older_interest_and_pick_a_separate_learning_record(tmp_path, clock):
    with TestClient(create_app(tmp_path / "studio", "studio-test-token", clock=clock)) as client:
        client.headers["Authorization"] = "Bearer studio-test-token"
        k = client.app.state.kernel
        k.lifecycle.pause(True)
        saved = memory(k, PREFERENCE, kind="preference")
        result = memory(k, PASSAGE, kind="experience")
        other = k.chat.create()["id"]
        memory(k, "只在另一会话谈过的套色", scope=[other], kind="preference")
        clock.advance(seconds=86400)
        for n in range(64):
            memory(k, f"想试试第 {n} 种装帧方案。", kind="preference")
            memory(k, f"展架上的纸盒编号为 R{n:03}。")
        setting(k, "memory", context_max_items=1, context_max_chars=100)
        original = k.memory.get(saved["id"])

        def page(purpose, **params):
            response = client.get(
                "/api/curiosity-resources/page", params={"purpose": purpose, **params}
            )
            assert response.status_code == 200, response.text
            return response.json()

        current = page("interest")
        assert current["previous_offset"] is None and current["total"] == 65
        ids = []
        while current:
            ids.extend(row["id"] for row in current["items"])
            assert {row["kind"] for row in current["items"]} == {"preference"}
            if current["next_offset"] is None:
                break
            current = page("interest", offset=current["next_offset"])
            assert current["total"] == 65
        assert len(ids) == len(set(ids)) == 65 and saved["id"] == ids[-1]
        assert [r["id"] for r in page("interest", query="错位套色")["items"]] == [saved["id"]]
        assert [r["id"] for r in page("learning", query="蓝边")["items"]] == [result["id"]]
        assert not page("interest", audience=other, query="错位")["items"]
        assert k.memory.get(saved["id"]) == original
        assert not k.db.rows("SELECT * FROM memory_selections")
        assert not k.models.calls()
        assert client.get("/api/curiosity-resources").status_code == 200
        overview = client.post("/api/character/self-context", json={"audience": "@self"}).json()
        assert overview["has_more"]
        assert any(r["id"] == result["id"] for r in overview["memories"]["experience"])
        assert PREFERENCE not in json.dumps(page("interest", audience=other), ensure_ascii=False)
        created = client.post(
            "/api/curiosity",
            json={
                "request_id": "old-print",
                "question": QUESTION,
                "reason": "接着试印",
                "next_step": "比较色边",
                "interest": {"id": saved["id"], "revision": saved["revision"]},
            },
        )
        assert created.status_code == 201, created.text
        item = created.json()
        assert item["interest"]["content"] == PREFERENCE and item["interest"]["valid"]
        applied = client.post(
            f"/api/curiosity/{item['id']}/record",
            json={
                "expected_revision": item["revision"],
                "expected_plan_version": item["plan"]["version"],
                "memory": {"id": result["id"], "revision": result["revision"]},
                "reason": "查过试印原件",
            },
        )
        assert applied.status_code == 200, applied.text
        assert applied.json()["resolution"]["id"] == result["id"]
        k.memory.forget(saved["id"], saved["revision"])
        after = client.get(f"/api/curiosity/{item['id']}").json()
        assert not after["interest"] or not after["interest"]["valid"]
        assert not page("interest", query="错位套色")["items"]


def test_hidden_expired_and_disputed_preferences_never_fill_an_audience_slot(kernel, clock):
    k = kernel
    allowed = memory(k, "一直想了解丝网版画", kind="preference", scope=["*"])
    disputed = memory(k, "想长期练习草书", kind="preference", scope=["*"])
    candidate = memory(k, "最近想暂停练习草书", kind="preference", scope=["private:one"])
    k.memory_review.create(
        ReviewRequest(
            candidate_id=candidate["id"],
            candidate_revision=1,
            existing_id=disputed["id"],
            existing_revision=1,
            reason="暂待本人核实",
        )
    )
    self_memory(
        k,
        "本周想学陶艺",
        kind="preference",
        scope=["*"],
        valid_until=clock.now() + timedelta(hours=8),
    )
    self_memory(k, "另一位读者的爱好", kind="preference", subjects=["visitor"], scope=["*"])
    self_memory(k, "只能在自己的手记中使用", kind="preference", scope=["@self"])
    clock.advance(seconds=86400)
    for n in range(106):
        memory(k, f"作品架编号 {n}。", scope=["*"])
    for audience, expected in [
        ("private:one", {allowed["id"]}),
        ("private:two", {allowed["id"], disputed["id"]}),
    ]:
        view = k.self_context.inspect(SelfContextQuery(audience=audience))
        assert {r["id"] for r in view["memories"]["interest"]} == expected
        assert {
            r["id"] for r in k.curiosity.resource_page(audience, "interest", "", 0)["items"]
        } == expected
        assert sum(map(len, view["memories"].values())) == 100 and view["has_more"]
    k.memory.forget(allowed["id"], allowed["revision"])
    assert not k.curiosity.resource_page("private:one", "interest", "", 0)["items"]


def test_an_off_page_draft_choice_is_revalidated_for_its_purpose_audience_and_revision(kernel):
    k = kernel
    first = memory(k, "想研究蓝边套色", kind="preference", scope=["private:one"])
    second = memory(k, "想了解纸张装帧", kind="preference", scope=["private:one"])
    ident = first["id"]

    def lookup(audience="private:one", purpose="interest", selected=ident):
        return k.curiosity.resource_page(audience, purpose, "装帧", 0, selected_id=selected)

    result = lookup()
    assert [row["id"] for row in result["items"]] == [second["id"]]
    assert result["selected"]["id"] == ident and result["selected"]["revision"] == first["revision"]
    assert result["selected"]["source_refs"] == first["evidence_refs"]
    assert lookup("private:two")["selected"] is None
    assert lookup(purpose="learning")["selected"] is None
    assert lookup(selected="unknown")["selected"] is None
    changed = k.memory.revise(
        ident, MemoryEdit(expected_revision=first["revision"], content="想比较绿边套色")
    )
    assert lookup()["selected"]["revision"] == changed["revision"]
    assert lookup()["selected"]["content"] == "想比较绿边套色"
    k.memory.forget(ident, changed["revision"])
    assert lookup()["selected"] is None
