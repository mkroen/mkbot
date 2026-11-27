import json
from contextlib import closing

import pytest
from test_browser_workspace import chrome as chrome
from test_idle_opportunities import idle_input, shelf
from test_model_gateway import ScriptedProvider
from test_pdf_reading import read
from test_personal_plans import create_pair, schedule
from test_plans import progress
from test_reading import last_tool
from test_remote_jobs import serve_instance
from test_scheduler import setting

from mkbot.assets.model_media import IMAGE_FORMAT
from mkbot.assets.reading import PASSAGE_FORMAT
from mkbot.domain.errors import Conflict
from mkbot.runtime.kernel import Kernel
from mkbot.runtime.plan_observations import excerpt
from mkbot.runtime.planning import ManualPlan
from mkbot.runtime.tool_history import EXCERPT_CHARS

WAITS = ("等 M-08 的归档签收单", "等 M-21 的最终纸样回执")
REPORTS = ("工单 M-08，正式归档盒 V-739。", "工单 M-21，留样联号 P-408。")


async def select_one(k, clock, peer, index=0, *, compare=True):
    plans = list(await create_pair(k, clock, peer))
    for i, plan in enumerate(plans):
        k.plans.schedule_next(plan["id"], plan["version"])
        clock.advance(seconds=2)
        peer.steps.append(progress(clock, "pause", next_step=WAITS[i], result="只查到登记页"))
        assert (await k.scheduler.step())["result"]["status"] == "completed"
        plans[i] = k.plans.get(plan["id"])
    chosen, other = plans[index], plans[1 - index]
    assert chosen["root_id"] == other["root_id"] and chosen["status"] == other["status"] == "paused"
    unrelated = shelf(k, "值班回函.txt", "值班单 Y-102。")
    document = shelf(k, "工作室回函.txt", REPORTS[index])
    clock.advance(seconds=7200)

    async def match():
        options = idle_input(peer.requests[-1].messages)["personal_plans"]
        assert {p["id"]: p["waiting_for"] for p in options} == {
            plan["id"]: waiting for plan, waiting in zip(plans, WAITS, strict=True)
        }
        return schedule(
            chosen,
            other if compare else None,
            reason="回函工单对应原计划。",
            resume_from=last_tool(peer)["source_ref"],
        )

    peer.steps.extend([read(unrelated), read(document), match])
    picked = await k.scheduler.step()
    assert picked["result"]["status"] == "completed"
    idle = picked["activity_id"]
    (entry,) = k.idle_opportunities.list()["items"][0]["schedules"]
    source = entry["resume_basis"]["source_ref"]
    return chosen, other, idle, document, source


def plan_input(peer, plan_id):
    message = next(
        m.content
        for m in peer.requests[-1].messages
        if m.content.startswith("当前受众可用的目标与进度资料")
    )
    return next(p for p in json.loads(message.split("\n", 1)[1]) if p["id"] == plan_id)


@pytest.mark.parametrize("index", [0, 1], ids=["box", "paper"])
async def test_same_named_arrival_can_be_cited_directly_only_by_the_chosen_plan(
    tmp_path, clock, index
):
    peer = ScriptedProvider()
    with closing(Kernel(tmp_path, clock)) as k:
        chosen, other, idle, document, source = await select_one(k, clock, peer, index)
        assert k.plans.get(chosen["id"])["evidence"] == []
    with closing(Kernel(tmp_path, clock)) as k:
        k.models.register("primary", peer)
        clock.advance(seconds=60)

        async def use_original():
            entry = plan_input(peer, chosen["id"])["scheduling_choice"]
            assert entry["observation"] == {
                "kind": "原文",
                "text": REPORTS[index],
                "truncated": False,
            }
            assert entry["resume_basis"]["source_ref"] == source
            assert "scheduling_choice" not in plan_input(peer, other["id"])
            return progress(clock, "continue", evidence_refs=[source])

        peer.steps.append(use_original)
        receiver = (await k.scheduler.step())["activity_id"]
        (saved,) = k.plans.get(chosen["id"])["evidence"]
        assert saved["valid"] and saved["source_id"] == source and saved["activity_id"] == idle
        assert saved["name"] == document["name"]
        assert [
            r["tool"]
            for r in k.db.rows("SELECT tool FROM tool_calls WHERE activity_id=?", (receiver,))
        ] == ["plans__progress"]
        (selected,) = next(
            r for r in k.idle_opportunities.list()["items"] if r["activity_id"] == idle
        )["schedules"]
        assert selected["basis_cited"] and "observation" not in selected
        # 同一个空闲轮次还读过另一份文件，两个计划都和本轮有同一根编号。
        with k.db.read() as tx:
            decoy = tx.execute(
                "SELECT id FROM tool_calls WHERE activity_id=? AND tool='reader__read' "
                "ORDER BY rowid LIMIT 1",
                (idle,),
            ).fetchone()[0]
            for wrong_plan, ref in [(chosen["id"], "tool:" + decoy), (other["id"], source)]:
                with pytest.raises(Conflict):
                    k.plans.followup.evidence_in(tx, wrong_plan, ref)
        clock.advance(seconds=60)
        peer.steps.append(
            progress(clock, "completed", result="用已登记的原回执结项", evidence_refs=[source])
        )
        assert (await k.scheduler.step())["result"]["status"] == "completed"
        assert (
            k.plans.get(chosen["id"])["status"] == "completed" and k.plans.get(other["id"]) == other
        )
        dependent = k.plans.create(
            ManualPlan(
                goal="登记前置核对结论",
                next_step="核对已正式引用的依据",
                completion_mode="evidence",
                acceptance_criteria="沿用可核对的前置结果",
                depends_on=[chosen["id"]],
                due_at=clock.now(),
            )
        )
        peer.steps.append(progress(clock, "completed", evidence_refs=[source]))
        clock.advance(seconds=2)
        assert (await k.scheduler.step())["result"]["status"] == "completed"
        assert k.plans.get(dependent["id"])["evidence"][0]["source_id"] == source


async def test_observing_an_arrival_without_citing_it_does_not_grant_it_to_later_rounds(
    kernel, clock
):
    k, peer = kernel, ScriptedProvider()
    chosen, _, idle, _, source = await select_one(k, clock, peer, compare=False)
    clock.advance(seconds=60)
    peer.steps.append(progress(clock, "continue", result="继续等独立的复核"))
    first = await k.scheduler.step()
    assert first["result"]["status"] == "completed" and not k.plans.get(chosen["id"])["evidence"]
    clock.advance(seconds=60)

    async def again():
        assert "scheduling_choice" not in plan_input(peer, chosen["id"])
        return progress(clock, "completed", evidence_refs=[source])

    async def wait_for_proof():
        assert not last_tool(peer)["ok"]
        return progress(clock, "pause", result="留待自己取得新依据")

    peer.steps.extend([again, wait_for_proof])
    assert (await k.scheduler.step())["result"]["status"] == "completed"
    assert k.plans.get(chosen["id"])["status"] == "paused"
    (selected,) = next(r for r in k.idle_opportunities.list()["items"] if r["activity_id"] == idle)[
        "schedules"
    ]
    assert "basis_cited" not in selected and not k.plans.get(chosen["id"])["evidence"]


@pytest.mark.parametrize("fault", ["source_work", "schedule_work", "forgotten"])
async def test_unverified_transfer_loses_the_original_and_the_citation(kernel, clock, fault):
    k, peer = kernel, ScriptedProvider()
    chosen, _, idle, document, source = await select_one(k, clock, peer)
    clock.advance(seconds=60)
    peer.steps.append(progress(clock, "completed", evidence_refs=[source]))
    assert (await k.scheduler.step())["result"]["status"] == "completed"
    with k.db.transaction() as tx:
        if fault == "forgotten":
            k.memory.suppress_sources_in(tx, {document["source_ref"]})
        else:
            tool = (
                source[5:]
                if fault == "source_work"
                else tx.execute(
                    "SELECT id FROM tool_calls WHERE activity_id=? AND tool='plans__schedule'",
                    (idle,),
                ).fetchone()[0]
            )
            tx.execute(
                "UPDATE work SET status='unknown' WHERE id="
                "(SELECT work_id FROM tool_calls WHERE id=?)",
                (tool,),
            )
    assert not any(e["valid"] for e in k.plans.get(chosen["id"])["evidence"])
    history = next(r for r in k.idle_opportunities.list()["items"] if r["activity_id"] == idle)
    if fault == "forgotten":
        assert document["name"] not in json.dumps(history, ensure_ascii=False)
    else:
        (entry,) = history["schedules"]
        assert entry["basis_unavailable"] and not entry["reason"]
        assert "basis_cited" not in entry and "resume_basis" not in entry


def test_excerpt_preserves_the_observation_kind_and_marks_omitted_text():
    text = "采样记录" * (EXCERPT_CHARS // 3 + 1)
    for tool, data, kind in [
        ("reader__read", {"format": IMAGE_FORMAT, "observation": text}, "视觉模型观察"),
        (
            "reader__read",
            {"format": PASSAGE_FORMAT, "text": text, "ocr": {"engine": "scan"}},
            "扫描页转写",
        ),
        (
            "reader__cite",
            {"format": PASSAGE_FORMAT, "text": text, "audio": {"start_ms": 1}},
            "录音转写",
        ),
        ("desk__observe", {"format": IMAGE_FORMAT, "text": text}, "工具结果"),
    ]:
        result = excerpt({"tool": tool, "result": json.dumps({"data": data})})
        assert (
            result["kind"] == kind and result["truncated"] and len(result["text"]) == EXCERPT_CHARS
        )


async def test_workbench_shows_which_original_was_used_and_what_the_other_plan_awaited(
    tmp_path, clock, chrome
):
    from playwright.async_api import async_playwright, expect

    peer = ScriptedProvider()
    with closing(Kernel(tmp_path, clock)) as k:
        _, other, idle, document, source = await select_one(k, clock, peer, compare=False)
        clock.advance(seconds=60)
        peer.steps.append(progress(clock, "completed", evidence_refs=[source]))
        assert (await k.scheduler.step())["result"]["status"] == "completed"
        setting(k, "scheduler", enabled=False)
    async with serve_instance(tmp_path, clock, 0) as (_, port), async_playwright() as play:
        browser = await play.chromium.launch(channel="chrome", headless=True, chromium_sandbox=True)
        try:
            page = await browser.new_page(locale="zh-CN")
            await page.goto(f"http://127.0.0.1:{port}/#scheduler")
            await page.locator("#token").fill("isolated-test-admin-token")
            await page.locator("#login-form button").click()
            row = page.locator(f'[data-idle-round="{idle}"]')
            await row.locator(":scope > summary").click()
            receipt = row.get_by_role("button", name=document["name"], exact=True)
            wait = row.locator(".idle-wait")
            for width in (390, 1280):
                await page.set_viewport_size({"width": width, "height": 840})
                await expect(row).to_contain_text("本轮决定已引用")
                await expect(row.get_by_role("button", name=other["goal"])).to_be_visible()
                await wait.locator("summary").click()
                await expect(wait.locator("p")).to_have_text(WAITS[1])
                await receipt.click()
                await expect(page.locator("#memory-source-text")).to_contain_text("V-739")
                await page.locator("#memory-source-close").click()
                await expect(receipt).to_be_focused()
                await expect(wait.locator("p")).to_be_visible()
                if width == 390:
                    assert (await wait.locator("summary").bounding_box())["height"] >= 44
                assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                await wait.locator("summary").click()
        finally:
            await browser.close()
