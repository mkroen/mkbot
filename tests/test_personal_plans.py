import json
from contextlib import closing
from datetime import timedelta

import pytest
from test_browser_workspace import chrome as chrome
from test_conversation_history import invoke
from test_curiosity import actor
from test_idle_opportunities import configure, idle_input, shelf, wait
from test_model_gateway import ScriptedProvider, answer
from test_reading import last_tool
from test_remote_jobs import serve_instance
from test_scheduler import choice, setting

from mkbot.character.curiosity_contracts import CharacterQuestion
from mkbot.character.relationships import RelationshipEdit
from mkbot.domain.models import InboundEvent
from mkbot.runtime.inbox_handling import message_handling
from mkbot.runtime.kernel import Kernel
from mkbot.runtime.planning import ManualPlan, PlanEdit, PlanProposal


class EvaluationReceiver:
    def __init__(self):
        self.messages = []

    async def send(self, conversation_id, payload, action_key):
        self.messages.append((conversation_id, payload.get("text", ""), action_key))
        return {"ok": True, "action_key": action_key}


FIRST = "核对《回潮》的盒号"
OTHER = "核对《岸灯》的纸张"
WHY = "签收单到了，可以核对盒号。纸样回执还没到。"


async def create_pair(k, clock, peer):
    configure(k, peer)
    setting(k, "execution", max_steps=48)
    clock.advance(seconds=86400)
    for goal, step in ((FIRST, "阅读签收单核对盒号"), (OTHER, "对照纸样回执")):
        peer.steps.append(invoke("plans__create", {"goal": goal, "next_step": step}))
    peer.steps.append(wait(clock, "等工作室的新原件。"))
    setup = await k.scheduler.step()
    assert setup["result"]["status"] == "completed", setup
    plans = {p["goal"]: p for p in k.plans.list()}
    assert all(p["origin"] == "autonomous" and not p["due_at"] for p in plans.values())
    return plans[FIRST], plans[OTHER]


def schedule(plan, other=None, **changes):
    return invoke(
        "plans__schedule",
        {
            "plan_id": plan["id"],
            "expected_version": plan["version"],
            "reason": WHY,
            **({"compared_plan_id": other["id"]} if other else {}),
            **changes,
        },
    )


@pytest.mark.parametrize("direct", [False, True], ids=["familiar-group-comment", "direct-request"])
async def test_choose_existing_work_and_resume_after_group_message(tmp_path, clock, direct):
    path = tmp_path / "bot"
    peer = ScriptedProvider()
    with closing(Kernel(path, clock)) as k:
        first, other = await create_pair(k, clock, peer)
        book = shelf(k, "回潮签收单.txt", "正式盒号 7528。")
        k.relationships.edit(
            "studio/reed",
            RelationshipEdit(
                expected_version=0,
                familiarity=90,
                affinity=85,
                trust=75,
                reason="熟悉的交接伙伴",
                scope=["@self"],
            ),
        )
    clock.advance(seconds=7200)
    with closing(Kernel(path, clock)) as k:
        k.models.register("primary", peer)

        async def choose_existing():
            options = idle_input(peer.requests[-1].messages)["personal_plans"]
            assert {p["id"] for p in options} == {first["id"], other["id"]}
            return schedule(first, other)

        async def chosen():
            tool = last_tool(peer)
            assert tool["ok"] and tool["data"]["root_id"] == first["root_id"], tool
            return wait(clock, "安排好了，留出下一次工作时间。")

        peer.steps.extend([choose_existing, chosen])
        dispatch = await k.scheduler.step()
        assert dispatch["result"]["status"] == "completed", dispatch
        saved = k.idle_opportunities.list()["items"][0]
        (s,) = saved["schedules"]
        assert not s["run_id"] and (s["goal"], s["compared_goal"], s["reason"]) == (
            FIRST,
            OTHER,
            WHY,
        )
        assert not k.db.rows("SELECT 1 FROM model_input_snapshots WHERE payload IS NOT NULL")
        assert k.plans.get(other["id"]) == other
    with closing(Kernel(path, clock)) as k:
        k.models.register("primary", peer)
        clock.advance(seconds=60)
        inbox = []

        async def read():
            msgs = peer.requests[-1].messages
            data = next(
                json.loads(m.content.split("\n", 1)[1])
                for m in msgs
                if m.content.startswith("当前受众可用的目标与进度资料")
            )
            plan = next(p for p in data if p["id"] == first["id"])
            assert plan["scheduling_choice"]["reason"] == WHY
            return invoke("reader__read", {"asset_id": book["id"]})

        async def arrival():
            assert last_tool(peer)["data"]["text"] == "正式盒号 7528。"
            inbox.append(
                k.inbox.receive(
                    InboundEvent(
                        source="studio",
                        external_id="new",
                        conversation_kind="group",
                        conversation_id="club",
                        sender_id="reed",
                        directed=direct,
                        occurred_at=clock.now(),
                        text="请帮我确认下午两点是几点。" if direct else "雨停了，我出去散步。",
                    )
                )["id"]
            )
            clock.advance(seconds=5)
            return invoke(
                "plans__progress",
                {
                    "decision": "completed",
                    "progress": "签收单已核对。",
                    "result": "正式盒号 7528。",
                    "evidence_refs": [last_tool(peer)["source_ref"]],
                },
            )

        async def review():
            assert all(
                WHY not in m.content and OTHER not in m.content for m in peer.requests[-1].messages
            )
            return choice("reply", text="14:00") if direct else choice("no_reply")

        peer.steps.extend([read, arrival, review])
        work = await k.scheduler.step()
        assert work["result"]["status"] == ("paused" if direct else "completed"), work
        clock.advance(seconds=2)
        chat = await k.scheduler.step()
        assert k.activities.get(chat["activity_id"])["kind"] == "chat", chat
        if direct:
            clock.advance(seconds=2)
            resumed = await k.scheduler.step()
            assert (
                resumed["activity_id"] == work["activity_id"]
                and resumed["result"]["status"] == "completed"
            )
            receiver = EvaluationReceiver()
            await k.outbox.send(k.outbox.list()[0]["id"], receiver)
            assert receiver.messages[0][1] == "14:00"
        report = message_handling(k, inbox[0])
        assert bool(report["attention"]["interrupted"]) == direct
        assert len(k.plans.get(first["id"])["runs"]) == 1 and len(k.plans.list()) == 2
        assert len(k.db.rows("SELECT 1 FROM tool_calls WHERE tool='reader__read'")) == 1
        chosen_row = next(r for r in k.idle_opportunities.list()["items"] if r["schedules"])
        assert chosen_row["schedules"][0]["run_id"] == work["activity_id"]
        assert chosen_row["schedules"][0]["run_status"] == "completed"
        assert k.plans.get(other["id"]) == other
        clock.advance(seconds=7200)
        peer.steps.append(wait(clock, "纸样仍待签收。"))
        assert (await k.scheduler.step())["result"]["status"] == "completed"
        (remaining,) = idle_input(peer.requests[-1].messages)["personal_plans"]
        assert remaining["id"] == other["id"] and remaining["last_considered"]["reason"] == WHY
        with k.db.transaction() as tx:
            k.memory.suppress_sources_in(tx, {book["source_ref"]})
        assert not k.db.rows("SELECT * FROM personal_schedules")
        assert WHY not in json.dumps(k.idle_opportunities.list(), ensure_ascii=False)


async def test_only_admitted_current_options_can_change_and_comparison_is_atomic(kernel, clock):
    k, peer = kernel, ScriptedProvider()
    first, other = await create_pair(k, clock, peer)
    private = actor(k, k.chat.create()["id"])
    hidden = k.plans.create(
        PlanProposal(goal="私人未完的事", next_step="等回信"), activity_id=private, key="private"
    )
    assert "plans__schedule" not in k.plugins.offer(activity_id=private)["bindings"]
    k.activities.transition(private, "completed")
    manual = k.plans.create(ManualPlan(goal="管理者的指派", next_step="等待核对"))
    clock.advance(seconds=7200)

    async def hidden_option():
        options = idle_input(peer.requests[-1].messages)["personal_plans"]
        assert {p["id"] for p in options} == {first["id"], other["id"]}
        return schedule(hidden)

    async def wrong_audience():
        assert not last_tool(peer)["ok"]
        return schedule(first, manual)

    async def change_other():
        assert not last_tool(peer)["ok"] and k.plans.get(first["id"])["version"] == first["version"]
        k.plans.edit(
            other["id"],
            PlanEdit(expected_version=other["version"], goal=OTHER, next_step="另外等纸样"),
        )
        return schedule(first, other)

    peer.steps.extend([hidden_option, wrong_audience, change_other, answer("")])
    await k.scheduler.step()
    assert k.plans.get(first["id"])["due_at"] is None
    assert not k.db.rows("SELECT 1 FROM personal_schedules")
    assert k.plans.get(hidden["id"])["version"] == hidden["version"]


async def test_question_choice_preserves_question_workflow_and_existing_receipts(kernel, clock):
    k, peer = kernel, ScriptedProvider()
    first, _ = await create_pair(k, clock, peer)
    source = actor(k)
    question = k.curiosity.open(
        CharacterQuestion(
            question="色样来自哪个批次？", reason="想补齐藏品来历。", next_step="查印章批次"
        ),
        activity_id=source,
        key="question",
    )
    k.activities.transition(source, "completed")
    clock.advance(seconds=7200)

    async def checked():
        assert last_tool(peer)["ok"], last_tool(peer)
        return wait(clock, "先照安排核印章。")

    peer.steps.extend([schedule(question["plan"], first), checked])
    result = await k.scheduler.step()
    assert result["result"]["status"] == "completed", result
    q = k.curiosity.get(question["id"])
    assert q["state"] == "scheduled" and q["plan"]["root_id"] == question["plan"]["root_id"]
    assert k.plans.get(first["id"]) == first


async def test_soonest_time_uses_one_instant_even_when_clock_ticks(kernel, clock, monkeypatch):
    k, peer = kernel, ScriptedProvider()
    first, other = await create_pair(k, clock, peer)
    clock.advance(seconds=7200)
    now = clock.now

    def ticking():
        clock.advance(seconds=0.00001)
        return now()

    monkeypatch.setattr(clock, "now", ticking)

    async def confirm():
        receipt = last_tool(peer)
        assert receipt["ok"], receipt
        return wait(clock, "等这项安排执行。")

    peer.steps.extend([schedule(first, other), confirm])
    assert (await k.scheduler.step())["result"]["status"] == "completed"
    assert k.plans.get(first["id"])["due_at"]


async def test_rotation_eventually_shows_older_personal_work_within_context_limit(kernel, clock):
    k, peer = kernel, ScriptedProvider()
    configure(k, peer)
    things = set()
    for i in range(9):
        source = actor(k)
        p = k.plans.create(
            PlanProposal(goal=f"编目第{i + 1}册", next_step="核对版权页"),
            activity_id=source,
            key="add",
        )
        things.add(p["id"])
        k.activities.transition(source, "completed")
    clock.advance(seconds=86400)
    visible = set()
    for _ in range(3):
        peer.steps.append(wait(clock, "等到下一轮再选。"))
        assert (await k.scheduler.step())["result"]["status"] == "completed"
        options = idle_input(peer.requests[-1].messages)["personal_plans"]
        assert len(options) == 5
        visible.update(p["id"] for p in options)
        clock.advance(seconds=7200)
    assert visible == things


@pytest.mark.parametrize(
    "precedence", ["role", "priority", "deadline", "deadline-reversed", "new-version"]
)
async def test_equal_due_times_follow_role_choice_without_overriding_stronger_constraints(
    kernel, clock, precedence
):
    k, peer = kernel, ScriptedProvider()
    older, chosen = await create_pair(k, clock, peer)
    if precedence == "deadline-reversed":
        older, chosen = chosen, older
    clock.advance(seconds=7100)
    due = clock.now() + timedelta(minutes=6)

    def update(item, **changes):
        return k.plans.edit(
            item["id"],
            PlanEdit(
                expected_version=item["version"],
                goal=item["goal"],
                next_step=item["next_step"],
                progress=item["progress"],
                due_at=due,
                **changes,
            ),
        )

    fields = {"priority": 1} if precedence == "priority" else {}
    if precedence in ("deadline", "deadline-reversed"):
        fields["deadline_at"] = due + timedelta(minutes=1)
    older = update(older, **fields)
    clock.advance(seconds=100)
    peer.steps.extend([schedule(chosen, older, due_at=due.isoformat()), wait(clock, "按时开工。")])
    result = await k.scheduler.step()
    assert result["result"]["status"] == "completed" and k.plans.get(chosen["id"])["due_at"]
    if precedence == "new-version":
        update(older, completion_note="人工复核过顺序")
    clock.advance(seconds=260)
    peer.steps.append(
        invoke(
            "plans__progress", {"decision": "completed", "result": "核对完毕", "progress": "已核对"}
        )
    )
    run = await k.scheduler.step()
    parent = k.activities.get(run["activity_id"])["parent_id"]
    assert parent == (chosen if precedence == "role" else older)["id"]
    remaining = older if parent == chosen["id"] else chosen
    assert k.plans.get(remaining["id"])["runs"][0]["status"] == "queued"


async def test_admin_reschedule_drops_old_motivation_and_unknown_receipt_holds_original(
    kernel, clock
):
    k, peer = kernel, ScriptedProvider()
    plan, other = await create_pair(k, clock, peer)
    clock.advance(seconds=7200)
    peer.steps.extend([schedule(plan, other), wait(clock, "等下一轮。")])
    assert (await k.scheduler.step())["result"]["status"] == "completed"
    (saved,) = k.db.rows("SELECT * FROM personal_schedules")
    with k.db.transaction() as tx:
        tx.execute("UPDATE tool_calls SET status='unknown' WHERE id=?", (saved["tool_id"],))
    clock.advance(seconds=60)
    k.plans.dispatch_due()
    assert not k.plans.get(plan["id"])["runs"] and k.plans.get(plan["id"])["blockers"]
    with k.db.transaction() as tx:
        tx.execute("UPDATE tool_calls SET status='succeeded' WHERE id=?", (saved["tool_id"],))
    current = k.plans.get(plan["id"])
    new_due = clock.now() + timedelta(seconds=90)
    k.plans.edit(
        plan["id"],
        PlanEdit(
            expected_version=current["version"],
            goal="管理员重新安排的核对",
            next_step="核对另一份样册",
            due_at=new_due,
        ),
    )
    clock.advance(seconds=90)

    async def finish():
        messages = peer.requests[-1].messages
        data = next(
            json.loads(m.content.split("\n", 1)[1])
            for m in messages
            if m.content.startswith("当前受众可用的目标与进度资料")
        )
        selected = next(p for p in data if p["id"] == plan["id"])
        assert "scheduling_choice" not in selected
        return invoke(
            "plans__progress",
            {"decision": "completed", "result": "按新安排核对", "progress": "已核"},
        )

    peer.steps.append(finish)
    assert (await k.scheduler.step())["result"]["status"] == "completed"
    row = next(row for row in k.idle_opportunities.list()["items"] if row["schedules"])
    assert not row["schedules"][0]["run_id"] and row["schedules"][0]["goal"] == FIRST
    assert row["schedules"][0]["schedule_status"] == "superseded"


async def test_personal_choices_open_target_readonly_and_return_to_same_button(
    tmp_path, clock, chrome
):
    from playwright.async_api import async_playwright, expect

    path = tmp_path / "dashboard"
    with closing(Kernel(path, clock)) as k:
        peer = ScriptedProvider()
        first, other = await create_pair(k, clock, peer)
        clock.advance(seconds=7200)
        peer.steps.extend([schedule(first, other), wait(clock, "等开工。")])
        selection = await k.scheduler.step()
        clock.advance(seconds=60)
        peer.steps.append(
            invoke(
                "plans__progress",
                {"decision": "completed", "result": "档案已核实", "progress": "完成"},
            )
        )
        await k.scheduler.step()
        setting(k, "scheduler", enabled=False)
    async with serve_instance(path, clock, 0) as (_, port), async_playwright() as play:
        browser = await play.chromium.launch(channel="chrome", headless=True, chromium_sandbox=True)
        try:
            page = await browser.new_page(locale="zh-CN")
            await page.goto(f"http://127.0.0.1:{port}/#scheduler")
            await page.locator("#token").fill("isolated-test-admin-token")
            await page.locator("#login-form button").click()
            row = page.locator(f'[data-idle-round="{selection["activity_id"]}"]')
            await row.locator("summary").click()
            await expect(row).to_contain_text(WHY)
            for width in (390, 1280):
                await page.set_viewport_size({"width": width, "height": 845})
                for plan in (first, other):
                    button = row.get_by_role("button", name=plan["goal"], exact=True)
                    await button.click()
                    await expect(page.locator(f'[data-plan-card="{plan["id"]}"]')).to_be_focused()
                    await expect(page.locator("#plan-editor")).not_to_be_visible()
                    await page.get_by_role("button", name="返回这次自主活动").click()
                    await expect(button).to_be_focused()
                check = row.get_by_role("button", name="查看这次执行")
                await expect(row.locator(".idle-run-check")).to_contain_text("已完成")
                if width == 390:
                    assert (await check.bounding_box())["height"] >= 44
                await check.click()
                await page.get_by_role("button", name="返回运行调度").click()
                await expect(check).to_be_focused()
                assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        finally:
            await browser.close()
