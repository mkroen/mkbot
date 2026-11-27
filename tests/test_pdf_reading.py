import json
from contextlib import closing
from io import BytesIO
from pathlib import Path

import httpx
import pytest
from PIL import Image
from test_api import TOKEN
from test_conversation_history import invoke
from test_curiosity import actor, question, record_reply
from test_internal_chat import model
from test_model_gateway import ScriptedProvider, answer
from test_reading import confirmed, last_tool, send
from test_scheduler import enable

from mkbot.api.app import create_app
from mkbot.assets import ocr
from mkbot.domain.errors import NotFound
from mkbot.memory.contracts import MemoryProposal
from mkbot.plugins.contracts import ToolResult
from mkbot.runtime.kernel import Kernel
from mkbot.runtime.recovery import WorkResolution

FIXTURES = Path(__file__).parent / "fixtures" / "reading"
OLD = "南草甸周二关闭。"
NEW = "南草甸周六关闭。"


def read(asset, **where):
    return invoke("reader__read", {"asset_id": asset["id"], **where})


def cite(receipt, text):
    return invoke("reader__cite", {"source_ref": receipt["source_ref"], "quote": text})


def ask_for_second_page(provider, asset, text):
    async def tail():
        data = last_tool(provider)["data"]
        assert data["pdf_page"]["number"] == 2
        return read(asset, offset=data["next_offset"])

    async def quote():
        return cite(last_tool(provider), text)

    provider.steps.extend([read(asset, page=2), tail, quote, answer(text)])


async def test_chat_restarts_after_first_pdf_page_and_quotes_the_second(tmp_path, clock):
    path = tmp_path / "reader"
    with closing(Kernel(path, clock)) as k:
        chat = k.chat.create()["id"]
        asset = k.assets.store(chat, "草甸.PDF", (FIXTURES / "meadow-1.pdf").read_bytes())
        event = send(k, chat, "读这份日程，引用第二页的中文关闭通知。", asset)

        async def pause():
            first = last_tool(provider)["data"]
            assert first["pdf_page"] == {"number": 1, "count": 4, "start": 0}
            assert first["text"].endswith("Read the field schedule on page two.")
            k.scheduler.request_pause(confirmed(k)[0]["activity_id"])
            return read(asset)

        provider = ScriptedProvider(read(asset), pause)
        model(k, provider)
        turn = await k.scheduler.step()
        activity = turn["activity_id"]
        assert len(confirmed(k)) == 1 and not k.outbox.list()
        assert all(OLD not in m.content for m in provider.requests[0].messages)
        assert "reader__read" in {t.name for t in provider.requests[0].tools}

    with closing(Kernel(path, clock)) as k:

        async def more():
            page = last_tool(provider)["data"]
            assert page["pdf_page"]["number"] == 2 and OLD not in page["text"]
            return read(asset)

        async def quote():
            receipt = last_tool(provider)
            assert OLD in receipt["data"]["text"] and receipt["data"]["pdf_page"]["number"] == 2
            return cite(receipt, OLD)

        provider = ScriptedProvider(more, quote, answer(OLD))
        k.models.register("primary", provider)
        k.scheduler.resume(activity)
        clock.advance(seconds=2)
        result = await k.scheduler.step()
        assert result["activity_id"] == activity and result["result"]["status"] == "completed"
        k.chat.deliver()
        sources = k.chat.snapshot(chat)["messages"][-1]["reading_sources"]
        assert [s["page"] for s in sources] == [1, 2, 2, 2]
        assert [s["quoted"] for s in sources] == [False, False, False, True]
        assert sources[0]["end"] == sources[1]["start"] == sources[1]["page_start"]
        assert sources[1]["end"] == sources[2]["start"] and sources[-1]["page_start"] > 0
        original = k.consolidation.source(sources[-1]["source_ref"])
        assert original["text"] == OLD and original["reading"]["original_verified"]
        assert original["reading"]["sha256"] == asset["sha256"]
        assert original["result"]["data"]["origin_ref"] == "event:" + event
        assert len(k.db.rows("SELECT 1 FROM root_budgets")) == 1


async def test_same_named_editions_have_distinct_verified_original_pages_and_withdrawal(
    kernel, clock, tmp_path, monkeypatch
):
    k = kernel
    chat = k.chat.create()["id"]
    app = create_app(tmp_path / "unused", TOKEN, clock=clock)
    app.state.kernel = k
    transport = httpx.ASGITransport(app=app)
    refs, assets = [], []
    provider = ScriptedProvider()
    model(k, provider)
    async with httpx.AsyncClient(transport=transport, base_url="http://local.test") as client:
        client.headers["Authorization"] = "Bearer " + TOKEN
        for number, text in [(1, OLD), (2, NEW)]:
            asset = k.assets.store(
                chat, "草甸.pdf", (FIXTURES / f"meadow-{number}.pdf").read_bytes()
            )
            assets.append(asset)
            if number == 1:
                # a12 与更早的会话附件使用通用 MIME，更新后的阅读目录也要识别原记录。
                with k.db.transaction() as tx:
                    tx.execute(
                        "UPDATE assets SET mime='application/octet-stream' WHERE id=?",
                        (asset["id"],),
                    )
            send(k, chat, "请引用第二页末的关闭通知", asset)

            ask_for_second_page(provider, asset, text)
            turn = await k.scheduler.step()
            assert turn["result"]["status"] == "completed", turn
            k.chat.deliver()
            (quoted,) = [
                s for s in k.chat.snapshot(chat)["messages"][-1]["reading_sources"] if s["quoted"]
            ]
            refs.append(quoted["source_ref"])
            clock.advance(seconds=12)

        paths = [f"/api/reading/pdf-page/{ref}" for ref in refs]
        for index, color in enumerate([(36, 102, 80), (170, 92, 36)]):
            ref = refs[index]
            source = (await client.get("/api/memory-sources/" + ref)).json()
            assert source["text"] == [OLD, NEW][index] and source["reading"]["original_verified"]
            page = await client.get(paths[index])
            assert page.status_code == 200 and page.headers["content-type"] == "image/png"
            assert "no-store" in page.headers["cache-control"]
            with Image.open(BytesIO(page.content)) as image:
                assert max(image.size) == 1440 and image.getpixel((10, 10))[:3] == color
        assert (await client.get(paths[0], headers={"Authorization": ""})).status_code == 401
        assert not k.reading.catalog(actor(k, k.chat.create()["id"]), "", 0)["items"]
        assert len(k.models.calls()) == 8

        disk = k.assets.root / assets[0]["id"]
        old_bytes = disk.read_bytes()
        disk.write_bytes((FIXTURES / "meadow-2.pdf").read_bytes())
        historical = k.consolidation.source(refs[0])
        assert historical["text"] == OLD and not historical["reading"]["original_verified"]
        assert (await client.get(paths[0])).status_code == 409
        disk.write_bytes(old_bytes)
        memory = k.memory.propose(
            MemoryProposal(kind="fact", subjects=["草甸"], content=OLD, source_refs=[refs[0]]),
            operator=True,
        )
        render = k.assets.pdf.preview

        def forget_during_preview(raw, number):
            image = render(raw, number)
            k.memory.forget(memory["id"], memory["revision"])
            return image

        with monkeypatch.context() as patch:
            patch.setattr(k.assets.pdf, "preview", forget_during_preview)
            assert (await client.get(paths[0])).status_code == 404
        assert k.consolidation.source(refs[0]).get("redacted")
        assert (await client.get(paths[0])).status_code == 404


async def test_pdf_interest_resumes_its_original_activity_after_private_interrupt(tmp_path, clock):
    path = tmp_path / "curiosity"
    with closing(Kernel(path, clock)) as k:
        chat = k.chat.create()["id"]
        item = question(k, clock, question="草甸哪天关闭？", next_step="读自用日程的关闭通知")
        asset = k.assets.store(
            "@self", "自用日程", (FIXTURES / "meadow-1.pdf").read_bytes(), personal_reading=True
        )
        assert k.reading.personal(0)["items"][0]["reading_format"] == "pdf"

        async def interrupt():
            assert last_tool(provider)["data"]["pdf_page"]["number"] == 1
            send(k, chat, "现在方便吗？")
            return read(asset)

        provider = ScriptedProvider(read(asset), interrupt)
        enable(k, provider, debounce_seconds=0)
        first = await k.scheduler.step()
        activity = first["activity_id"]
        assert first["result"]["yielded"] == "new_messages" and len(confirmed(k)) == 1

    with closing(Kernel(path, clock)) as k:

        async def greet():
            assert "reader__read" not in {t.name for t in provider.requests[-1].tools}
            assert all(asset["id"] not in m.content for m in provider.requests[-1].messages)
            return answer("方便。")

        async def tail():
            assert last_tool(provider)["data"]["pdf_page"]["number"] == 2
            return read(asset)

        async def quote():
            return cite(last_tool(provider), OLD)

        async def record():
            receipt = last_tool(provider)
            assert receipt["data"]["text"] == OLD
            return record_reply(item, statement=OLD, source_refs=[receipt["source_ref"]])

        provider = ScriptedProvider(greet, tail, quote, record)
        k.models.register("primary", provider)
        clock.advance(seconds=1)
        assert (await k.scheduler.step())["activity_id"] != activity
        clock.advance(seconds=1)
        back = await k.scheduler.step()
        assert back["activity_id"] == activity and back["result"]["status"] == "completed", back
        saved = k.curiosity.get(item["id"])
        assert saved["state"] == "resolved"
        (cited,) = k.memory.get(saved["resolution"]["id"])["evidence_refs"]
        original = k.consolidation.source(cited)
        assert original["tool"] == "reader__cite" and original["text"] == OLD
        assert original["reading"]["pdf_page"]["number"] == 2


@pytest.mark.parametrize(
    ("file", "error"),
    [("locked.pdf", "需要密码"), (None, "无法解析")],
)
async def test_unreadable_pdf_has_reason_but_no_observation_or_self_import(kernel, file, error):
    k = kernel
    raw = (FIXTURES / file).read_bytes() if file else b"not a pdf"
    with pytest.raises(ValueError, match=error):
        k.assets.store("@self", "资料.pdf", raw, personal_reading=True)
    assert not k.reading.personal(0)["items"]
    chat = k.chat.create()["id"]
    asset = k.assets.store(chat, "资料.pdf", raw)
    send(k, chat, "查阅一下", asset)
    provider = ScriptedProvider(read(asset), answer("未取得可引用的正文。"))
    model(k, provider)
    turn = await k.scheduler.step()
    assert turn["result"]["status"] == "completed" and error in last_tool(provider)["error"]
    assert not last_tool(provider)["ok"] and not confirmed(k)
    k.chat.deliver()
    assert not k.chat.snapshot(chat)["messages"][-1].get("reading_sources")


async def test_pdf_page_jump_skips_image_only_page_and_never_advances_over_unread_text(
    kernel, monkeypatch
):
    k = kernel
    chat = k.chat.create()["id"]
    asset = k.assets.store(chat, "field.pdf", (FIXTURES / "meadow-1.pdf").read_bytes())
    send(k, chat, "从附录查起", asset)
    provider = ScriptedProvider(
        read(asset, page=4), invoke("reader__list", {}), answer("已查附录。")
    )
    model(k, provider)
    assert (await k.scheduler.step())["result"]["status"] == "completed"
    assert last_tool(provider)["data"]["items"][0]["position"] == 0
    activity = actor(k, chat)
    monkeypatch.setattr(ocr, "recognize", lambda data: ("fixture", "zh", ""))
    blank = k.reading.read(activity, asset["id"], None, 3)
    assert blank["text"] == "" and "没有识别到文字" in blank["notice"]
    assert blank["next_page"] == 4 and blank["end"] == blank["start"] == 0
    with pytest.raises(ValueError, match="页码超出"):
        k.reading.read(activity, asset["id"], None, 5)
    with pytest.raises(ValueError, match="不在指定"):
        k.reading.read(activity, asset["id"], 0, 4)
    tail = k.reading.read(activity, asset["id"], None, 2)
    tail = k.reading.read(activity, asset["id"], tail["next_offset"])
    appendix = k.reading.read(activity, asset["id"], tail["next_offset"])
    assert appendix["pdf_page"]["number"] == 4 and appendix["next_offset"] is None
    (call,) = confirmed(k)
    data = json.loads(call["result"])["data"]
    assert data["text"] == appendix["text"] and data["start"] == appendix["start"]
    other = actor(k, k.chat.create()["id"])
    with pytest.raises(NotFound):
        k.reading.read(other, asset["id"], None, 4)


async def test_recovery_checks_physical_pdf_page_before_confirming_observation(kernel):
    k = kernel
    chat = k.chat.create()["id"]
    asset = k.assets.store(chat, "日程.pdf", (FIXTURES / "meadow-1.pdf").read_bytes())
    send(k, chat, "请直接查看附录", asset)
    model(k, ScriptedProvider(read(asset, page=4), answer("已查阅。")))
    assert (await k.scheduler.step())["result"]["status"] == "completed"
    (call,) = confirmed(k)
    original = ToolResult.model_validate_json(call["result"])
    with k.db.transaction() as tx:
        tx.execute("UPDATE tool_calls SET status='unknown',result=NULL WHERE id=?", (call["id"],))
        tx.execute("UPDATE work SET status='unknown' WHERE id=?", (call["work_id"],))
    wrong = original.data | {"pdf_page": original.data["pdf_page"] | {"number": 1}}
    with pytest.raises(ValueError):
        k.recovery.resolve(
            call["work_id"],
            WorkResolution(
                outcome="succeeded", detail="核对页码", tool_result=ToolResult(data=wrong)
            ),
        )
    assert not confirmed(k)
    k.recovery.resolve(
        call["work_id"],
        WorkResolution(outcome="succeeded", detail="核对原页", tool_result=original),
    )
    assert k.consolidation.source("tool:" + call["id"])["reading"]["pdf_page"]["number"] == 4
