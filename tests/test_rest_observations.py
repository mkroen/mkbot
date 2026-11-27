import json
from contextlib import closing
from datetime import datetime

import pytest
from test_browser_workspace import chrome as chrome
from test_deferred_plans import pause_for_original
from test_idle_opportunities import idle_input, shelf, wait
from test_model_gateway import ScriptedProvider, answer
from test_pdf_reading import read
from test_personal_plans import schedule
from test_plan_observations import plan_input
from test_plans import progress
from test_reading import last_tool, send
from test_reading_list import chosen, rest
from test_remote_jobs import serve_instance
from test_scheduler import setting

from mkbot.runtime.kernel import Kernel
from mkbot.storage.database import SCHEMA_VERSION


async def step_activity(k, clock):
    for _ in range(5):
        event = await k.scheduler.step()
        if activity := event.get("activity_id"):
            assert event["result"]["status"] == "completed", event
            return activity
        due = k.scheduler.next_at()
        assert due, event
        clock.advance(seconds=max(2, (datetime.fromisoformat(due) - clock.now()).total_seconds()))
    pytest.fail("到期的活动没有执行")


async def read_then_rest(k, clock, peer, *, sleep=False, extra=()):
    plan, _ = await pause_for_original(k, clock, peer)
    receipt = shelf(k, "工作室回函.txt", "签字原件编号 H-23019，交接时已经核对。")
    clock.advance(seconds=7200)
    peer.steps.extend(
        [*(read(item) for item in extra), read(receipt), rest(clock, [], sleep=sleep)]
    )
    night = await step_activity(k, clock)
    ref = chosen(k, night)["readings"][-1]["source_ref"]
    assert not chosen(k, night)["schedules"] and k.plans.get(plan["id"]) == plan
    return plan, receipt, night, ref


@pytest.mark.parametrize("sleep", [False, True], ids=["wait", "sleep"])
async def test_existing_instance_recalls_a_verified_observation_and_cites_it_after_restart(
    tmp_path, clock, sleep
):
    path, peer = tmp_path / "night", ScriptedProvider()
    with closing(Kernel(path, clock)) as k:
        plan, book, night, ref = await read_then_rest(k, clock, peer, sleep=sleep)
        chat = k.chat.create()["id"]
        send(k, chat, "醒来后问声好。")
    clock.advance(seconds=7200)
    with closing(Kernel(path, clock)) as k:
        k.models.register("primary", peer)
        assert k.db.rows("PRAGMA user_version")[0]["user_version"] == SCHEMA_VERSION

        async def greet():
            text = str(peer.requests[-1].messages)
            assert not any(marker in text for marker in (book["name"], "H-23019", ref, night))
            return answer("早上好。")

        async def use_previous():
            data = idle_input(peer.requests[-1].messages)
            (previous,) = data["observations_before_rest"]
            assert data["previous_choice"]["activity_id"] == night
            assert previous["source_ref"] == ref and previous["read"]["asset_id"] == book["id"]
            assert previous["observation"]["text"] == "签字原件编号 H-23019，交接时已经核对。"
            return schedule(plan, resume_from=ref)

        async def confirm():
            choice = plan_input(peer, plan["id"])["scheduling_choice"]
            assert choice["resume_basis"]["source_ref"] == ref
            assert "H-23019" in choice["observation"]["text"]
            return progress(clock, "completed", evidence_refs=[ref])

        peer.steps.extend([greet, use_previous, confirm])
        assert k.activities.get(await step_activity(k, clock))["kind"] == "chat"
        morning = await step_activity(k, clock)
        clock.advance(seconds=60)
        plan_run = await step_activity(k, clock)
        assert k.plans.get(plan["id"])["status"] == "completed"
        row = chosen(k, morning)
        (reminder,) = row["observations_before_rest"]
        assert reminder == row["schedules"][0]["resume_basis"] and "observation" not in reminder
        assert row["schedules"][0]["basis_cited"] and not row["readings"]
        assert k.db.rows("SELECT tool FROM tool_calls WHERE activity_id=?", (plan_run,)) == [
            {"tool": "plans__progress"}
        ]
        with k.db.transaction() as tx:
            k.memory.suppress_sources_in(tx, {book["source_ref"]})
        assert chosen(k, morning)["input_status"] == "redacted"
        assert not k.db.rows("SELECT * FROM idle_input_observations")
        assert ref not in json.dumps(
            k.plans.followup.history(plan["id"])["runs"], ensure_ascii=False
        )


@pytest.mark.parametrize("fault", ["rest_work", "forgotten", "scope", "not_offered"])
async def test_sleeping_or_knowing_a_receipt_id_does_not_authorize_a_missing_observation(
    kernel, clock, fault
):
    k, peer = kernel, ScriptedProvider()
    extra = [shelf(k, f"其它原件{i}.txt", f"旧记录 {i}") for i in range(3)]
    plan, book, night, ref = await read_then_rest(k, clock, peer, extra=extra)
    if fault == "not_offered":
        ref = chosen(k, night)["readings"][0]["source_ref"]
    if fault == "forgotten":
        preview = k.reading.forget_preview(book["id"])
        assert k.reading.forget_personal(book["id"], preview["impact"])["forgotten"]
    with k.db.transaction() as tx:
        if fault == "rest_work":
            tx.execute(
                "UPDATE work SET status='failed' WHERE id=(SELECT work_id FROM tool_calls "
                "WHERE activity_id=? AND tool='life__wait_until')",
                (night,),
            )
        elif fault == "scope":
            tx.execute("UPDATE memory_sources SET use_scope='[]' WHERE id=?", (ref,))
    clock.advance(seconds=7200)

    async def guess():
        recent = idle_input(peer.requests[-1].messages).get("observations_before_rest", [])
        assert ref not in [item["source_ref"] for item in recent]
        if fault == "not_offered":
            assert len(recent) == 3 and recent[0]["name"] == book["name"]
        return schedule(plan, resume_from=ref)

    async def leave_it():
        assert not last_tool(peer)["ok"]
        return wait(clock, "仍缺可核对的回执。")

    peer.steps.extend([guess, leave_it])
    morning = await step_activity(k, clock)
    assert not chosen(k, morning)["schedules"] and k.plans.get(plan["id"])["status"] == "paused"
    clock.advance(seconds=7200)

    async def next_morning():
        assert "observations_before_rest" not in idle_input(peer.requests[-1].messages)
        return wait(clock, "继续等新材料。")

    peer.steps.append(next_morning)
    await step_activity(k, clock)


async def test_changed_receipt_precedes_old_observation_and_workbench_opens_each(
    tmp_path, clock, chrome
):
    peer = ScriptedProvider()
    with closing(Kernel(tmp_path, clock)) as k:
        plan, book, _, ref = await read_then_rest(k, clock, peer)
        correction = shelf(k, "更正签收联.txt", "H-23019 作废，签字图版改为 Q-882。")
        clock.advance(seconds=7200)

        async def compare():
            data = idle_input(peer.requests[-1].messages)
            assert data["observations_before_rest"][0]["source_ref"] == ref
            assert correction["id"] in [f["asset_id"] for f in data["new_shelf_files"]]
            return read(correction)

        async def use_correction():
            return schedule(plan, resume_from=last_tool(peer)["source_ref"])

        peer.steps.extend([compare, use_correction])
        morning = await step_activity(k, clock)
        (selection,) = chosen(k, morning)["schedules"]
        current = selection["resume_basis"]["source_ref"]
        assert current != ref
        peer.steps.append(
            progress(clock, "completed", result="归档 Q-882", evidence_refs=[current])
        )
        clock.advance(seconds=60)
        await step_activity(k, clock)
        assert ref not in [e["source_id"] for e in k.plans.get(plan["id"])["evidence"]]
        setting(k, "scheduler", enabled=False)
    from playwright.async_api import async_playwright, expect

    async with serve_instance(tmp_path, clock, 0) as (_, port), async_playwright() as play:
        browser = await play.chromium.launch(channel="chrome", headless=True, chromium_sandbox=True)
        try:
            page = await browser.new_page(locale="zh-CN")
            await page.goto(f"http://127.0.0.1:{port}/#scheduler")
            await page.locator("#token").fill("isolated-test-admin-token")
            await page.locator("#login-form button").click()
            row = page.locator(f'[data-idle-round="{morning}"]')
            await row.locator(":scope > summary").click()
            for width in (390, 1280):
                await page.set_viewport_size({"width": width, "height": 840})
                await expect(row).to_contain_text("休息前已核对")
                for item, text in [(book, "H-23019"), (correction, "Q-882")]:
                    link = row.get_by_role("button", name=item["name"], exact=True)
                    await link.click()
                    await expect(page.locator("#memory-source-text")).to_contain_text(text)
                    await page.locator("#memory-source-close").click()
                    await expect(link).to_be_focused()
                assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        finally:
            await browser.close()
