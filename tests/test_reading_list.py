import json
from contextlib import closing
from datetime import timedelta

import pytest
from test_browser_workspace import chrome as chrome
from test_conversation_history import invoke
from test_idle_opportunities import configure, idle_input, shelf, wait
from test_model_gateway import ScriptedProvider, answer
from test_plugin_lifecycle import switch
from test_reading import last_tool, send
from test_remote_jobs import serve_instance
from test_scheduler import setting

from mkbot.assets.reading_list import HEADER
from mkbot.domain.models import SleepRequest
from mkbot.plugins.contracts import ToolOutcomeUnknown, ToolResult
from mkbot.runtime.kernel import Kernel
from mkbot.runtime.planning import ManualPlan
from mkbot.runtime.recovery import WorkResolution


def rest(clock, files, *, sleep=False):
    until = (clock.now() + timedelta(hours=2)).isoformat()
    return invoke(
        "life__sleep" if sleep else "life__wait_until",
        {
            "reason": "休息后再核对纸样。",
            "read_later": files,
            **({"earliest_wake_at": until, "latest_wake_at": until} if sleep else {"until": until}),
        },
    )


def configure_shelf(k, clock, provider):
    configure(k, provider)
    setting(k, "execution", max_steps=45)
    clock.advance(seconds=86400)
    return shelf(k, "岸灯纸样回执.txt", "原件记录为 100 克绢纹纸，批号 ZW-3817。")


def chosen(k, activity):
    return next(x for x in k.idle_opportunities.list()["items"] if x["activity_id"] == activity)


@pytest.mark.parametrize("sleep", [False, True], ids=["wait", "sleep"])
async def test_unopened_choice_survives_rest_and_restart_without_disclosing_file_content(
    tmp_path, clock, sleep
):
    peer = ScriptedProvider()
    path = tmp_path / "bot"
    with closing(Kernel(path, clock)) as k:
        paper = configure_shelf(k, clock, peer)
        peer.steps.append(rest(clock, [paper["id"]], sleep=sleep))
        start = (await k.scheduler.step())["activity_id"]
        assert chosen(k, start)["reading_choice"] == [
            {
                "asset_id": paper["id"],
                "name": paper["name"],
                "status": "pending",
                "source_ref": None,
            }
        ]
        assert k.lifecycle.state()["phase"] == ("sleeping" if sleep else "awake")
        assert "read_later" not in json.dumps(k.lifecycle.state().get("sleep_plan"))
        assert not k.db.rows("SELECT 1 FROM model_input_snapshots WHERE payload IS NOT NULL")
    clock.advance(seconds=7200)
    with closing(Kernel(path, clock)) as k:
        k.models.register("primary", peer)
        peer.steps.append(wait(clock, "先等工作室开门。"))
        result = await k.scheduler.step()
        if not result.get("activity_id"):
            clock.advance(seconds=60)
            result = await k.scheduler.step()
        second = result["activity_id"]
        args = idle_input(peer.requests[-1].messages)
        assert args["read_later"] == [
            {"asset_id": paper["id"], "name": paper["name"], "choice_id": start}
        ]
        assert not args["new_shelf_files"] and "ZW-3817" not in str(peer.requests[-1].messages)
        assert chosen(k, second)["reminded_files"][0]["asset_id"] == paper["id"]
        assert chosen(k, second)["reading_choice"] is None
        clock.advance(seconds=7200)
        peer.steps.extend(
            [invoke("reader__read", {"asset_id": paper["id"]}), wait(clock, "已核对。")]
        )
        await k.scheduler.step()
        (opened,) = chosen(k, start)["reading_choice"]
        assert opened["status"] == "opened"
        assert "ZW-3817" in k.consolidation.source(opened["source_ref"])["text"]
        clock.advance(seconds=7200)
        peer.steps.append(wait(clock, "等下一份样书。"))
        await k.scheduler.step()
        assert "read_later" not in idle_input(peer.requests[-1].messages)


async def test_only_files_actually_offered_or_looked_up_can_replace_the_list(kernel, clock):
    k, peer = kernel, ScriptedProvider()
    paper = configure_shelf(k, clock, peer)
    shelf(k, "第二份回执.txt")
    shelf(k, "第三份回执.txt")
    unlisted = shelf(k, "第四份回执.txt")
    private = k.assets.store(k.chat.create()["id"], "私人来信.txt", b"private")
    peer.steps.append(rest(clock, [paper["id"]]))
    origin = (await k.scheduler.step())["activity_id"]
    clock.advance(seconds=7200)
    # 当前只会提示三份新文件，最后一份须先从目录里找到。
    for name in ("第五份.txt", "第六份.txt", "第七份.txt"):
        tail = shelf(k, name)

    async def bad_duplicate():
        assert (
            last_tool(peer)["ok"] is False
            and chosen(k, origin)["reading_choice"][0]["status"] == "pending"
        )
        return rest(clock, [unlisted["id"], unlisted["id"]])

    async def not_shown():
        assert last_tool(peer)["ok"] is False
        return rest(clock, [tail["id"]])

    async def list_tail():
        assert last_tool(peer)["ok"] is False
        return invoke("reader__list", {"query": tail["name"]})

    async def choose_tail():
        assert last_tool(peer)["data"]["items"][0]["id"] == tail["id"]
        return rest(clock, [tail["id"]])

    peer.steps.extend(
        [rest(clock, [private["id"]]), bad_duplicate, not_shown, list_tail, choose_tail]
    )
    result = await k.scheduler.step()
    assert result["result"]["status"] == "completed", result
    assert chosen(k, result["activity_id"])["reading_choice"][0]["asset_id"] == tail["id"]
    assert chosen(k, origin)["reading_choice"][0]["status"] == "released"
    clock.advance(seconds=7200)
    peer.steps.append(rest(clock, []))
    clear = await k.scheduler.step()
    assert chosen(k, clear["activity_id"])["reading_choice"] == []
    with k.db.transaction() as tx:
        k.memory.suppress_sources_in(tx, {tail["source_ref"]})
    assert not k.db.rows(
        "SELECT 1 FROM reading_list_choices WHERE current=1 AND activity_id=?", (origin,)
    )
    clock.advance(seconds=7200)
    peer.steps.append(wait(clock, "待读已经放下。"))
    await k.scheduler.step()
    assert "read_later" not in idle_input(peer.requests[-1].messages)


async def test_arriving_chat_has_no_bookmark_and_due_plan_can_open_it_before_next_idle(
    kernel, clock
):
    k, peer = kernel, ScriptedProvider()
    paper = configure_shelf(k, clock, peer)
    chat = k.chat.create()["id"]
    peer.steps.append(rest(clock, [paper["id"]]))
    origin = (await k.scheduler.step())["activity_id"]
    send(k, chat, "现在能聊一句吗？")
    peer.steps.append(answer("可以。"))
    clock.advance(seconds=2)
    await k.scheduler.step()
    assert paper["name"] not in str(peer.requests[-1].messages)
    assert all(
        "read_later" not in t.parameters["properties"]
        for t in peer.requests[-1].tools
        if t.name in ("life__sleep", "life__wait_until")
    )
    plan = k.plans.create(
        ManualPlan(goal="核对纸样", next_step="打开原件", due_at=clock.now() + timedelta(minutes=2))
    )
    clock.advance(seconds=120)

    async def open_file():
        record = next(m for m in peer.requests[-1].messages if m.content.startswith(HEADER))
        assert json.loads(record.content[len(HEADER) :])[0]["asset_id"] == paper["id"]
        return invoke("reader__read", {"asset_id": paper["id"]})

    peer.steps.extend(
        [
            open_file,
            invoke(
                "plans__progress",
                {"decision": "completed", "progress": "已核", "result": "100 克绢纹纸"},
            ),
        ]
    )
    run = await k.scheduler.step()
    assert k.activities.get(run["activity_id"])["parent_id"] == plan["id"]
    assert chosen(k, origin)["reading_choice"][0]["status"] == "opened"
    assert k.db.rows(
        "SELECT 1 FROM reading_list_inputs i JOIN model_calls m ON m.id=i.call_id "
        "WHERE m.activity_id=?",
        (run["activity_id"],),
    )


async def test_withdrawn_source_and_disabled_reader_stop_reminders(kernel, clock):
    k, peer = kernel, ScriptedProvider()
    paper = configure_shelf(k, clock, peer)
    peer.steps.append(rest(clock, [paper["id"]]))
    origin = (await k.scheduler.step())["activity_id"]
    switch(k, "reader", False)
    clock.advance(seconds=7200)
    peer.steps.append(wait(clock, "先休息。"))
    await k.scheduler.step()
    assert "read_later" not in idle_input(peer.requests[-1].messages)
    switch(k, "reader", True)
    clock.advance(seconds=7200)
    peer.steps.append(wait(clock, "稍后读。"))
    await k.scheduler.step()
    assert idle_input(peer.requests[-1].messages)["read_later"][0]["name"] == paper["name"]
    with k.db.transaction() as tx:
        k.memory.suppress_sources_in(tx, {paper["source_ref"]})
    assert not k.db.rows("SELECT 1 FROM reading_list_inputs")
    assert chosen(k, origin)["input_status"] == "redacted"
    clock.advance(seconds=7200)
    peer.steps.append(wait(clock, "等下一份。"))
    await k.scheduler.step()
    assert paper["name"] not in str(peer.requests[-1].messages)
    assert paper["name"] not in json.dumps(k.idle_opportunities.list(), ensure_ascii=False)


@pytest.mark.parametrize("confirmed", [False, True], ids=["cancelled", "confirmed"])
async def test_unknown_read_waits_for_verified_original_before_releasing_reminder(
    kernel, clock, monkeypatch, confirmed
):
    k, peer = kernel, ScriptedProvider()
    paper = configure_shelf(k, clock, peer)
    peer.steps.append(rest(clock, [paper["id"]]))
    origin = (await k.scheduler.step())["activity_id"]
    clock.advance(seconds=7200)
    finish = k.plugins._finish
    interrupted = {}

    def interrupt_read(call_id, work_id, status, result, **options):
        tool = k.db.rows("SELECT tool FROM tool_calls WHERE id=?", (call_id,))[0]["tool"]
        if tool == "reader__read" and result.ok:
            interrupted.update(work=work_id, receipt=result)
            finish(call_id, work_id, "unknown", None)
            raise ToolOutcomeUnknown("读取回执尚未确认")
        return finish(call_id, work_id, status, result, **options)

    monkeypatch.setattr(k.plugins, "_finish", interrupt_read)
    peer.steps.extend(
        [
            invoke("reader__list", {"query": paper["name"]}),
            invoke("reader__read", {"asset_id": paper["id"]}),
        ]
    )
    await k.scheduler.step()
    assert chosen(k, origin)["reading_choice"][0]["status"] == "pending"
    if confirmed:
        with pytest.raises(ValueError):
            k.recovery.resolve(
                interrupted["work"],
                WorkResolution(
                    outcome="succeeded",
                    detail="对照原件时发现不符",
                    tool_result=ToolResult(
                        data=interrupted["receipt"].data | {"text": "另一份原文"}
                    ),
                ),
            )
        assert chosen(k, origin)["reading_choice"][0]["status"] == "pending"
    k.recovery.resolve(
        interrupted["work"],
        WorkResolution(
            outcome="succeeded" if confirmed else "cancelled",
            detail="已核对本次读取",
            tool_result=interrupted["receipt"] if confirmed else None,
        ),
    )
    entry = chosen(k, origin)["reading_choice"][0]
    assert entry["status"] == ("opened" if confirmed else "pending")
    if confirmed:
        with k.db.transaction() as tx:
            k.memory._source(tx, entry["source_ref"])
            k.memory.suppress_sources_in(tx, {entry["source_ref"]})
        entry = chosen(k, origin)["reading_choice"][0]
        assert entry["status"] == "opened" and entry["source_ref"] is None


async def test_restart_cannot_apply_a_reading_choice_from_an_expired_sleep(
    tmp_path, clock, monkeypatch
):
    peer = ScriptedProvider()
    path = tmp_path / "sleep"
    with closing(Kernel(path, clock)) as k:
        paper = configure_shelf(k, clock, peer)
        peer.steps.append(rest(clock, [paper["id"]]))
        origin = (await k.scheduler.step())["activity_id"]
        clock.advance(seconds=7200)
        later = shelf(k, "另一本纸样.txt")
        monkeypatch.setattr(k.scheduler, "finish", lambda activity_id: None)
        peer.steps.append(rest(clock, [later["id"]], sleep=True))
        expired = (await k.scheduler.step())["activity_id"]
        assert k.scheduler.decision(expired)["kind"] == "sleep"
        assert chosen(k, expired)["reading_choice"] is None
    with closing(Kernel(path, clock)) as k:
        clock.advance(seconds=7201)
        k.scheduler.finish(expired)
        assert k.lifecycle.state()["phase"] == "awake"
        assert chosen(k, expired)["reading_choice"] is None
        assert chosen(k, origin)["reading_choice"][0]["status"] == "pending"


async def test_forgetting_sleep_reason_preserves_wake_time_and_independent_operator_sleep(
    tmp_path, clock
):
    legacy = None
    path = tmp_path / "sleep-reason"
    peer = ScriptedProvider()
    reason = "醒后再看岸灯纸样，夹签是 C-691。"
    with closing(Kernel(path, clock)) as k:
        paper = configure_shelf(k, clock, peer)
        due = (clock.now() + timedelta(hours=2)).isoformat()
        peer.steps.append(
            invoke(
                "life__sleep",
                {
                    "reason": reason,
                    "read_later": [paper["id"]],
                    "earliest_wake_at": due,
                    "latest_wake_at": due,
                },
            )
        )
        await k.scheduler.step()
        assert k.lifecycle.state()["sleep_plan"]["reason"] == reason
        stored_wake = k.lifecycle.state()["wake_at"]
        if legacy:
            with k.db.transaction() as tx:
                tx.execute(
                    "UPDATE characters SET sleep_plan=json_set("
                    "json_remove(sleep_plan,'$.decision_activity_id'),'$.reason',?)",
                    (reason,),
                )
                tx.execute(
                    "UPDATE audit SET data=json_set(json_remove(data,'$.decision_activity_id'),"
                    "'$.reason',?) WHERE event_type IN ('sleep.requested','sleep.entered')",
                    (reason,),
                )
                tx.execute("PRAGMA user_version=53")
        if legacy == "forgotten":
            with k.db.transaction() as tx:
                k.memory.suppress_sources_in(tx, {paper["source_ref"]})
    with closing(Kernel(path, clock)) as k:
        if legacy != "forgotten":
            assert k.lifecycle.state()["sleep_plan"]["reason"] == reason
            assert any(
                e["data"].get("reason") == reason
                for e in k.audit(500)
                if e["event_type"] == "sleep.entered"
            )
            with k.db.transaction() as tx:
                k.memory.suppress_sources_in(tx, {paper["source_ref"]})
        current = k.lifecycle.state()
        assert current["phase"] == "sleeping" and current["wake_at"] == stored_wake
        assert current["sleep_plan"]["reason"] == "入睡依据已清理"
        assert reason not in str(k.db.rows("SELECT sleep_plan FROM characters"))
        assert reason not in str(
            k.db.rows(
                "SELECT data FROM audit WHERE event_type IN ('sleep.requested','sleep.entered')"
            )
        )
        k.lifecycle.wake()
        k.lifecycle.finish_waking()
        independent = SleepRequest(
            earliest_wake_at=due, latest_wake_at=due, reason="管理员临时安排"
        )
        k.lifecycle.request_sleep(independent)
        assert k.lifecycle.state()["sleep_plan"]["reason"] == independent.reason
        assert {
            e["data"]["reason"] for e in k.audit(500) if e["event_type"] == "sleep.requested"
        } == {"入睡依据已清理", independent.reason}


async def test_panel_links_a_later_read_to_the_original_wait_and_withdraws_it(
    tmp_path, clock, chrome
):
    from playwright.async_api import async_playwright, expect

    path = tmp_path / "panel"
    peer = ScriptedProvider()
    with closing(Kernel(path, clock)) as k:
        paper = configure_shelf(k, clock, peer)
        peer.steps.append(rest(clock, [paper["id"]]))
        origin = (await k.scheduler.step())["activity_id"]
        clock.advance(seconds=7200)
        peer.steps.extend(
            [invoke("reader__read", {"asset_id": paper["id"]}), wait(clock, "已核对。")]
        )
        reading = (await k.scheduler.step())["activity_id"]
        setting(k, "scheduler", enabled=False)
    async with serve_instance(path, clock, 0) as (k, port), async_playwright() as play:
        browser = await play.chromium.launch(channel="chrome", headless=True, chromium_sandbox=True)
        try:
            page = await browser.new_page(locale="zh-CN")
            await page.goto(f"http://127.0.0.1:{port}/#scheduler")
            await page.locator("#token").fill("isolated-test-admin-token")
            await page.locator("#login-form button").click()
            row = page.locator(f'[data-idle-round="{origin}"]')
            read = page.locator(f'[data-idle-round="{reading}"]')
            await row.locator("summary").click()
            await read.locator("summary").click()
            await expect(read).to_contain_text("本轮待读")
            await expect(row).to_contain_text("已打开")
            original = row.get_by_role("button", name=paper["name"])
            for width in (390, 1280):
                await page.set_viewport_size({"width": width, "height": 845})
                await original.click()
                await expect(page.locator("#memory-source-text")).to_contain_text("ZW-3817")
                await page.locator("#memory-source-close").click()
                await expect(original).to_be_focused()
                assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            await original.click()
            with k.db.transaction() as tx:
                k.memory.suppress_sources_in(tx, {paper["source_ref"]})
            await expect(page.locator("#memory-source-dialog")).not_to_be_visible(timeout=12000)
            await expect(row).to_contain_text("本轮依据已清理")
        finally:
            await browser.close()
