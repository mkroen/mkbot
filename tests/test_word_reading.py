from contextlib import closing
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

import httpx
import pytest
from pydantic import ValidationError
from test_api import TOKEN
from test_conversation_history import invoke
from test_curiosity import actor, question, record_reply
from test_internal_chat import model
from test_model_gateway import ScriptedProvider, answer
from test_reading import confirmed, last_tool, send
from test_scheduler import enable

from mkbot.api.app import create_app
from mkbot.assets.reading import PAGE_CHARS
from mkbot.assets.word import WordDocument
from mkbot.domain.errors import NotFound
from mkbot.memory.contracts import MemoryProposal
from mkbot.plugins.contracts import ToolResult
from mkbot.plugins.reader import ReadPassage
from mkbot.runtime.kernel import Kernel
from mkbot.runtime.recovery import WorkResolution

SAMPLES = Path(__file__).parent / "fixtures" / "reading"
CELL = {"table": 1, "row": 2, "column": 2}
W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def schedule(edition=2):
    return (SAMPLES / f"schedule-{edition}.docx").read_bytes()


def with_body(body, namespace=W):
    main = f'<w:document xmlns:w="{namespace}"><w:body>{body}</w:body></w:document>'
    buffer = BytesIO()
    with ZipFile(BytesIO(schedule())) as source, ZipFile(buffer, "w", ZIP_DEFLATED) as target:
        for item in source.namelist():
            data = main.encode() if item == "word/document.xml" else source.read(item)
            target.writestr(item, data)
    return buffer.getvalue()


def read(asset, **where):
    return invoke("reader__read", {"asset_id": asset["id"], **where})


def quote(provider, phrase):
    return invoke(
        "reader__cite", {"source_ref": last_tool(provider)["source_ref"], "quote": phrase}
    )


def test_word_grids_keep_merged_anchors_nested_order_and_empty_positions():
    doc = WordDocument(schedule())
    positions = {part.start for part in doc.parts}
    assert len(positions) == len(doc.parts)
    merged = doc.section(None, {"table": 1, "row": 3, "column": 1})
    assert merged.text == "南草甸" and merged.word_location["row"] == 2
    assert merged.word_location["last_row"] == 3
    horizontal = doc.section(None, {"table": 1, "row": 3, "column": 3})
    assert horizontal.text == "节假日另行通知。"
    assert (horizontal.word_location["column"], horizontal.word_location["last_column"]) == (2, 3)
    assert doc.section(None, CELL | {"paragraph": 2}).text == "雨天顺延巡检。"
    nested = doc.section(None, {"table": 2, "row": 1, "column": 2})
    last = doc.section(nested.start + len(nested.text))
    assert nested.text == "东门" and last.word_location["paragraph"] == 3
    assert last.text == "临时开放安排以场地公告为准。"
    assert doc.section(None, CELL).start != doc.section(None, CELL | {"row": 4}).start
    with pytest.raises(ValueError, match="段落或单元格"):
        doc.section(0, CELL)
    with pytest.raises(ValueError, match="段落或单元格"):
        doc.section(None, CELL | {"row": 90})
    for invalid in [{}, {"row": 1}, CELL | {"row": 0}]:
        with pytest.raises(ValidationError):
            ReadPassage(asset_id="a", word=invalid)


def test_word_visible_body_preserves_strict_namespace_wrappers_and_grid_before():
    doc = WordDocument(
        with_body(
            "<w:p/><w:sdt><w:sdtContent><w:p><w:r><w:t>甲</w:t><w:tab/></w:r>"
            "<w:hyperlink><w:r><w:t>乙</w:t></w:r></w:hyperlink><w:ins><w:r><w:br/>"
            "<w:t>丙</w:t></w:r></w:ins><w:del><w:r><w:t>旧句</w:t></w:r></w:del>"
            "<w:r><w:rPr><w:vanish/></w:rPr><w:t>隐藏</w:t></w:r><w:r><w:instrText>域指令"
            "</w:instrText></w:r></w:p></w:sdtContent></w:sdt><w:tbl><w:tr><w:trPr>"
            '<w:gridBefore w:val="2"/></w:trPr><w:tc><w:tcPr><w:hMerge w:val="restart"/>'
            "</w:tcPr><w:p><w:r><w:t>场地</w:t></w:r></w:p></w:tc><w:tc><w:tcPr>"
            "<w:hMerge/></w:tcPr><w:p/></w:tc></w:tr></w:tbl>",
            "http://purl.oclc.org/ooxml/wordprocessingml/main",
        )
    )
    assert doc.section(0).text == "甲\t乙\n丙"
    assert doc.section(0).word_location == {"paragraph": 2, "start": 0}
    assert doc.section(5).word_location["column"] == 3
    assert doc.section(None, {"table": 1, "row": 1, "column": 4}).text == "场地"
    with pytest.raises(ValueError):
        doc.section(None, {"table": 1, "row": 1, "column": 1})


async def test_same_named_word_editions_open_at_the_verified_cell_and_honor_forgetting(
    kernel, clock, tmp_path, monkeypatch
):
    k = kernel
    chat = k.chat.create()["id"]
    app = create_app(tmp_path / "unused", TOKEN, clock=clock)
    app.state.kernel = k
    provider = ScriptedProvider()
    model(k, provider)
    refs, assets = [], []
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://local"
    ) as c:
        for i, day in enumerate(["每周二", "每周六"], 1):
            asset = k.assets.store(chat, "场地日程.DOCX", schedule(i))
            if i == 1:
                with k.db.transaction() as tx:
                    tx.execute(
                        "UPDATE assets SET mime='application/octet-stream' WHERE id=?",
                        (asset["id"],),
                    )
            assets.append(asset)
            send(k, chat, "查南草甸所在行的关闭日，引用原句。", asset)

            async def cite_day(day=day):
                assert last_tool(provider)["data"]["word_location"]["row"] == 2
                return quote(provider, day)

            provider.steps.extend([read(asset, word=CELL), cite_day, answer(day)])
            assert (await k.scheduler.step())["result"]["status"] == "completed"
            assert day not in "".join(
                m.content for m in provider.requests[-3].messages if m.role == "user"
            )
            k.chat.deliver()
            items = k.chat.snapshot(chat)["messages"][-1]["reading_sources"]
            (citation,) = [s for s in items if s["quoted"]]
            assert citation["word_location"]["column"] == 2
            refs.append(citation["source_ref"])
            url = "/api/reading/word-context/" + refs[-1]
            assert (await c.get(url)).status_code == 401
            context = await c.get(url, headers={"Authorization": "Bearer " + TOKEN})
            assert "no-store" in context.headers["cache-control"]
            assert context.json() == {
                "before": "本学期",
                "quote": day,
                "after": "关闭。",
                "row_first": "南草甸",
                "column_first": "关闭日",
            }
            assert k.reading.catalog(actor(k, chat), "", 0)["items"][0]["position"] == 0
            clock.advance(seconds=12)
        assert refs[0] != refs[1]
        assert k.consolidation.source(refs[0])["text"] == "每周二"
        assert not k.reading.catalog(actor(k, k.chat.create()["id"]), "", 0)["items"]
        url = "/api/reading/word-context/" + refs[0]
        c.headers["Authorization"] = "Bearer " + TOKEN
        file = k.assets.root / assets[0]["id"]
        file.write_bytes(schedule(2))
        assert not k.consolidation.source(refs[0])["reading"]["original_verified"]
        assert (await c.get(url)).status_code == 409
        file.write_bytes(schedule(1))
        memory = k.memory.propose(
            MemoryProposal(kind="fact", subjects=["草甸"], content="每周二", source_refs=[refs[0]]),
            operator=True,
        )
        original = WordDocument.context

        def forget_during_context(doc, start, end):
            result = original(doc, start, end)
            k.memory.forget(memory["id"], memory["revision"])
            return result

        with monkeypatch.context() as patch:
            patch.setattr(WordDocument, "context", forget_during_context)
            assert (await c.get(url)).status_code == 404
        assert k.consolidation.source(refs[0]).get("redacted")
        assert (await c.get(url)).status_code == 404


async def test_self_word_reading_continues_long_paragraph_after_private_interrupt(tmp_path, clock):
    path = tmp_path / "interest"
    start_text, middle = "首段🙂", "雨过天晴。" * 550
    with closing(Kernel(path, clock)) as k:
        chat = k.chat.create()["id"]
        item = question(k, clock, question="观测记录结尾有什么？", next_step="核对自用校历末句")
        raw = with_body(f"<w:p><w:r><w:t>{start_text}{middle}终点🙂东门。</w:t></w:r></w:p>")
        asset = k.assets.store("@self", "校历", raw, personal_reading=True)
        assert k.reading.personal(0)["items"][0]["reading_format"] == "docx"

        async def interrupt():
            data = last_tool(provider)["data"]
            assert data["text"].startswith(start_text) and data["next_offset"] == PAGE_CHARS
            send(k, chat, "在吗？")
            return read(asset)

        provider = ScriptedProvider(read(asset), interrupt)
        enable(k, provider, debounce_seconds=0)
        turn = await k.scheduler.step()
        activity = turn["activity_id"]
        assert turn["result"]["yielded"] == "new_messages" and len(confirmed(k)) == 1
    with closing(Kernel(path, clock)) as k:

        async def greet():
            assert not any(t.name == "reader__read" for t in provider.requests[-1].tools)
            assert all(
                asset["id"] not in m.content and start_text not in m.content
                for m in provider.requests[-1].messages
            )
            return answer("在。")

        async def cite_day():
            data = last_tool(provider)["data"]
            assert data["start"] == PAGE_CHARS and data["word_location"]["paragraph"] == 1
            return quote(provider, "终点🙂东门")

        async def record():
            source = last_tool(provider)
            return record_reply(
                item, statement=source["data"]["text"], source_refs=[source["source_ref"]]
            )

        provider = ScriptedProvider(greet, cite_day, record)
        k.models.register("primary", provider)
        clock.advance(seconds=1)
        assert (await k.scheduler.step())["activity_id"] != activity
        clock.advance(seconds=1)
        finish = await k.scheduler.step()
        assert finish["activity_id"] == activity and finish["result"]["status"] == "completed"
        found = k.curiosity.get(item["id"])
        assert found["state"] == "resolved"
        (ref,) = k.memory.get(found["resolution"]["id"])["evidence_refs"]
        source = k.consolidation.source(ref)
        assert source["text"] == "终点🙂东门" and source["reading"]["original_verified"]
        context = k.reading.word_context(ref)
        assert context["before"].startswith("…") and context["after"] == "。"


@pytest.mark.parametrize("raw", [b"not a document", with_body("<w:p/>")], ids=["invalid", "empty"])
async def test_unreadable_word_never_records_observations_or_a_self_source(kernel, raw):
    k = kernel
    with pytest.raises(ValueError, match="Word"):
        k.assets.store("@self", "校历.docx", raw, personal_reading=True)
    assert not k.reading.personal(0)["items"]
    chat = k.chat.create()["id"]
    asset = k.assets.store(chat, "校历.docx", raw)
    send(k, chat, "请读校历", asset)
    provider = ScriptedProvider(read(asset), answer("没有取得正文。"))
    model(k, provider)
    assert (await k.scheduler.step())["result"]["status"] == "completed"
    assert not confirmed(k) and not last_tool(provider)["ok"]
    assert "Word" in last_tool(provider)["error"]
    with pytest.raises(NotFound):
        k.reading.read(actor(k, k.chat.create()["id"]), asset["id"], None, word=CELL)


async def test_recovery_checks_word_position_when_another_cell_has_identical_text(kernel):
    k = kernel
    chat = k.chat.create()["id"]
    asset = k.assets.store(chat, "日程.docx", schedule())
    send(k, chat, "查第二行", asset)
    model(k, ScriptedProvider(read(asset, word=CELL), answer("已查。")))
    assert (await k.scheduler.step())["result"]["status"] == "completed"
    (call,) = confirmed(k)
    original = ToolResult.model_validate_json(call["result"])
    other = k.reading.read(actor(k, chat), asset["id"], None, word=CELL | {"row": 4})
    assert other["text"] == original.data["text"] and other["start"] != original.data["start"]
    with k.db.transaction() as tx:
        tx.execute("UPDATE tool_calls SET status='unknown',result=NULL WHERE id=?", (call["id"],))
        tx.execute("UPDATE work SET status='unknown' WHERE id=?", (call["work_id"],))
    with pytest.raises(ValueError):
        k.recovery.resolve(
            call["work_id"],
            WorkResolution(
                outcome="succeeded", detail="核对所在行", tool_result=ToolResult(data=other)
            ),
        )
    assert not confirmed(k)
    k.recovery.resolve(
        call["work_id"],
        WorkResolution(outcome="succeeded", detail="核对原格", tool_result=original),
    )
    assert k.consolidation.source("tool:" + call["id"])["reading"]["original_verified"]
