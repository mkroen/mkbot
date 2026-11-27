import json
from contextlib import closing
from datetime import timedelta

import pytest
from test_browser_workspace import chrome as chrome
from test_idle_opportunities import shelf
from test_model_gateway import ScriptedProvider
from test_pdf_reading import FIXTURES, read
from test_plans import progress
from test_reading import confirmed, last_tool
from test_remote_jobs import serve_instance
from test_scheduler import enable, setting

from mkbot.runtime.kernel import Kernel
from mkbot.runtime.planning import ManualPlan


async def stop_on_page(k, clock):
    peer = ScriptedProvider()
    enable(k, peer)
    setting(k, "execution", max_steps=24)
    plan = k.plans.create(
        ManualPlan(goal="核对公告的关闭日", next_step="查看原件", due_at=clock.now())
    )
    pdf = k.assets.store(
        "@self", "管理处公告.pdf", (FIXTURES / "meadow-1.pdf").read_bytes(), personal_reading=True
    )
    note = shelf(k, "入口记录.txt", "周五的入口已关闭。")
    later = shelf(k, "交班记录.txt", "交班待核。")
    batch = read(pdf, page=2)
    batch.tool_calls.extend([*read(pdf, page=2).tool_calls, *read(later).tool_calls])
    peer.steps.extend([read(note), batch])
    step = await k.scheduler.step()
    assert step["result"]["reason"] == "重复执行相同操作且结果没有变化"
    assert len(confirmed(k)) == 3
    return plan["id"], step["activity_id"], peer, note


@pytest.mark.parametrize("legacy", [False, True], ids=["new", "already-held"])
async def test_reading_stop_keeps_the_consumed_receipt_and_restores_only_pending_work(
    tmp_path, clock, legacy
):
    with closing(Kernel(tmp_path, clock)) as k:
        plan, actor, peer, _ = await stop_on_page(k, clock)
        if legacy:
            with k.db.transaction() as tx:
                tx.execute("DELETE FROM audit WHERE event_type='plan.reading_stopped'")
        before = confirmed(k)
        (run,) = k.plans.followup.history(plan)["runs"]
        stop = run["reading_stop"]
        assert stop["active"] and stop["remaining_tools"] == 1
        assert stop["position"] == {"kind": "tool", "round": 2, "index": 2}
        assert stop["source"]["source_id"] == "tool:" + before[2]["id"]
        assert stop["source"]["read"]["page"] == 2
        assert [r["source_id"] for r in stop["earlier"]] == ["tool:" + r["id"] for r in before[:2]]
        assert "outcome" not in run and not k.plans.get(plan)["evidence"]
        k.scheduler.resume(actor)
        assert not k.plans.followup.history(plan)["runs"][0]["reading_stop"]["active"]
    with closing(Kernel(tmp_path, clock)) as k:
        k.models.register("primary", peer)
        clock.advance(seconds=2)

        async def finish():
            receipts = [
                json.loads(m.content) for m in peer.requests[-1].messages if m.role == "tool"
            ]
            (annotated,) = [r for r in receipts if "reading_stop" in r]
            assert annotated["source_ref"] == stop["source"]["source_id"]
            assert [r["source_ref"] for r in annotated["reading_stop"]["earlier"]] == [
                s["source_id"] for s in stop["earlier"]
            ]
            assert receipts[-1]["data"]["name"] == "交班记录.txt"
            return progress(
                clock, "pause", result="仍缺复核", evidence_refs=[stop["earlier"][0]["source_id"]]
            )

        peer.steps.append(finish)
        continued = await k.scheduler.step()
        assert continued["activity_id"] == actor and continued["result"]["status"] == "completed"
        assert len(peer.requests) == 3 and len(confirmed(k)) == 4 and confirmed(k)[:3] == before
        (run,) = k.plans.followup.history(plan)["runs"]
        assert not run["reading_stop"]["active"] and "remaining_tools" not in run["reading_stop"]
        assert run["reading_stop"]["earlier"] == stop["earlier"] and run["plan_status"] == "paused"
        assert [e["name"] for e in run["outcome"]["evidence"]] == ["入口记录.txt"]
        assert len(k.db.rows("SELECT seq FROM audit WHERE event_type='plan.reading_stopped'")) == 1


@pytest.mark.parametrize("confirmed_stop", [True, False], ids=["confirmed", "unknown"])
async def test_only_the_immediate_next_plan_round_receives_the_verified_position(
    tmp_path, clock, confirmed_stop
):
    with closing(Kernel(tmp_path, clock)) as k:
        plan, actor, peer, _ = await stop_on_page(k, clock)
        original, _, stopped = confirmed(k)
        stop_ref = "tool:" + stopped["id"]
        correction = shelf(k, "管理处复验联.txt", "复验号 H-893，周二关闭。")
        withdrawn = shelf(k, "撤回的草稿.txt")
        with k.db.transaction() as tx:
            k.memory.suppress_sources_in(tx, {withdrawn["source_ref"]})
        k.scheduler.resume(actor)
        clock.advance(seconds=2)
        peer.steps.append(progress(clock, evidence_refs=["tool:" + original["id"]]))
        assert (await k.scheduler.step())["result"]["status"] == "completed"
        if not confirmed_stop:
            with k.db.transaction() as tx:
                tx.execute("UPDATE work SET status='unknown' WHERE id=?", (stopped["work_id"],))
    with closing(Kernel(tmp_path, clock)) as k:
        k.models.register("primary", peer)
        other = k.plans.create(
            ManualPlan(
                goal="核对另一处公告", next_step="下周整理", due_at=clock.now() + timedelta(days=7)
            )
        )["id"]
        clock.advance(seconds=60)
        if not confirmed_stop:
            attempts = len(peer.requests)
            assert (await k.scheduler.step())["status"] == "waiting"
            assert len(peer.requests) == attempts
            (run,) = k.plans.followup.history(plan)["runs"]
            assert "reading_stop" not in run
            return

        def inputs():
            message = next(
                m.content
                for m in peer.requests[-1].messages
                if m.content.startswith("当前受众可用的目标与进度资料")
            )
            return {p["id"]: p for p in json.loads(message.split("\n", 1)[1])}

        async def revisit():
            entries = inputs()
            assert "previous_reading_stop" not in entries[other]
            entry = entries[plan]
            assert [e["source_id"] for e in entry["evidence"]] == ["tool:" + original["id"]]
            previous = entry["previous_reading_stop"]
            assert previous["source_ref"] == stop_ref and previous["read"]["page"] == 2
            assert previous["name"] == "管理处公告.pdf" and "text" not in previous
            assert previous["new_unread_files"] == [
                {"asset_id": correction["id"], "name": correction["name"]}
            ]
            assert "H-893" not in str(entries) and withdrawn["name"] not in str(entries)
            return read(correction)

        async def compare():
            checked = last_tool(peer)
            assert "H-893" in checked["data"]["text"]
            return progress(
                clock,
                progress="已核过复验联",
                next_step="下次登记结论",
                evidence_refs=[checked["source_ref"]],
            )

        peer.steps.extend([revisit, compare])
        next_run = await k.scheduler.step()
        assert next_run["result"]["status"] == "completed" and next_run["activity_id"] != actor
        clock.advance(seconds=60)

        async def finish():
            assert all("previous_reading_stop" not in entry for entry in inputs().values())
            return progress(clock, "completed", result="已登记", progress="已结束")

        peer.steps.append(finish)
        assert (await k.scheduler.step())["result"]["status"] == "completed"
        assert k.plans.get(plan)["status"] == "completed"


async def test_unknown_receipts_and_forgotten_sources_do_not_appear_as_confirmed(kernel, clock):
    k = kernel
    plan, _, _, note = await stop_on_page(k, clock)
    prior, _, stopped = confirmed(k)
    for row in [prior, stopped]:
        with k.db.transaction() as tx:
            tx.execute("UPDATE work SET status='unknown' WHERE id=?", (row["work_id"],))
        ref = "tool:" + row["id"]
        assert k.consolidation.source(ref) == {"source_ref": ref, "redacted": True}
        run = k.plans.followup.history(plan)["runs"][0]
        if row == prior:
            assert [s["name"] for s in run["reading_stop"]["earlier"]] == ["管理处公告.pdf"]
        else:
            assert "reading_stop" not in run
    with k.db.transaction() as tx:
        tx.execute(
            "UPDATE work SET status='succeeded' WHERE id IN (?,?)",
            (prior["work_id"], stopped["work_id"]),
        )
        k.memory.suppress_sources_in(tx, {note["source_ref"]})
    history = k.plans.followup.history(plan)
    assert history["runs"][0]["redacted"] and "reading_stop" not in history["runs"][0]
    assert "入口记录" not in json.dumps(history, ensure_ascii=False)


@pytest.mark.parametrize("width", [390, 1280])
async def test_operator_opens_the_stopped_page_and_continues_from_the_same_history_row(
    tmp_path, clock, chrome, width
):
    from playwright.async_api import async_playwright, expect

    with closing(Kernel(tmp_path, clock)) as k:
        plan, actor, _, _ = await stop_on_page(k, clock)
        setting(k, "scheduler", enabled=False)
    async with serve_instance(tmp_path, clock, 0) as (k, port), async_playwright() as play:
        browser = await play.chromium.launch(channel="chrome", headless=True, chromium_sandbox=True)
        try:
            page = await browser.new_page(viewport={"width": width, "height": 840}, locale="zh-CN")
            await page.goto(f"http://127.0.0.1:{port}/#plans")
            await page.locator("#token").fill("isolated-test-admin-token")
            await page.locator("#login-form button").click()
            disclosure = page.locator(f'[data-plan-history="{plan}"]')
            heading = disclosure.locator("summary").first
            await expect(heading).to_contain_text("待核对")
            await heading.click()
            row = disclosure.locator(f'[data-plan-run="{actor}"]')
            await expect(row).to_contain_text("继续已选的 1 个工具步骤")
            source = row.locator(".plan-stop-detail > div").first.get_by_role("button")
            await expect(source).to_have_text("管理处公告.pdf · 第 2 页")
            await source.click()
            await expect(page.locator("#memory-source-text")).to_contain_text("Observation 01.")
            await page.locator("#memory-source-close").click()
            await expect(source).to_be_focused()
            if width == 390:
                assert (await source.bounding_box())["height"] >= 44
            await row.get_by_role("button", name="继续这一轮").click()
            await expect(row.get_by_role("button", name="查看本轮执行")).to_be_focused()
            await expect(heading).not_to_contain_text("待核对")
            await row.get_by_text("上次阅读停顿", exact=True).click()
            await expect(row.locator(".plan-stop-detail")).to_contain_text("入口记录.txt")
            assert [
                entry["status"] for entry in k.scheduler.jobs() if entry["activity_id"] == actor
            ] == ["ready"]
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        finally:
            await browser.close()
