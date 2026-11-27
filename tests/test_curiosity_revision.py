import json
from contextlib import closing
from datetime import timedelta
from uuid import uuid4

import pytest
from test_browser_workspace import chrome as chrome
from test_budget_renewal import grant
from test_conversation_history import invoke
from test_curiosity import actor, question, record_reply
from test_model_gateway import ScriptedProvider
from test_reading import last_tool
from test_remote_jobs import serve_instance
from test_scheduler import enable, setting

from mkbot.character.curiosity_contracts import CharacterQuestion
from mkbot.domain.errors import Conflict
from mkbot.memory.contracts import MemoryEdit
from mkbot.runtime.kernel import Kernel


def file(k, name, body):
    return k.assets.store("@self", name, body.encode(), personal_reading=True)


async def open_from_observation(k, clock, provider):
    enable(k, provider)
    setting(k, "execution", max_steps=60)
    setting(k, "scheduler", autonomous_enabled=True)
    original = file(k, "编目草稿.txt", "初步编目把试印归入青册，终校单明天归档。")
    due = (clock.now() + timedelta(days=2)).isoformat()

    async def open_question():
        return invoke(
            "curiosity__open",
            {
                "question": "试印最终收入哪一册？",
                "reason": "草稿还在等终校。",
                "next_step": "看次日的原始记录",
                "due_at": due,
                "source_refs": [last_tool(provider)["source_ref"]],
                "initial_perspective": "我暂时判断试印收入青册。",
            },
        )

    provider.steps.extend(
        [
            invoke("reader__read", {"asset_id": original["id"]}),
            open_question,
            invoke("life__wait_until", {"until": due, "reason": "等终校单。"}),
        ]
    )
    clock.advance(seconds=86400)
    step = await k.scheduler.step()
    assert step["result"]["status"] == "completed", step
    (item,) = k.curiosity.list()
    assert item["basis_kind"] == "observation" and item["plan"]["origin"] == "autonomous"
    (update,) = item["updates"]
    assert update["kind"] == "perspective" and update["memory"]["valid"]
    assert update["memory"]["evidence_refs"] == item["basis_refs"]
    return original, item, update["memory"]


def previous(provider):
    fragment = next(
        m.content
        for m in provider.requests[-1].messages
        if m.content.startswith("当前受众可用的兴趣与问题：\n")
    )
    return json.loads(fragment.split("\n", 1)[1])["items"][0]["previous_perspective"]


def queue_correction(provider, item, final, prior, *, withdraw=False):
    async def revise():
        seen = previous(provider)
        assert (
            seen["statement"] == prior["content"] and seen["source_refs"] == prior["evidence_refs"]
        )
        return record_reply(
            item,
            kind="unresolved" if withdraw else "finding",
            resolves_question=not withdraw,
            statement="撤回青册的判断，最终册别待定。" if withdraw else "终校确认收入橙册。",
            source_refs=[last_tool(provider)["source_ref"]],
            revises_perspective={"id": seen["id"], "revision": seen["revision"]},
        )

    provider.steps.extend([invoke("reader__read", {"asset_id": final["id"]}), revise])


@pytest.mark.parametrize("withdraw", [False, True])
async def test_self_opened_question_revises_only_its_own_opinion_after_restart(
    tmp_path, clock, withdraw
):
    path = tmp_path / "instance"
    provider = ScriptedProvider()
    with closing(Kernel(path, clock)) as k:
        original, item, prior = await open_from_observation(k, clock, provider)
        assert k.curiosity.context(actor(k, "private:unrelated")) is None
        assert not k.outbox.list()
    with closing(Kernel(path, clock)) as k:
        k.models.register("primary", provider)
        final = file(
            k,
            "终校单.txt",
            "草稿归册有误。最终册别待定。" if withdraw else "草稿归册有误。终校收入橙册。",
        )
        clock.advance(seconds=86400)

        queue_correction(provider, item, final, prior, withdraw=withdraw)
        step = await k.scheduler.step()
        assert step["result"]["status"] == "completed", (
            step,
            k.db.rows("SELECT tool,status,result FROM tool_calls"),
        )
        for _ in range(2):
            k.curiosity.reconcile()
        result = k.curiosity.get(item["id"])
        update, history = result["updates"]
        assert update["status"] == "applied" and update["revises_memory_id"] == prior["id"]
        (ref,) = update["observation_refs"]
        assert k.consolidation.source(ref)["reading"]["sha256"] == final["sha256"]
        assert history["change"] == ("withdrawn" if withdraw else "revised")
        assert history["memory"]["historical"] and not history["memory"]["valid"]
        assert history["memory"]["content"] == prior["content"]
        assert (
            k.consolidation.source(history["memory"]["evidence_refs"][0])["reading"]["sha256"]
            == original["sha256"]
        )
        old = k.memory.get(prior["id"])
        assert old["status"] == "superseded"
        recalled = [m["id"] for m in k.memory.search(audience="@self")]
        assert prior["id"] not in recalled
        assert update["previous_perspective"]["content"] == prior["content"]
        assert set(update["source_names"].values()) == {original["name"], final["name"]}
        if withdraw:
            assert (
                result["state"] == "paused"
                and result["resolution"] is None
                and old["superseded_by"] is None
            )
        else:
            assert result["state"] == "resolved" and result["resolution"]["evidence_refs"] == [ref]
            assert result["resolution"]["id"] == old["superseded_by"]
            assert old["superseded_by"] in recalled
        assert k.curiosity.context(actor(k, "private:unrelated")) is None
        assert not k.outbox.list()
        with k.db.transaction() as tx:
            k.memory.suppress_sources_in(tx, {original["source_ref"]})
        erased = k.curiosity.get(item["id"])
        assert erased["state"] == "invalidated"
        assert all(
            not u["observation_refs"] and not (u["memory"] or {}).get("evidence_refs")
            for u in erased["updates"]
        )
        assert "青册" not in str(erased["updates"])
        assert all(not u.get("source_names") for u in erased["updates"])


async def test_revision_requires_selected_own_version_and_a_distinct_original(kernel, clock):
    k, provider = kernel, ScriptedProvider()
    original, item, prior = await open_from_observation(k, clock, provider)
    clock.advance(seconds=86400)
    other = question(k, clock, due=False, question="另外一批试印归入哪一册？")
    actual = file(k, "另一个文件名.txt", "初步编目把试印归入青册，终校单明天归档。")
    assert actual["sha256"] == original["sha256"]
    target = {"id": prior["id"], "revision": prior["revision"]}
    seen_refs = []

    def attempt(**changes):
        async def action():
            if not seen_refs:
                seen_refs.append(last_tool(provider)["source_ref"])
            return record_reply(
                item, **({"revises_perspective": target, "source_refs": seen_refs} | changes)
            )

        return action

    provider.steps.extend(
        [
            invoke("reader__read", {"asset_id": actual["id"]}),
            attempt(revises_perspective=target | {"revision": 99}),
            attempt(question_id=other["id"]),
            attempt(),
            record_reply(
                item, kind="unresolved", resolves_question=False, statement="只读到同一份原件。"
            ),
        ]
    )
    step = await k.scheduler.step()
    assert step["result"]["status"] == "completed", step
    errors = [
        r["result"]
        for r in k.db.rows(
            "SELECT result FROM tool_calls WHERE tool='curiosity__record' AND status='failed'"
        )
    ]
    assert any("同一问题" in err for err in errors)
    assert any("当前正在探索" in err for err in errors)
    assert any("另一份原始资料" in err for err in errors)
    assert k.memory.get(prior["id"])["status"] == "active"
    assert k.db.rows("SELECT * FROM curiosity_revisions") == []


def test_opening_opinion_without_a_read_cannot_leave_a_question_or_memory(kernel):
    k = kernel
    with pytest.raises(Conflict, match="阅读原始资料"):
        k.curiosity.open(
            CharacterQuestion(
                question="在哪一册？",
                reason="想知道",
                next_step="核对",
                initial_perspective="猜是青册",
            ),
            activity_id=actor(k),
            key=str(uuid4()),
        )
    assert k.curiosity.list() == [] and k.db.rows("SELECT id FROM memories") == []


async def interim_perspective(k, clock, provider):
    enable(k, provider)
    item = question(k, clock)
    first = file(k, "第一次阅读.txt", "草稿暂列青册。")

    async def tentative():
        return record_reply(
            item,
            kind="perspective",
            statement="试印暂列青册。",
            resolves_question=False,
            next_step="读修订的原件。",
            due_at=(clock.now() + timedelta(days=1)).isoformat(),
            source_refs=[last_tool(provider)["source_ref"]],
        )

    provider.steps.extend([invoke("reader__read", {"asset_id": first["id"]}), tentative])
    assert (await k.scheduler.step())["result"]["status"] == "completed"
    item = k.curiosity.get(item["id"])
    prior = item["updates"][0]["memory"]
    assert prior["valid"] and item["state"] == "scheduled"
    return item, prior


@pytest.mark.parametrize("operator_edits", [False, True])
async def test_staged_revision_rechecks_an_interim_perspective_before_replacing_it(
    kernel, clock, operator_edits
):
    k, provider = kernel, ScriptedProvider()
    setting(k, "execution", max_steps=9)
    item, prior = await interim_perspective(k, clock, provider)
    final = file(k, "第二次阅读.txt", "终校确认收入橙册。")
    clock.advance(seconds=86400)
    queue_correction(provider, item, final, prior)
    second = await k.scheduler.step()
    assert second["result"]["status"] == "paused", second
    pending = k.curiosity.get(item["id"])["updates"][0]
    assert pending["status"] == "pending" and k.memory.get(prior["id"])["status"] == "active"
    assert k.memory.get(pending["memory_id"])["status"] == "pending"
    if operator_edits:
        updated = k.memory.revise(
            prior["id"],
            MemoryEdit(expected_revision=prior["revision"], content="管理员核过原册，另等勘误。"),
        )
        k.curiosity.reconcile()
        latest = k.curiosity.get(item["id"])["updates"][0]
        assert latest["status"] == "discarded" and latest["observation_refs"] == []
        assert k.memory.get(latest["memory_id"])["status"] == "superseded"
        assert (
            updated["status"] == "active"
            and k.memory.get(prior["id"])["content"] == updated["content"]
        )
    else:
        grant(k, second["activity_id"], steps=1)
        k.scheduler.resume(second["activity_id"])
        clock.advance(seconds=2)
        assert (await k.scheduler.step())["result"]["status"] == "completed"
        assert len(provider.requests) == 4
        assert k.curiosity.get(item["id"])["resolution"]["id"] == pending["memory_id"]
        assert k.memory.get(prior["id"])["superseded_by"] == pending["memory_id"]


async def test_correction_panel_compares_originals_and_returns_to_the_same_question(
    tmp_path, clock, chrome
):
    from playwright.async_api import async_playwright, expect

    path = tmp_path / "panel"
    provider = ScriptedProvider()
    with closing(Kernel(path, clock)) as k:
        _, item, prior = await open_from_observation(k, clock, provider)
        final = file(k, "终校单.txt", "草稿归册有误。终校收入橙册。")
        clock.advance(seconds=86400)
        queue_correction(provider, item, final, prior)
        assert (await k.scheduler.step())["result"]["status"] == "completed"
        setting(k, "scheduler", enabled=False)
    async with serve_instance(path, clock, 0) as (_, port), async_playwright() as play:
        browser = await play.chromium.launch(channel="chrome", headless=True, chromium_sandbox=True)
        try:
            page = await browser.new_page(locale="zh-CN")
            await page.goto(f"http://127.0.0.1:{port}/#curiosity")
            await page.locator("#token").fill("isolated-test-admin-token")
            await page.locator("#login-form button").click()
            card = page.locator(f'[data-question-card="{item["id"]}"]')
            change = card.locator("details.curiosity-correction")
            await expect(card).to_contain_text("终校确认收入橙册。")
            await expect(change.get_by_text(prior["content"])).not_to_be_visible()
            await change.get_by_text("为什么修正了观点").click()
            for width in (390, 1280):
                await page.set_viewport_size({"width": width, "height": 860})
                await expect(change.get_by_text(prior["content"])).to_be_visible()
                for name, phrase in (
                    ("编目草稿.txt", "初步编目把试印归入青册"),
                    ("终校单.txt", "终校收入橙册"),
                ):
                    button = change.get_by_role("button", name="查看原文 · " + name)
                    await button.click()
                    await expect(page.locator("#memory-source-text")).to_contain_text(phrase)
                    await page.locator("#memory-source-close").click()
                    await expect(button).to_be_focused()
                assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        finally:
            await browser.close()
