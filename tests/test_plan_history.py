import json
from contextlib import closing

from test_idle_opportunities import shelf
from test_model_gateway import ScriptedProvider
from test_pdf_reading import FIXTURES, read
from test_plans import progress
from test_reading import confirmed, last_tool
from test_scheduler import enable, setting

from mkbot.runtime.kernel import Kernel
from mkbot.runtime.planning import ManualPlan


async def two_rounds(path, clock):
    peer = ScriptedProvider()
    with closing(Kernel(path, clock)) as k:
        enable(k, peer)
        plan = k.plans.create(
            ManualPlan(
                goal="核对南草甸的关闭日",
                next_step="查阅两份公告",
                due_at=clock.now(),
                completion_mode="evidence",
                acceptance_criteria="以管理处回执为准",
            )
        )
        paper = k.assets.store(
            "@self",
            "管理处公告.pdf",
            (FIXTURES / "meadow-1.pdf").read_bytes(),
            personal_reading=True,
        )
        sign = shelf(k, "入口挂牌.txt", "南草甸周五关闭。")

        async def read_notice():
            return read(paper, page=2, offset=last_tool(peer)["data"]["next_offset"])

        async def compare():
            refs = ["tool:" + r["id"] for r in confirmed(k)[-2:]]
            return progress(
                clock,
                result="入口挂牌与原公告不一致",
                progress="有两种日期，等待核实",
                next_step="等管理处复核",
                evidence_refs=refs,
            )

        peer.steps.extend([read(paper, page=2), read_notice, read(sign), compare])
        assert (await k.scheduler.step())["result"]["status"] == "completed"
        assert k.plans.get(plan["id"])["status"] == "waiting"

    with closing(Kernel(path, clock)) as k:
        k.models.register("primary", peer)
        receipt = shelf(k, "管理处复核联.txt", "旧挂牌已撤下，现行关闭日为周二。")
        clock.advance(seconds=60)

        async def revisit():
            message = next(
                m.content
                for m in peer.requests[-1].messages
                if m.content.startswith("当前受众可用的目标与进度资料")
            )
            (entry,) = json.loads(message.split("\n", 1)[1])
            original = next(e for e in entry["evidence"] if e["name"] == paper["name"])
            assert original["read"]["page"] == 2 and original["read"]["offset"] > 0
            assert "text" not in original and "旧挂牌" not in message
            return read(receipt)

        async def finish():
            old = "tool:" + confirmed(k)[1]["id"]
            return progress(
                clock,
                "completed",
                result="已核实周二关闭",
                progress="以复核联为准",
                evidence_refs=[last_tool(peer)["source_ref"], old],
            )

        peer.steps.extend([revisit, finish])
        assert (await k.scheduler.step())["result"]["status"] == "completed"
        assert k.plans.get(plan["id"])["status"] == "completed"
        setting(k, "scheduler", enabled=False)
    return plan["id"], receipt


async def test_applied_decisions_link_the_receipts_they_cited_and_honor_forgetting(tmp_path, clock):
    plan, receipt = await two_rounds(tmp_path, clock)
    with closing(Kernel(tmp_path, clock)) as k:
        history = k.plans.followup.history(plan)
        last, first = history["runs"]
        assert [last["plan_status"], first["plan_status"]] == ["completed", "waiting"]
        assert not history["other_evidence"]
        new, reused = last["outcome"]["evidence"]
        old, sign = first["outcome"]["evidence"]
        assert new["name"] == receipt["name"] and old == reused
        assert old["read"]["page"] == 2 and sign["name"] == "入口挂牌.txt"
        # An acknowledged tool row with uncertain underlying work cannot substantiate completion.
        with k.db.transaction() as tx:
            tx.execute(
                "UPDATE work SET status='unknown' WHERE id="
                "(SELECT work_id FROM tool_calls WHERE id=?)",
                (new["source_id"][5:],),
            )
        uncertain = k.plans.followup.history(plan)["runs"][0]["outcome"]["evidence"][0]
        assert not uncertain["valid"] and "name" not in uncertain and "read" not in uncertain
        with k.db.transaction() as tx:
            k.memory.suppress_sources_in(tx, {receipt["source_ref"]})
        redacted = k.plans.followup.history(plan)
        serialized = json.dumps(redacted, ensure_ascii=False)
        assert redacted["runs"][0]["redacted"] and "outcome" not in redacted["runs"][0]
        assert receipt["name"] not in serialized and "已核实周二关闭" not in serialized
