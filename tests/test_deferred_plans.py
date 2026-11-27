import json
from contextlib import closing
from datetime import timedelta

import pytest
from test_browser_workspace import chrome as chrome
from test_conversation_history import invoke
from test_idle_opportunities import configure, idle_input, shelf, wait
from test_model_gateway import ScriptedProvider, answer
from test_pdf_ocr import SCAN, recognizer
from test_pdf_reading import cite, read
from test_personal_plans import schedule
from test_reading import last_tool, send
from test_reading_resume import field_guide
from test_remote_jobs import serve_instance
from test_scheduler import setting

from mkbot.domain.models import StrictModel
from mkbot.plugins.contracts import Manifest, Plugin, Tool, ToolResult
from mkbot.runtime.kernel import Kernel
from mkbot.runtime.planning import PlanEdit


async def pause_for_original(
    k, clock, peer, *, next_step="核对补件里的图版编号", run_limit=5, cover=None, earlier_reads=()
):
    configure(k, peer)
    setting(k, "execution", max_steps=64)
    setting(k, "scheduler", max_runs_per_plan=run_limit)
    clock.advance(seconds=86400)
    cover = cover or shelf(k, "图版草稿.txt", "这张草稿没有签字，不能确定图版编号。")
    peer.steps.extend(
        [
            invoke(
                "plans__create",
                {
                    "goal": "核实图版编号",
                    "next_step": "先读草稿",
                    "completion_mode": "evidence",
                    "acceptance_criteria": "找到签字原件并保存编号",
                    "due_at": (clock.now() + timedelta(minutes=2)).isoformat(),
                },
            ),
            wait(clock, "等原计划到期。"),
        ]
    )
    assert (await k.scheduler.step())["result"]["status"] == "completed"
    clock.advance(seconds=120)

    async def defer():
        return invoke(
            "plans__progress",
            {
                "decision": "pause",
                "result": "缺签字原件",
                "progress": "已经核对草稿",
                "next_step": next_step,
                "evidence_refs": [last_tool(peer)["source_ref"]],
            },
        )

    peer.steps.extend(
        [*earlier_reads, invoke("reader__read", {"asset_id": cover["id"], "offset": 0}), defer]
    )
    assert (await k.scheduler.step())["result"]["status"] == "completed"
    (plan,) = k.plans.list()
    assert plan["status"] == "paused" and not plan["due_at"]
    return plan, cover


def current_option(peer, plan):
    return next(
        (
            row
            for row in idle_input(peer.requests[-1].messages).get("personal_plans", [])
            if row["id"] == plan["id"]
        ),
        None,
    )


async def resume(k, clock, peer, plan, original):
    async def read_new():
        assert current_option(peer, plan)["status"] == "self_paused"
        return invoke("reader__read", {"asset_id": original["id"]})

    async def choose():
        return schedule(
            plan,
            reason="签字补件提供了新编号。",
            resume_from=last_tool(peer)["source_ref"],
            **({} if plan["next_step"] else {"next_step": "读取签字补件并留存原文"}),
        )

    clock.advance(seconds=7200)
    before = len(peer.requests)
    peer.steps.extend([read_new, choose])
    activity = await k.scheduler.step()
    assert activity["result"]["status"] == "completed", activity
    assert len(peer.requests) == before + 2 and k.lifecycle.state()["phase"] == "awake"
    assert k.db.rows(
        "SELECT kind,status FROM activity_decisions WHERE activity_id=?", (activity["activity_id"],)
    ) == [{"kind": "personal_schedule", "status": "applied"}]
    return activity["activity_id"]


@pytest.mark.parametrize("next_step", ["核对签字件", ""])
async def test_reopen_original_on_new_evidence_and_verify_again_in_its_own_run(
    tmp_path, clock, next_step
):
    path, peer = tmp_path / "bot", ScriptedProvider()
    with closing(Kernel(path, clock)) as k:
        plan, _ = await pause_for_original(k, clock, peer, next_step=next_step)
        original = shelf(k, "签字补件.txt", "签字确认图版 7085。")
    with closing(Kernel(path, clock)) as k:
        k.models.register("primary", peer)
        await resume(k, clock, peer, plan, original)
        scheduled = k.plans.get(plan["id"])
        assert scheduled["status"] == "waiting" and scheduled["version"] == plan["version"] + 1
        for field in (
            "root_id",
            "progress",
            "last_result",
            "run_limit_base",
            "acceptance_criteria",
            "completion_mode",
            "terms_revision",
            "evidence",
        ):
            assert scheduled[field] == plan[field]
        (choice,) = k.idle_opportunities.list()["items"][0]["schedules"]
        basis = choice["resume_basis"]
        assert basis["read"] == {"asset_id": original["id"], "offset": 0}
        assert basis["name"] == original["name"]
    with closing(Kernel(path, clock)) as k:
        k.models.register("primary", peer)
        clock.advance(seconds=60)

        async def verify():
            message = next(
                m
                for m in peer.requests[-1].messages
                if m.content.startswith("当前受众可用的目标与进度资料")
            )
            (context,) = json.loads(message.content.split("\n", 1)[1])
            assert (
                context["id"] == plan["id"]
                and context["scheduling_choice"]["resume_basis"] == basis
            )
            return invoke("reader__read", basis["read"])

        async def finish():
            return invoke(
                "plans__progress",
                {
                    "decision": "completed",
                    "result": "核实了图版 7085。",
                    "progress": "已得签字原件。",
                    "evidence_refs": [last_tool(peer)["source_ref"]],
                },
            )

        peer.steps.extend([verify, finish])
        assert (await k.scheduler.step())["result"]["status"] == "completed"
        (done,) = k.plans.list()
        assert done["id"] == plan["id"] and done["status"] == "completed" and len(done["runs"]) == 2
        assert basis["source_ref"] not in {e["source_id"] for e in done["evidence"]}


@pytest.mark.parametrize("next_read", ["finish", "same", "unrelated"])
async def test_resumed_plan_can_recheck_its_cited_passage_once(tmp_path, clock, next_read):
    peer = ScriptedProvider()
    with closing(Kernel(tmp_path, clock)) as k:
        unrelated = shelf(k, "排字架.txt", "架号 3372。")
        other_read = invoke("reader__read", {"asset_id": unrelated["id"], "offset": 0})
        plan, cover = await pause_for_original(k, clock, peer, earlier_reads=[other_read])
        await resume(k, clock, peer, plan, shelf(k, "补件.txt", "签字复验单号 6293。"))
    with closing(Kernel(tmp_path, clock)) as k:
        k.models.register("primary", peer)
        clock.advance(seconds=60)
        original = {"asset_id": cover["id"], "offset": 0}

        async def after_recheck():
            assert last_tool(peer)["ok"] and last_tool(peer)["data"]["asset_id"] == cover["id"]
            if next_read != "finish":
                args = original if next_read == "same" else other_read.tool_calls[0].arguments
                return invoke("reader__read", args)
            return invoke(
                "plans__progress",
                {
                    "decision": "pause",
                    "result": "已复核草稿",
                    "progress": "仍缺实物编号",
                    "next_step": "等待实物编号",
                    "evidence_refs": [last_tool(peer)["source_ref"]],
                },
            )

        peer.steps.extend([invoke("reader__read", original), after_recheck])
        step = await k.scheduler.step()
        current = k.activities.get(step["activity_id"])
        assert current["root_id"] == plan["root_id"]
        assert k.db.rows(
            "SELECT 1 FROM run_progress WHERE root_id=? AND occurrences>=2", (current["root_id"],)
        )
        assert not k.db.rows("SELECT 1 FROM root_budget_changes")
        if next_read == "finish":
            assert step["result"]["status"] == "completed"
            assert k.plans.get(plan["id"])["status"] == "paused"
        else:
            assert step["result"]["reason"] == "重复执行相同操作且结果没有变化"
            assert k.db.rows(
                "SELECT status FROM scheduler_jobs WHERE activity_id=?", (current["id"],)
            ) == [{"status": "held"}]


async def test_catalog_stale_receipt_reread_and_unseen_source_cannot_resume(kernel, clock):
    k, peer = kernel, ScriptedProvider()
    plan, cover = await pause_for_original(k, clock, peer)
    old = plan["evidence"][0]["source_id"]
    clock.advance(seconds=7200)

    async def list_after_missing():
        assert not last_tool(peer)["ok"]
        return invoke("reader__list", {})

    async def use_list():
        assert last_tool(peer)["ok"]
        (listing,) = k.db.rows("SELECT id FROM tool_calls WHERE tool='reader__list'")
        return schedule(plan, resume_from="tool:" + listing["id"])

    async def old_source():
        assert not last_tool(peer)["ok"]
        return schedule(plan, resume_from=old)

    async def reread():
        assert not last_tool(peer)["ok"]
        return invoke("reader__read", {"asset_id": cover["id"], "offset": 0})

    async def same_material():
        assert last_tool(peer)["ok"]
        return schedule(plan, resume_from=last_tool(peer)["source_ref"])

    async def rest():
        assert not last_tool(peer)["ok"] and "暂停前" in last_tool(peer)["error"]
        return wait(clock, "仍缺签字件。")

    peer.steps.extend(
        [schedule(plan), list_after_missing, use_list, old_source, reread, same_material, rest]
    )
    assert (await k.scheduler.step())["result"]["status"] == "completed"
    assert not k.db.rows("SELECT * FROM personal_schedules")
    assert k.plans.get(plan["id"]) == plan


@pytest.mark.parametrize("scanned", [False, True], ids=["text-layer", "scan"])
async def test_new_passage_of_same_original_resumes_with_exact_citation(
    kernel, clock, monkeypatch, scanned
):
    k, peer = kernel, ScriptedProvider()
    if scanned:
        recognizer(monkeypatch, "旧草稿", "签字确认图版 7085")
        book = k.assets.store("@self", "图版扫描件.pdf", SCAN, personal_reading=True)
    else:
        book = field_guide(k)
    plan, _ = await pause_for_original(k, clock, peer, cover=book)
    clock.advance(seconds=7200)

    async def quote():
        text = last_tool(peer)["data"]["text"]
        return cite(last_tool(peer), text.strip()[:9])

    async def choose():
        assert last_tool(peer)["data"]["pdf_page"]["number"] == 2
        return schedule(plan, resume_from=last_tool(peer)["source_ref"], finish_idle=False)

    peer.steps.extend([read(book, page=2), quote, choose, wait(clock, "稍后核对。")])
    assert (await k.scheduler.step())["result"]["status"] == "completed"
    activity = k.idle_opportunities.list()["items"][0]
    assert activity["choice"]["kind"] == "wait"
    (choice,) = activity["schedules"]
    pointer = choice["resume_basis"]["read"]
    assert pointer["asset_id"] == book["id"] and pointer["page"] == 2
    assert bool(pointer.get("ocr")) == scanned


async def test_private_chat_receipt_cannot_be_used_to_resume_personal_work(kernel, clock):
    k, peer = kernel, ScriptedProvider()
    plan, _ = await pause_for_original(k, clock, peer)
    chat = k.chat.create()["id"]
    attached = k.assets.store(chat, "私聊签字件.txt", "仅限本会话 4016。".encode())
    send(k, chat, "请念一下文件的数字。", attached)
    captured = []

    async def chat_read():
        assert "self_paused" not in str(
            [m.content for m in peer.requests[-1].messages if m.role == "user"]
        )
        return read(attached)

    async def report():
        captured.append(last_tool(peer)["source_ref"])
        return answer("4016。")

    peer.steps.extend([chat_read, report])
    clock.advance(seconds=2)
    assert (await k.scheduler.step())["result"]["status"] == "completed"
    clock.advance(seconds=7200)

    async def choose():
        messages = peer.requests[-1].messages
        assert all(attached["name"] not in m.content and "4016" not in m.content for m in messages)
        return schedule(plan, resume_from=captured[0])

    async def rest():
        assert not last_tool(peer)["ok"]
        return wait(clock, "等个人书架的资料。")

    peer.steps.extend([choose, rest])
    assert (await k.scheduler.step())["result"]["status"] == "completed"
    assert k.plans.get(plan["id"]) == plan


@pytest.mark.parametrize("after_rest", [False, True], ids=["same-round", "next-morning"])
async def test_new_observation_from_an_installed_plugin_can_reopen_the_same_plan(
    kernel, clock, after_rest
):
    k, peer = kernel, ScriptedProvider()
    plan, _ = await pause_for_original(k, clock, peer)

    async def observe(_context, _arguments):
        return ToolResult(data={"number": "P-771", "recorded": True})

    k.plugins.register(
        Plugin(
            Manifest(id="proofdesk", name="图版核验", description="读取图版登记结果", version="1"),
            (Tool("observe", "读取登记结果", StrictModel, observe, evidence_kind="observation"),),
        )
    )
    clock.advance(seconds=7200)

    async def choose():
        if after_rest:
            (seen,) = idle_input(peer.requests[-1].messages)["observations_before_rest"]
            assert json.loads(seen["observation"]["text"])["number"] == "P-771"
        else:
            seen = last_tool(peer)
            assert seen["data"]["number"] == "P-771"
        return schedule(plan, reason="登记台返回签字件编号。", resume_from=seen["source_ref"])

    peer.steps.append(invoke("proofdesk__observe", {}))
    if after_rest:
        peer.steps.append(wait(clock, "等值班结束再安排核验。"))
        evening = (await k.scheduler.step())["activity_id"]
        clock.advance(seconds=7200)
    peer.steps.append(choose)
    assert (await k.scheduler.step())["result"]["status"] == "completed"
    (choice,) = k.idle_opportunities.list()["items"][0]["schedules"]
    basis = choice["resume_basis"]
    assert basis["name"] == "proofdesk__observe" and "read" not in basis
    assert k.consolidation.source(basis["source_ref"])["result"]["data"]["number"] == "P-771"
    assert k.plans.get(plan["id"])["evidence"] == plan["evidence"]
    clock.advance(seconds=60)

    async def confirm():
        message = next(
            m.content
            for m in peer.requests[-1].messages
            if m.content.startswith("当前受众可用的目标与进度资料")
        )
        (entry,) = json.loads(message.split("\n", 1)[1])
        sample = entry["scheduling_choice"]["observation"]
        assert sample["kind"] == "工具结果" and json.loads(sample["text"])["number"] == "P-771"
        return invoke(
            "plans__progress",
            {
                "decision": "completed",
                "progress": "图版已登记",
                "result": "登记台签字件 P-771",
                "evidence_refs": [basis["source_ref"]],
            },
        )

    peer.steps.append(confirm)
    assert (await k.scheduler.step())["result"]["status"] == "completed"
    saved = k.plans.get(plan["id"])
    assert saved["status"] == "completed" and any(
        e["source_id"] == basis["source_ref"] and e["valid"] for e in saved["evidence"]
    )
    if after_rest:
        with k.db.transaction() as tx:
            tx.execute(
                "UPDATE work SET status='unknown' WHERE id=(SELECT work_id FROM tool_calls "
                "WHERE activity_id=? AND tool='life__wait_until')",
                (evening,),
            )
        assert not any(
            e["valid"]
            for e in k.plans.get(plan["id"])["evidence"]
            if e["source_id"] == basis["source_ref"]
        )


async def test_manual_repause_after_model_input_wins_over_pending_resumption(kernel, clock):
    k, peer = kernel, ScriptedProvider()
    plan, _ = await pause_for_original(k, clock, peer)
    file = shelf(k, "签字回单.txt", "图版 5691。")
    clock.advance(seconds=7200)

    async def intervene():
        assert current_option(peer, plan)["status"] == "self_paused"
        ref = last_tool(peer)["source_ref"]
        k.plans.edit(
            plan["id"],
            PlanEdit(
                expected_version=plan["version"],
                goal=plan["goal"],
                next_step=plan["next_step"],
                progress=plan["progress"],
                status="paused",
            ),
        )
        return schedule(plan, resume_from=ref)

    peer.steps.extend([read(file), intervene, wait(clock, "沿用人工暂停。")])
    await k.scheduler.step()
    updated = k.plans.get(plan["id"])
    assert (updated["status"], updated["version"]) == ("paused", plan["version"] + 1)
    assert not k.db.rows("SELECT 1 FROM personal_schedules")


@pytest.mark.parametrize("hold", ["manual", "run-limit", "unknown", "failed-decision"])
async def test_administrative_or_unconfirmed_holds_stay_out_of_role_choices(kernel, clock, hold):
    k, peer = kernel, ScriptedProvider()
    plan, _ = await pause_for_original(k, clock, peer, run_limit=1 if hold == "run-limit" else 5)
    if hold == "manual":
        k.plans.edit(
            plan["id"],
            PlanEdit(
                expected_version=plan["version"],
                goal=plan["goal"],
                progress=plan["progress"],
                next_step=plan["next_step"],
                status="paused",
            ),
        )
    if hold == "unknown":
        with k.db.transaction() as tx:
            tx.execute(
                "UPDATE work SET status='unknown' WHERE id=(SELECT work_id FROM tool_calls "
                "WHERE tool='reader__read' AND activity_id=?)",
                (plan["runs"][0]["id"],),
            )
    if hold == "failed-decision":
        with k.db.transaction() as tx:
            tx.execute(
                "UPDATE activity_decisions SET status='invalidated' WHERE activity_id=?",
                (plan["runs"][0]["id"],),
            )
    shelf(k, "签字件.txt", "签字编号 1406。")
    clock.advance(seconds=7200)
    if hold == "unknown":
        with k.db.read() as tx:
            assert not k.plans.personal._resume_capacity_in(tx, plan["id"])
        assert not (await k.scheduler.step()).get("activity_id")
        assert k.plans.get(plan["id"])["status"] == "paused"
        return

    async def consider():
        assert current_option(peer, plan) is None
        return wait(clock, "按原安排。")

    peer.steps.append(consider)
    assert (await k.scheduler.step())["result"]["status"] == "completed"
    assert k.plans.get(plan["id"])["status"] == "paused"


async def test_withdraw_observation_removes_its_schedule_and_basis(kernel, clock):
    k, peer = kernel, ScriptedProvider()
    plan, _ = await pause_for_original(k, clock, peer)
    new = shelf(k, "仅此一份签字原件.txt", "图版 3187。")
    await resume(k, clock, peer, plan, new)
    with k.db.transaction() as tx:
        k.memory.suppress_sources_in(tx, {new["source_ref"]})
    assert not k.db.rows("SELECT * FROM personal_plan_resumptions")
    assert not k.db.rows("SELECT * FROM personal_schedules")
    assert new["name"] not in json.dumps(k.idle_opportunities.list(), ensure_ascii=False)
    clock.advance(seconds=60)
    k.plans.dispatch_due()
    assert len(k.plans.get(plan["id"])["runs"]) == 1


async def test_workbench_opens_the_reason_for_reopening_and_returns_to_it(tmp_path, clock, chrome):
    from playwright.async_api import async_playwright, expect

    path, peer = tmp_path / "panel", ScriptedProvider()
    with closing(Kernel(path, clock)) as k:
        plan, _ = await pause_for_original(k, clock, peer)
        original = shelf(k, "楸木图版签字页.txt", "保存签字单的编号 3089。")
        activity = await resume(k, clock, peer, plan, original)
        setting(k, "scheduler", enabled=False)
    async with serve_instance(path, clock, 0) as (_, port), async_playwright() as play:
        browser = await play.chromium.launch(channel="chrome", headless=True, chromium_sandbox=True)
        try:
            page = await browser.new_page(locale="zh-CN")
            await page.goto(f"http://127.0.0.1:{port}/#scheduler")
            await page.locator("#token").fill("isolated-test-admin-token")
            await page.locator("#login-form button").click()
            row = page.locator(f'[data-idle-round="{activity}"]')
            await expect(row.locator("summary")).to_contain_text("接回原计划")
            await row.locator("summary").click()
            await expect(row.locator("dt", has_text="接回依据")).to_have_count(1)
            original_link = row.get_by_role("button", name=original["name"], exact=True)
            for width in (390, 1280):
                await page.set_viewport_size({"width": width, "height": 830})
                await original_link.click()
                await expect(page.locator("#memory-source-text")).to_contain_text("3089")
                await page.locator("#memory-source-close").click()
                await expect(original_link).to_be_focused()
                assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        finally:
            await browser.close()
