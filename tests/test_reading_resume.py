import json
from contextlib import closing
from datetime import timedelta

import pytest
from test_audio_reading import NOTICE, frames, hearing, utterance
from test_browser_workspace import chrome as chrome
from test_conversation_history import invoke
from test_idle_opportunities import configure, idle_input, wait
from test_model_gateway import ScriptedProvider, answer
from test_pdf_ocr import SCAN, recognizer
from test_pdf_reading import FIXTURES, read
from test_reading import last_tool, send
from test_reading_list import chosen, rest
from test_remote_jobs import serve_instance
from test_scheduler import setting

from mkbot.assets import ocr, speech
from mkbot.assets.reading import PAGE_CHARS
from mkbot.assets.reading_list import HEADER
from mkbot.plugins.contracts import ToolOutcomeUnknown, ToolResult
from mkbot.runtime.kernel import Kernel
from mkbot.runtime.planning import ManualPlan
from mkbot.runtime.recovery import WorkResolution


def field_guide(k, filename="草甸日程.pdf"):
    return k.assets.store(
        "@self", filename, (FIXTURES / "meadow-1.pdf").read_bytes(), personal_reading=True
    )


@pytest.mark.parametrize("use_receipt", [False, True], ids=["file", "passage"])
async def test_rest_after_pdf_cover_resumes_in_a_new_plan_after_restart(
    tmp_path, clock, use_receipt
):
    path = tmp_path / "library"
    peer = ScriptedProvider()
    with closing(Kernel(path, clock)) as k:
        configure(k, peer)
        clock.advance(seconds=86400)
        book = field_guide(k)
        chat = k.chat.create()["id"]
        tomorrow = clock.now() + timedelta(days=1, minutes=1)
        plan = k.plans.create(ManualPlan(goal="核查草甸日程", next_step="续读", due_at=tomorrow))

        async def leave_bookmark():
            cover = last_tool(peer)
            assert cover["data"]["pdf_page"]["number"] == 1
            return rest(clock, [cover["source_ref"] if use_receipt else book["id"]], sleep=True)

        peer.steps.extend([read(book), leave_bookmark])
        origin = (await k.scheduler.step())["activity_id"]
        (saved,) = chosen(k, origin)["reading_choice"]
        assert saved["resume"] == {"page": 2} and saved["status"] == "pending"
        assert "page two" in k.consolidation.source(saved["after_source"])["text"]
        assert k.lifecycle.state()["phase"] == "sleeping"
        send(k, chat, "醒后先打个招呼。")
    clock.advance(seconds=86400 + 60)
    with closing(Kernel(path, clock)) as k:
        k.models.register("primary", peer)

        async def chat_reply():
            assert book["name"] not in str(peer.requests[-1].messages)
            return answer("我醒了。")

        async def inspect_other_pages_first():
            first = next(m for m in peer.requests[-1].messages if m.content.startswith(HEADER))
            (pending,) = json.loads(first.content.removeprefix(HEADER))
            assert pending["asset_id"] == book["id"] and pending["resume"] == {"page": 2}
            assert "南草甸周二关闭" not in str(peer.requests[-1].messages)
            return read(book, page=4)

        async def follow_bookmark():
            assert last_tool(peer)["data"]["pdf_page"]["number"] == 4
            assert chosen(k, origin)["reading_choice"][0]["status"] == "pending"
            return read(book, **saved["resume"])

        async def finish_plan():
            assert last_tool(peer)["data"]["pdf_page"]["number"] == 2
            return invoke(
                "plans__progress",
                {"decision": "completed", "result": "已核对第二页", "progress": "已读"},
            )

        peer.steps.extend([chat_reply, inspect_other_pages_first, follow_bookmark, finish_plan])
        for _ in range(8):
            await k.scheduler.step()
            if k.plans.get(plan["id"])["status"] == "completed":
                break
            clock.advance(seconds=2)
        assert k.plans.get(plan["id"])["status"] == "completed"
        (done,) = chosen(k, origin)["reading_choice"]
        assert done["status"] == "opened"
        assert (
            k.consolidation.source(done["source_ref"])["result"]["data"]["pdf_page"]["number"] == 2
        )
        assert done["after_source"] == saved["after_source"]


async def test_bookmark_follows_the_chosen_passage_and_includes_a_mixed_pdf_scan(
    kernel, clock, monkeypatch
):
    k, peer = kernel, ScriptedProvider()
    configure(k, peer)
    setting(k, "execution", max_steps=60)
    clock.advance(seconds=86400)
    book, other = field_guide(k), field_guide(k)
    refs = []

    async def jump_to_appendix():
        receipt = last_tool(peer)
        refs.append(receipt["source_ref"])
        refs.append(receipt["data"]["next_offset"])
        return read(book, page=4)

    async def prefer_middle():
        assert last_tool(peer)["data"]["next_offset"] is None
        return rest(clock, [refs[0]])

    peer.steps.extend([read(book, page=2), jump_to_appendix, prefer_middle])
    origin = (await k.scheduler.step())["activity_id"]
    target = chosen(k, origin)["reading_choice"][0]["resume"]
    assert target == {"page": 2, "offset": refs[1]}
    clock.advance(seconds=7200)

    async def check_same_edition():
        assert last_tool(peer)["data"]["asset_id"] == other["id"]
        assert chosen(k, origin)["reading_choice"][0]["status"] == "pending"
        return read(book, page=2)

    async def continue_book():
        assert chosen(k, origin)["reading_choice"][0]["status"] == "pending"
        return read(book, **target)

    async def save_next_physical_page():
        chunk = last_tool(peer)
        assert "南草甸周二关闭" in chunk["data"]["text"]
        assert chosen(k, origin)["reading_choice"][0]["source_ref"] == chunk["source_ref"]
        return rest(clock, [chunk["source_ref"]])

    peer.steps.extend(
        [read(other, **target), check_same_edition, continue_book, save_next_physical_page]
    )
    middle = (await k.scheduler.step())["activity_id"]
    assert chosen(k, middle)["reading_choice"][0]["resume"] == {"page": 3}
    clock.advance(seconds=7200)
    monkeypatch.setattr(ocr, "recognize", lambda image: ("fixture", "zh", "扫描插页"))
    peer.steps.extend([read(book, page=3), rest(clock, [book["id"]])])
    scanned = (await k.scheduler.step())["activity_id"]
    source = k.consolidation.source(chosen(k, middle)["reading_choice"][0]["source_ref"])
    assert source["text"] == "扫描插页" and source["result"]["data"]["ocr"]["engine"] == "fixture"
    assert chosen(k, scanned)["reading_choice"][0]["resume"] == {"page": 4, "ocr": True}
    clock.advance(seconds=7200)
    peer.steps.extend([read(book, page=4), wait(clock, "已核对附录。")])
    await k.scheduler.step()
    last = k.consolidation.source(chosen(k, scanned)["reading_choice"][0]["source_ref"])
    assert last["result"]["data"]["pdf_page"]["number"] == 4 and "ocr" not in last["result"]["data"]


@pytest.mark.parametrize("medium", ["scan", "audio", "text"])
async def test_resume_coordinates_and_a_repeated_first_passage(kernel, clock, monkeypatch, medium):
    k, peer = kernel, ScriptedProvider()
    configure(k, peer)
    clock.advance(seconds=86400)
    if medium == "scan":
        recognizer(monkeypatch, "北" * PAGE_CHARS + "门", "东门")
        name, raw = "扫描日程.pdf", SCAN
        position, following = (
            {"ocr": True, "page": 1, "offset": PAGE_CHARS},
            {"ocr": True, "page": 2},
        )
    elif medium == "audio":
        raw = speech.wav_bytes(bytes(speech.WINDOW_MS * speech.BYTES_PER_MS) + frames(NOTICE))
        hearing(
            monkeypatch,
            lambda pcm: (
                [utterance("后来", 0, 1000)]
                if any(pcm)
                else [utterance("声" * PAGE_CHARS + "尾", 0, 1000)]
            ),
        )
        name = "虚构语音.wav"
        position, following = (
            {"audio_ms": 0, "offset": PAGE_CHARS},
            {"audio_ms": 20000, "offset": 0},
        )
    else:
        name, raw = "稿纸.txt", ("甲" * (PAGE_CHARS * 2) + "末").encode()
        position, following = {"offset": PAGE_CHARS}, {"offset": PAGE_CHARS * 2}
    book = k.assets.store("@self", name, raw, personal_reading=True)
    peer.steps.extend([read(book), rest(clock, [book["id"]])])
    origin = (await k.scheduler.step())["activity_id"]
    assert chosen(k, origin)["reading_choice"][0]["resume"] == position
    clock.advance(seconds=7200)

    async def use_verified_position():
        reminder = idle_input(peer.requests[-1].messages)["read_later"][0]
        assert reminder["resume"] == position
        assert chosen(k, origin)["reading_choice"][0]["status"] == "pending"
        return read(book, **position)

    peer.steps.extend([read(book, offset=0), use_verified_position, rest(clock, [book["id"]])])
    second = (await k.scheduler.step())["activity_id"]
    assert chosen(k, second)["reading_choice"][0]["resume"] == following


@pytest.mark.parametrize("forget", ["original", "passage"])
async def test_withdrawn_page_clears_wake_prompt_but_keeps_independent_plan(
    tmp_path, clock, forget
):
    path, peer = tmp_path / "forget", ScriptedProvider()
    with closing(Kernel(path, clock)) as k:
        configure(k, peer)
        clock.advance(seconds=86400)
        plan = k.plans.create(ManualPlan(goal="检查开放日", next_step="等原件"))
        book = field_guide(k)
        peer.steps.extend([read(book), rest(clock, [book["id"]], sleep=True)])
        origin = (await k.scheduler.step())["activity_id"]
        (entry,) = chosen(k, origin)["reading_choice"]
        source = book["source_ref"] if forget == "original" else entry["after_source"]
        wake = k.lifecycle.state()["wake_at"]
        with k.db.transaction() as tx:
            k.memory.suppress_sources_in(tx, {source})
        assert k.lifecycle.state()["phase"] == "sleeping" and k.lifecycle.state()["wake_at"] == wake
    with closing(Kernel(path, clock)) as k:
        k.models.register("primary", peer)
        clock.advance(seconds=86400)
        peer.steps.append(wait(clock, "再等等。"))
        for _ in range(4):
            if (await k.scheduler.step()).get("activity_id"):
                break
            clock.advance(seconds=1)
        assert not idle_input(peer.requests[-1].messages).get("read_later")
        assert entry["after_source"] not in str(peer.requests[-1].messages)
        assert chosen(k, origin)["reading_choice"] is None
        assert not k.db.rows("SELECT 1 FROM reading_list_positions")
        assert k.plans.get(plan["id"])["next_step"] == "等原件"


@pytest.mark.parametrize("confirm", [False, True])
async def test_pending_reread_is_only_consumed_by_a_verified_matching_result(
    kernel, clock, monkeypatch, confirm
):
    k, peer = kernel, ScriptedProvider()
    configure(k, peer)
    clock.advance(seconds=86400)
    book = field_guide(k)
    peer.steps.extend([read(book), rest(clock, [book["id"]])])
    origin = (await k.scheduler.step())["activity_id"]
    clock.advance(seconds=7200)
    original_finish, interrupted = k.plugins._finish, {}

    def interrupt(call_id, work_id, status, result, **options):
        interrupted.update(work=work_id, receipt=result)
        original_finish(call_id, work_id, "unknown", None)
        raise ToolOutcomeUnknown("取得第二页后中断")

    monkeypatch.setattr(k.plugins, "_finish", interrupt)
    peer.steps.append(read(book, page=2))
    await k.scheduler.step()
    assert chosen(k, origin)["reading_choice"][0]["status"] == "pending"
    with pytest.raises(ValueError):
        k.recovery.resolve(
            interrupted["work"],
            WorkResolution(
                outcome="succeeded",
                detail="核对原件",
                tool_result=ToolResult(data=interrupted["receipt"].data | {"start": 0}),
            ),
        )
    k.recovery.resolve(
        interrupted["work"],
        WorkResolution(
            outcome="succeeded" if confirm else "cancelled",
            detail="核对实际读取",
            tool_result=interrupted["receipt"] if confirm else None,
        ),
    )
    (entry,) = chosen(k, origin)["reading_choice"]
    assert entry["status"] == ("opened" if confirm else "pending")
    assert bool(entry["source_ref"]) == confirm


async def test_only_the_current_reading_or_a_shown_bookmark_can_set_the_position(kernel, clock):
    k, peer = kernel, ScriptedProvider()
    configure(k, peer)
    setting(k, "execution", max_steps=60)
    clock.advance(seconds=86400)
    book = field_guide(k)
    peer.steps.extend([read(book), wait(clock, "今天没有留下续读安排。")])
    earlier = (await k.scheduler.step())["activity_id"]
    guessed = chosen(k, earlier)["readings"][0]["source_ref"]
    clock.advance(seconds=7200)

    async def choose_end():
        assert not last_tool(peer)["ok"]
        return read(book, page=4)

    async def decline_eof():
        assert last_tool(peer)["data"]["pdf_page"]["number"] == 4
        return rest(clock, [book["id"]])

    async def read_cover():
        assert "末尾" in last_tool(peer)["error"]
        return read(book, page=1)

    async def duplicate():
        return rest(clock, [book["id"], last_tool(peer)["source_ref"]])

    async def correct():
        assert "同一份" in last_tool(peer)["error"]
        return rest(clock, [book["id"]])

    peer.steps.extend(
        [rest(clock, [guessed]), choose_end, decline_eof, read_cover, duplicate, correct]
    )
    selected = (await k.scheduler.step())["activity_id"]
    (first,) = chosen(k, selected)["reading_choice"]
    assert first["resume"] == {"page": 2} and first["after_source"] != guessed
    clock.advance(seconds=7200)
    peer.steps.append(rest(clock, [book["id"]]))
    repeated = (await k.scheduler.step())["activity_id"]
    assert chosen(k, repeated)["reading_choice"] == [first]


async def test_panel_shows_where_to_resume_and_opens_both_original_passages(
    tmp_path, clock, chrome
):
    from playwright.async_api import async_playwright, expect

    path, peer = tmp_path / "panel", ScriptedProvider()
    with closing(Kernel(path, clock)) as k:
        configure(k, peer)
        clock.advance(seconds=86400)
        book = field_guide(k)
        peer.steps.extend([read(book), rest(clock, [book["id"]])])
        origin = (await k.scheduler.step())["activity_id"]
        clock.advance(seconds=7200)
        peer.steps.extend([read(book, page=2), wait(clock, "稍后继续。")])
        after = (await k.scheduler.step())["activity_id"]
        setting(k, "scheduler", enabled=False)
    async with serve_instance(path, clock, 0) as (k, port), async_playwright() as play:
        browser = await play.chromium.launch(channel="chrome", headless=True, chromium_sandbox=True)
        try:
            page = await browser.new_page(locale="zh-CN")
            await page.goto(f"http://127.0.0.1:{port}/#scheduler")
            await page.locator("#token").fill("isolated-test-admin-token")
            await page.locator("#login-form button").click()
            row = page.locator(f'[data-idle-round="{origin}"]')
            later = page.locator(f'[data-idle-round="{after}"]')
            await row.locator("summary").click()
            await later.locator("summary").click()
            await expect(row).to_contain_text("第 2 页")
            await expect(row).to_contain_text("已续读")
            await expect(row).to_contain_text("本轮曾提示")
            await expect(row.locator("dt", has_text="实际阅读")).to_have_count(0)
            await expect(row.locator("dt", has_text="文件提示")).to_have_count(0)
            await expect(later).to_contain_text("本轮待读")
            await expect(later).to_contain_text("第 2 页")
            for width in (390, 1280):
                await page.set_viewport_size({"width": width, "height": 820})
                for label, sample in (("休息前原段", "page two"), ("续读原段", "Observation 01")):
                    link = row.get_by_role("button", name=f"{book['name']} · {label}", exact=True)
                    await link.click()
                    await expect(page.locator("#memory-source-text")).to_contain_text(sample)
                    await page.locator("#memory-source-close").click()
                    await expect(link).to_be_focused()
                assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        finally:
            await browser.close()
