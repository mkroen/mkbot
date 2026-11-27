import json
from contextlib import closing

import pytest
from test_context_provenance import group_context
from test_model_gateway import ScriptedProvider, answer
from test_scheduler import enable, receive, setting

from mkbot.models.contracts import Message, ModelReply, ToolCall, ToolDefinition
from mkbot.runtime.kernel import Kernel
from mkbot.storage.database import encode


def memory_call(source):
    return ToolCall(
        id="remember",
        name="memory__remember",
        arguments={
            "kind": "fact",
            "subjects": ["self"],
            "tier": "long",
            "content": "本组约在北馆领取样张。",
            "source_refs": [source],
        },
    )


def checkpoint(k, aid, state):
    activity = k.activities.get(aid)
    k.activities.checkpoint(aid, activity["version"], activity["checkpoint"] | {"agent": state})


@pytest.mark.parametrize(
    "case",
    [
        "cached",
        "pending",
        "partial",
        "already_cancelled",
        "no_snapshot",
        "changed_revision",
        "unrelated_revision",
        "mixed_versions",
        "changed_tool",
        "changed_prompt",
        "changed_reply",
        "no_install_receipt",
    ],
)
async def test_reopen_a35_generic_catalog_decision_with_its_original_evidence(
    tmp_path, clock, case
):
    path = tmp_path / "checkpoint"
    with closing(Kernel(path, clock)) as k:
        activity, source = group_context(k)
        aid = activity["id"]
        calls = [memory_call(source)]
        if case in {"partial", "mixed_versions"}:
            calls.insert(
                0,
                ToolCall(
                    id="first",
                    name="notebook__write",
                    arguments={"key": "draft", "text": "前一项已结案"},
                ),
            )
        reply = ModelReply(tool_calls=calls)
        original = ScriptedProvider(reply)
        enable(k, original)
        if case == "no_snapshot":
            setting(k, "diagnostics", enabled=False)
        messages = k.context.build(activity)
        messages.insert(3, Message(role="user", content="这段资料仅供本组核对。"))
        state = {
            "messages": [m.model_dump(mode="json") for m in messages],
            "decision": 0,
            "tool_index": 0,
            "pending": None,
            "result": None,
        }
        checkpoint(k, aid, state)
        tools = [
            ToolDefinition.model_validate(t) for t in k.plugins.offer(grouped_review=True)["tools"]
        ]
        if case == "changed_tool":
            tools[0].description += "带有额外说明"
        # a35 的显式网关没有识别出这张清单，实际尝试仍留有完整请求指纹。
        k.models.decision_offer = None
        await k.models.call(
            aid,
            f"{aid}:decision:0",
            "planner",
            messages,
            tools=tools,
            max_output_tokens=1024 if case == "no_snapshot" else 701,
        )
        assert len(original.requests) == 1
        attempt = k.models.calls()[0]["id"]
        assert k.diagnostics.call(attempt)["plugins"] is None

        if case in {"pending", "partial", "already_cancelled", "changed_reply"}:
            state["pending"] = reply.model_dump(mode="json")
            state["plugin_offer"] = {"decision": 0, "bindings": {}, "legacy": True}
            state["messages"].append(
                Message(role="assistant", tool_calls=calls).model_dump(mode="json")
            )
            checkpoint(k, aid, state)
        if case in {"partial", "already_cancelled"}:
            saved = await k.plugins.execute(aid, f"{aid}:tool:0:0", calls[0])
            assert not saved.ok and "旧模型决定" in saved.error
            if case == "partial":
                state["messages"].append(
                    Message(
                        role="tool",
                        tool_call_id=calls[0].id,
                        content=encode(saved.model_dump(mode="json")),
                    ).model_dump(mode="json")
                )
                state["tool_index"] = 1
        if case in {"changed_revision", "unrelated_revision", "mixed_versions"}:
            tool = "memory__remember" if case == "changed_revision" else "notebook__write"
            pin = k.plugins.offer(activity_id=aid)["bindings"][tool]
            k.plugins.set_enabled(pin["id"], False, pin["revision"])
            k.plugins.set_enabled(pin["id"], True, pin["revision"] + 1)
        if case == "changed_prompt":
            state["messages"][3]["content"] = "替换后的资料"
        if case == "changed_reply":
            state["pending"]["tool_calls"][0]["arguments"]["content"] = "替换后的选择"
        if case == "no_install_receipt":
            with k.db.transaction() as tx:
                tx.execute(
                    "DELETE FROM audit WHERE event_type='plugin.installed' AND entity_id='memory'"
                )
        checkpoint(k, aid, state)

    expected = case in {
        "cached",
        "pending",
        "partial",
        "no_snapshot",
        "unrelated_revision",
        "mixed_versions",
    }
    with closing(Kernel(path, clock)) as k:
        continuation = ScriptedProvider(answer("本轮完成。"))
        k.models.register("primary", continuation)
        assert (await k.agent.run(aid))["status"] == "completed"
        rows = k.memory.list()
        assert len(rows) == int(expected)
        if expected:
            assert rows[0]["use_scope"] == rows[0]["disclosure_scope"] == ["group:public"]
            assert rows[0]["evidence_refs"] == [source]
        work = k.db.rows(
            "SELECT tool,status FROM tool_calls WHERE activity_id=? ORDER BY rowid", (aid,)
        )
        if case in {"partial", "mixed_versions"}:
            assert work.pop(0) == {"tool": "notebook__write", "status": "cancelled"}
        assert work == [
            {"tool": "memory__remember", "status": "succeeded" if expected else "cancelled"}
        ]
        assert len(continuation.requests) == 1
        assert k.db.rows(
            "SELECT id FROM model_calls WHERE activity_id=? AND request_key=?",
            (aid, f"{aid}:decision:0"),
        ) == [{"id": attempt}]
    with closing(Kernel(path, clock)) as k:
        assert (await k.agent.run(aid))["status"] == "completed"
        assert len(k.memory.list()) == int(expected) and len(k.models.calls()) == 2


@pytest.mark.parametrize("expanded", [False, True])
async def test_explicit_gateway_pins_only_the_review_schema_actually_sent(kernel, expanded):
    k = kernel
    route = "group:proofs"
    ids = [
        receive(k, s, route, conversation_kind="group")
        for s in ["可以取样张了吗？", "名单已核过。"]
    ]
    aid = k.scheduler._claim_batch(route)
    activity = k.activities.claim(aid)
    review = ToolCall(
        id="mixed",
        name="life__review",
        arguments={
            "decision": "no_reply",
            "reason": "名单已核过",
            "text": "可以取样张。",
            "overrides": [
                {"source_refs": ["event:" + ids[0]], "decision": "reply", "reason": "回答取样问题"}
            ],
        },
    )
    provider = ScriptedProvider(ModelReply(tool_calls=[review]), answer("按整批处理。"))
    enable(k, provider)
    messages = k.context.build(activity)
    checkpoint(
        k,
        aid,
        {
            "messages": [m.model_dump(mode="json") for m in messages],
            "decision": 0,
            "pending": None,
            "tool_index": 0,
            "result": None,
        },
    )
    tools = k.plugins.definitions(activity_id=aid) if expanded else k.plugins.definitions()
    await k.models.call(aid, f"{aid}:decision:0", "planner", messages, tools=tools)
    pin = json.loads(
        k.db.rows(
            "SELECT json_extract(data,'$.plugin_offer') AS offer FROM audit "
            "WHERE event_type='model.started' AND entity_id=?",
            (k.models.calls()[0]["id"],),
        )[0]["offer"]
    )
    assert bool(pin.get("grouped_review")) == expanded
    assert (await k.agent.run(aid))["status"] == "completed"
    if expanded:
        assert len(provider.requests) == 1
        saved = k.db.rows("SELECT payload FROM activity_decisions WHERE activity_id=?", (aid,))
        assert json.loads(saved[0]["payload"])["overrides"] == [
            review.arguments["overrides"][0] | {"revisit_at": None}
        ]
    else:
        assert len(provider.requests) == 2
        error = json.loads(provider.requests[1].messages[-1].content)
        assert not error["ok"] and "参数与定义不符" in error["error"]
        assert not k.db.rows("SELECT id FROM tool_calls WHERE tool='life__review'")
