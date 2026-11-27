import json
from datetime import timedelta

import pytest
from test_conversation_history import invoke
from test_curiosity import actor, question, record_reply
from test_model_gateway import ScriptedProvider, answer
from test_reading import last_tool
from test_scheduler import enable

from mkbot.assets.reading import PAGE_CHARS
from mkbot.character.curiosity_contracts import QuestionPursuit


async def read_then_pause(k, clock, asset, offsets):
    original = question(k, clock)
    provider = ScriptedProvider(
        *[
            invoke("reader__read", {"asset_id": asset["id"], "offset": offset})
            for offset in offsets
        ],
        record_reply(
            original, kind="unresolved", resolves_question=False, statement="还需要补充材料。"
        ),
    )
    enable(k, provider)
    first = await k.scheduler.step()
    assert first["result"]["status"] == "completed", first
    saved = k.curiosity.get(original["id"])
    assert saved["state"] == "paused"
    return saved, provider


def pursue(k, origin, item, next_step):
    return k.curiosity.pursue(
        origin,
        QuestionPursuit(
            question_id=item["id"],
            expected_revision=item["revision"],
            expected_plan_version=item["plan"]["version"],
            next_step=next_step,
            due_at=k.clock.now() + timedelta(minutes=5),
        ),
    )


@pytest.mark.parametrize("repeat_in_same_round", [False, True])
async def test_new_question_revision_can_recheck_an_original_but_still_stops_a_loop(
    kernel, clock, repeat_in_same_round
):
    k = kernel
    original = k.assets.store("@self", "说明.txt", "图样标有北向。".encode(), personal_reading=True)
    item, peer = await read_then_pause(k, clock, original, [0])
    clock.advance(seconds=2 * 86400)
    addition = k.assets.store(
        "@self", "补页.txt", "北向刻线位于页边。".encode(), personal_reading=True
    )
    chooser = actor(k)
    k.curiosity.context(chooser)
    k.reading.catalog(chooser, "补页", 0)
    pursue(k, chooser, item, "对照补页复核原图")
    k.activities.transition(chooser, "completed")
    clock.advance(seconds=300)
    read = invoke("reader__read", {"asset_id": original["id"], "offset": 0})
    peer.steps.append(read)
    if repeat_in_same_round:
        peer.steps.append(read)
    else:
        peer.steps.append(invoke("reader__read", {"asset_id": addition["id"], "offset": 0}))

        async def resolve():
            previous = [
                json.loads(m.content) for m in peer.requests[-1].messages if m.role == "tool"
            ]
            assert last_tool(peer)["data"]["text"] == "北向刻线位于页边。"
            return record_reply(
                item,
                statement="图样北向刻线位于页边。",
                source_refs=[r["source_ref"] for r in previous],
            )

        peer.steps.append(resolve)
    run = await k.scheduler.step()
    reads = k.db.rows(
        "SELECT id FROM tool_calls WHERE activity_id=? AND tool='reader__read'",
        (run["activity_id"],),
    )
    assert len(reads) == 2, run
    if repeat_in_same_round:
        assert run["result"]["status"] == "paused" and "重复执行" in run["result"]["reason"]
    else:
        assert run["result"]["status"] == "completed", run
        saved = k.curiosity.get(item["id"])
        assert saved["state"] == "resolved" and saved["plan"]["root_id"] == item["plan"]["root_id"]
        assert set(saved["resolution"]["evidence_refs"]) == {"tool:" + r["id"] for r in reads}
    assert not k.outbox.list()


async def test_same_failed_step_needs_a_new_passage_not_another_id_for_already_read_ranges(
    kernel, clock
):
    k = kernel
    asset = k.assets.store(
        "@self",
        "野外手记.txt",
        ("甲" * (2 * PAGE_CHARS) + "末页新记录").encode(),
        personal_reading=True,
    )
    item, peer = await read_then_pause(k, clock, asset, [0, PAGE_CHARS])
    origin = actor(k)
    arguments = {
        "question_id": item["id"],
        "expected_revision": item["revision"],
        "expected_plan_version": item["plan"]["version"],
        "next_step": item["updates"][0]["attempt_step"],
        "due_at": (clock.now() + timedelta(minutes=5)).isoformat(),
    }
    decisions = []

    async def quote_seen():
        latest = last_tool(peer)
        return invoke(
            "reader__cite",
            {
                "source_ref": latest["source_ref"],
                "quote": "甲",
                "offset": latest["data"]["start"] + 10,
            },
        )

    async def read_tail():
        decisions.append(last_tool(peer))
        return invoke("reader__read", {"asset_id": asset["id"], "offset": 2 * PAGE_CHARS - 1})

    async def finish():
        decisions.append(last_tool(peer))
        return answer("")

    # 此段横跨两条早期回执，但其中每个字符都已读过。
    peer.steps.extend(
        [
            invoke("reader__read", {"asset_id": asset["id"], "offset": PAGE_CHARS // 2}),
            quote_seen,
            invoke("curiosity__pursue", arguments),
            read_tail,
            invoke("curiosity__pursue", arguments),
            finish,
        ]
    )
    assert (await k.agent.run(origin))["status"] == "completed"
    first, last = decisions
    assert not first["ok"] and "没有新资料" in first["error"]
    assert last["ok"] and last["data"]["root_id"] == item["plan"]["root_id"]
