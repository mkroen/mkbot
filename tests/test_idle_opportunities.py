import json
from contextlib import closing
from datetime import timedelta

from test_browser_workspace import chrome as chrome
from test_conversation_history import invoke
from test_curiosity import actor, question, record_reply
from test_curiosity_revision import open_from_observation
from test_model_gateway import ScriptedProvider
from test_plugin_lifecycle import switch
from test_reading import last_tool
from test_remote_jobs import serve_instance
from test_scheduler import enable, setting

from mkbot.models.contracts import ProviderError
from mkbot.runtime.idle_opportunities import HEADER, QUESTIONS
from mkbot.runtime.kernel import Kernel


def shelf(k, name, body="此处是尚未打开的原文。"):
    return k.assets.store("@self", name, body.encode(), personal_reading=True)


def idle_input(messages):
    for m in messages:
        if m.role == "user" and m.content.startswith(HEADER):
            return json.loads(m.content.removeprefix(HEADER))
    return None


def configure(k, provider):
    enable(k, provider)
    setting(k, "diagnostics", enabled=False)
    setting(
        k, "scheduler", autonomous_enabled=True, idle_interval_seconds=60, idle_max_runs_per_day=5
    )


def wait(clock, reason):
    until = (clock.now() + timedelta(hours=2)).isoformat()
    return invoke("life__wait_until", {"until": until, "reason": reason})


async def test_shown_files_are_bounded_and_a_new_round_remembers_the_actual_choice(tmp_path, clock):
    path = tmp_path / "bot"
    k = Kernel(path, clock)
    try:
        peer = ScriptedProvider()
        configure(k, peer)
        files = [shelf(k, name) for name in ("甲.txt", "长" * 105 + ".txt", "丙.txt", "丁.txt")]
        other = k.assets.store(k.chat.create()["id"], "来信私件.txt", "私件原文".encode())
        clock.advance(seconds=86400)
        first = k.scheduler._start_idle()
        k.activities.claim(first)
        preview = idle_input(k.context.build(k.activities.get(first)))
        assert preview == {
            "previous_choice": None,
            "new_shelf_files": [{"asset_id": f["id"], "name": f["name"][:100]} for f in files[:3]],
        }
        assert k.idle_opportunities.list()["items"][0]["input_status"] == "not_called"
        assert not k.db.rows("SELECT * FROM idle_opportunity_inputs")
        # Use the dispatcher's normal recovery of a claimed activity after restart.
        k.close()
        k = Kernel(path, clock)
        k.models.register("primary", peer)
        peer.steps.append(wait(clock, "等校对完再看书架。"))
        first_run = await k.scheduler.step()
        assert first_run["activity_id"] == first and first_run["result"]["status"] == "completed"
        msgs = peer.requests[0].messages
        assert idle_input(msgs) == preview
        assert all(
            other["name"] not in m.content and "尚未打开的原文" not in m.content for m in msgs
        )
        (first_row,) = k.idle_opportunities.list()["items"]
        assert first_row["input_status"] == "confirmed" and not first_row["readings"]
        assert first_row["files"] == [f | {"via": "shelf"} for f in preview["new_shelf_files"]]
        assert first_row["choice"]["reason"] == "等校对完再看书架。"
        assert not k.db.rows("SELECT 1 FROM model_input_snapshots WHERE payload IS NOT NULL")
        fifth = shelf(k, "戊.txt")
        assert (await k.scheduler.step())["status"] == "waiting" and len(peer.requests) == 1
        k.close()
        k = Kernel(path, clock)
        k.models.register("primary", peer)
        clock.advance(seconds=7200)
        due = (clock.now() + timedelta(days=1)).isoformat()

        async def open_question():
            receipt = last_tool(peer)
            assert receipt["ok"] and receipt["data"]["text"] == "此处是尚未打开的原文。"
            return invoke(
                "curiosity__open",
                {
                    "question": "下一份交班记录会补哪些内容？",
                    "reason": "想把两份记录连起来。",
                    "next_step": "对照下一份记录",
                    "due_at": due,
                    "source_refs": [receipt["source_ref"]],
                },
            )

        peer.steps.extend(
            [
                invoke("reader__read", {"asset_id": files[-1]["id"]}),
                open_question,
                invoke(
                    "life__sleep",
                    {
                        "earliest_wake_at": due,
                        "latest_wake_at": due,
                        "reason": "等明天的交班记录。",
                    },
                ),
            ]
        )
        second_run = await k.scheduler.step()
        assert second_run["result"]["status"] == "completed", second_run
        second_input = idle_input(peer.requests[1].messages)
        assert second_input["previous_choice"] == first_row["choice"]
        assert [f["asset_id"] for f in second_input["new_shelf_files"]] == [
            files[-1]["id"],
            fifth["id"],
        ]
        page = k.idle_opportunities.list(limit=1)
        (second,) = page["items"]
        assert (
            second["choice"]["kind"] == "sleep" and second["previous_choice"] == first_row["choice"]
        )
        assert [f["name"] for f in second["readings"]] == ["丁.txt"]
        assert second["readings"][0]["source_ref"].startswith("tool:")
        (plan,) = second["plans"]
        assert plan["question"] and plan["action"] == "created" and k.curiosity.get(plan["id"])
        assert k.idle_opportunities.list(before=page["next_before"]) == {
            "items": [first_row],
            "next_before": None,
        }
        assert not k.outbox.list()
        with k.db.transaction() as tx:
            k.memory.suppress_sources_in(tx, {files[0]["source_ref"]})
        for entry in k.idle_opportunities.list()["items"]:
            assert entry["input_status"] == "redacted"
            assert all(
                not entry[x] for x in ("files", "readings", "plans", "choice", "previous_choice")
            )
        assert not k.db.rows("SELECT * FROM idle_input_files")
    finally:
        k.close()


async def test_dashboard_opens_originals_plans_and_returns_to_expanded_round(
    tmp_path, clock, chrome
):
    from playwright.async_api import async_playwright, expect

    path = tmp_path / "panel"
    with closing(Kernel(path, clock)) as k:
        shelf(k, "尚未打开的目录.txt")
        source, item, _ = await open_from_observation(k, clock, ScriptedProvider())
        (row,) = k.idle_opportunities.list()["items"]
        setting(k, "scheduler", enabled=False)
    async with serve_instance(path, clock, 0) as (k, port), async_playwright() as play:
        browser = await play.chromium.launch(channel="chrome", headless=True, chromium_sandbox=True)
        try:
            page = await browser.new_page(locale="zh-CN")
            url = f"http://127.0.0.1:{port}/"
            await page.goto(url + "#scheduler")
            await page.locator("#token").fill("isolated-test-admin-token")
            await page.locator("#login-form button").click()
            round_row = page.locator(f'[data-idle-round="{row["activity_id"]}"]')
            await round_row.locator("summary").click()
            await expect(round_row.get_by_role("button", name="尚未打开的目录.txt")).to_have_count(
                0
            )
            await expect(round_row).to_contain_text("尚未打开的目录.txt")
            for width in (390, 1280):
                await page.set_viewport_size({"width": width, "height": 860})
                button = round_row.get_by_role("button", name=source["name"])
                await button.click()
                await expect(page.locator("#memory-source-text")).to_contain_text("初步编目")
                await page.locator("#memory-source-close").click()
                await expect(button).to_be_focused()
                check = round_row.get_by_role("button", name="核对本轮执行")
                await check.click()
                await page.get_by_role("button", name="返回运行调度").click()
                await expect(check).to_be_focused()
                assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            await round_row.get_by_role("button", name=item["question"]).click()
            await expect(page.locator(f'[data-question-card="{item["id"]}"]')).to_be_focused()
            await page.goto(url + "#scheduler")
            await button.click()
            await expect(page.locator("#memory-source-text")).to_contain_text("初步编目")
            with k.db.transaction() as tx:
                k.memory.suppress_sources_in(tx, {source["source_ref"]})
            await expect(page.locator("#memory-source-dialog")).not_to_be_visible(timeout=12000)
            await expect(round_row).to_contain_text("本轮依据已清理")
        finally:
            await browser.close()


async def test_failed_call_does_not_consume_file_or_claim_it_was_shown(kernel, clock):
    k = kernel
    peer = ScriptedProvider(ProviderError("unavailable"))
    configure(k, peer)
    setting(k, "models", max_attempts=1)
    file = shelf(k, "待校手稿.txt")
    clock.advance(seconds=86400)
    await k.scheduler.step()
    (row,) = k.idle_opportunities.list()["items"]
    assert row["input_status"] == "unconfirmed" and row["files"] == []
    assert k.db.rows("SELECT asset_id FROM idle_input_files") == [{"asset_id": file["id"]}]
    assert not k.db.rows("SELECT * FROM model_input_snapshots WHERE payload IS NOT NULL")
    k.activities.transition(row["activity_id"], "cancelled")
    clock.advance(seconds=7200)
    peer.steps.append(wait(clock, "下次再翻。"))
    retry = await k.scheduler.step()
    assert retry["result"]["status"] == "completed", retry
    latest, failed = k.idle_opportunities.list()["items"]
    assert latest["files"] == [{"asset_id": file["id"], "name": file["name"], "via": "shelf"}]
    assert failed["input_status"] == "unconfirmed"


async def test_a_shelf_listing_alone_cannot_support_a_finding(kernel, clock):
    k = kernel
    document = shelf(k, "清点记录.txt", "箱号是 3946。")
    item = question(k, clock)
    peer = ScriptedProvider()
    enable(k, peer)

    async def from_listing():
        listed = last_tool(peer)["data"]["items"][0]
        assert listed["id"] == document["id"]
        return record_reply(item, statement="箱号是 1234。", source_refs=[listed["source_ref"]])

    async def read_original():
        result = last_tool(peer)
        assert not result["ok"] and "文件已经上架" in result["error"]
        return invoke("reader__read", {"asset_id": document["id"]})

    async def from_original():
        return record_reply(
            item, statement="箱号是 3946。", source_refs=[last_tool(peer)["source_ref"]]
        )

    peer.steps.extend([invoke("reader__list", {}), from_listing, read_original, from_original])
    result = await k.scheduler.step()
    assert result["result"]["status"] == "completed", result
    assert k.curiosity.get(item["id"])["resolution"]["content"] == "箱号是 3946。"


async def test_question_addition_is_shown_once_and_history_reuses_its_actual_input(kernel, clock):
    k = kernel
    peer = ScriptedProvider()
    configure(k, peer)
    original = shelf(k, "交班笺.txt")
    clock.advance(seconds=86400)
    due = (clock.now() + timedelta(days=1)).isoformat()

    async def open_question():
        return invoke(
            "curiosity__open",
            {
                "question": "接班人会更正哪一项？",
                "reason": "交班笺尚待确认。",
                "next_step": "核对签收单",
                "due_at": due,
                "source_refs": [last_tool(peer)["source_ref"]],
            },
        )

    async def verify_rebuild():
        (row,) = k.idle_opportunities.list()["items"]
        extra = shelf(k, "签收前便笺.txt")
        rebuilt = idle_input(k.context.build(k.activities.get(row["activity_id"])))
        assert [f["asset_id"] for f in rebuilt["new_shelf_files"]] == [original["id"]]
        assert extra["id"] != original["id"]
        return await open_question()

    peer.steps.extend(
        [
            invoke("reader__read", {"asset_id": original["id"]}),
            verify_rebuild,
            wait(clock, "过会再看。"),
        ]
    )
    assert (await k.scheduler.step())["result"]["status"] == "completed"
    addition = shelf(k, "正式签收单.txt")
    setting(k, "self_context", max_activities=0)
    clock.advance(seconds=7200)
    peer.steps.append(wait(clock, "等接班人。"))
    assert (await k.scheduler.step())["result"]["status"] == "completed"
    messages = peer.requests[-1].messages
    hints = next(
        json.loads(m.content.removeprefix(QUESTIONS))
        for m in messages
        if m.content.startswith(QUESTIONS)
    )["items"][0]["new_files_since_question"]
    assert [f["asset_id"] for f in hints] == [addition["id"]]
    context = idle_input(messages)
    assert context["previous_choice"] is None
    assert [f["name"] for f in context["new_shelf_files"]] == ["签收前便笺.txt"]
    latest = k.idle_opportunities.list()["items"][0]
    assert {f["name"]: f["via"] for f in latest["files"]} == {
        "签收前便笺.txt": "shelf",
        "正式签收单.txt": "question",
    }


def test_manual_and_chat_activities_cannot_receive_personal_opportunity(kernel, clock):
    shelf(kernel, "仅供自读.txt")
    for conversation in (None, kernel.chat.create()["id"]):
        activity = actor(kernel, conversation)
        messages = kernel.context.build(kernel.activities.get(activity))
        assert idle_input(messages) is None
        assert all("仅供自读.txt" not in m.content for m in messages)
        kernel.activities.transition(activity, "completed")
    configure(kernel, ScriptedProvider())
    switch(kernel, "reader", False)
    clock.advance(seconds=86400)
    idle = kernel.scheduler._start_idle()
    kernel.activities.claim(idle)
    assert idle_input(kernel.context.build(kernel.activities.get(idle)))["new_shelf_files"] == []
