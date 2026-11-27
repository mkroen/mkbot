from contextlib import closing
from io import BytesIO
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile

import httpx
import pytest
from test_api import TOKEN
from test_conversation_history import invoke
from test_curiosity import actor, question, record_reply
from test_internal_chat import model
from test_model_gateway import ScriptedProvider, answer
from test_reading import confirmed, last_tool, send
from test_scheduler import enable

from mkbot.api.app import create_app
from mkbot.assets.reading import PAGE_CHARS
from mkbot.assets.workbook import WorkbookDocument
from mkbot.domain.errors import NotFound
from mkbot.memory.contracts import MemoryProposal
from mkbot.plugins.contracts import ToolResult
from mkbot.runtime.kernel import Kernel
from mkbot.runtime.recovery import WorkResolution

SAMPLES = Path(__file__).parent / "fixtures" / "reading"
S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def sample(edition=1):
    return (SAMPLES / f"phenology-{edition}.xlsx").read_bytes()


def with_parts(changes):
    buffer = BytesIO()
    with ZipFile(BytesIO(sample())) as source, ZipFile(buffer, "w", ZIP_DEFLATED) as dest:
        for part in source.namelist():
            raw = source.read(part)
            if change := changes.get(part):
                xml = ET.fromstring(raw)
                change(xml)
                raw = ET.tostring(xml, encoding="utf-8")
            dest.writestr(part, raw)
    return buffer.getvalue()


def read(asset, **target):
    return invoke("reader__read", {"asset_id": asset["id"], **target})


def test_saved_cells_keep_their_addresses_types_cached_zero_dates_and_merged_ranges():
    doc = WorkbookDocument(sample())
    assert [s["sheet"] for s in doc.browse(None, "", 0)["items"]] == ["观测说明", "北坡"]
    first = doc.browse("北坡", "", 0)
    rest = doc.browse("北坡", "", first["next_offset"])
    assert len(first["items"]) == 12 and len(rest["items"]) == 7 and rest["next_offset"] is None
    assert doc.browse("北坡", "石桥", 0)["items"] == [{"cell": "A3", "kind": "text"}]
    assert doc.browse("北坡", "e2", 0)["items"] == [{"cell": "E2", "kind": "cached_formula"}]
    for addr, expected, kind in [
        ("$e$2", "0", "cached_formula"),
        ("E3", "1.5", "cached_formula"),
        ("F3", "2026-05-02", "date"),
        ("D3", "6", "number"),
    ]:
        section = doc.section(None, {"sheet": "北坡", "cell": addr})
        assert (section.text, section.sheet_location["kind"]) == (expected, kind)
        assert doc.section(section.start) == section
    merged = doc.section(None, {"sheet": "北坡", "cell": "B5"})
    assert (
        merged.sheet_location["cell"] == "A5" and merged.sheet_location["merged_range"] == "A5:C5"
    )
    assert doc.context(merged.start, merged.start + 2)["quote"] == "雨后"
    for bad in ["", "A0", "XFE1", "A1048577", "A1:B4", "B4"]:
        with pytest.raises(ValueError):
            doc.section(None, {"sheet": "北坡", "cell": bad})
    with pytest.raises(ValueError):
        doc.section(0, {"sheet": "北坡", "cell": "C3"})


def test_sparse_sheet_rich_text_shared_formulas_and_missing_cached_values():
    def sheet(root):
        rows = root.find(S + "sheetData")
        row = ET.SubElement(rows, S + "row", r="1080", hidden="1")
        a = ET.SubElement(row, S + "c", r="B1080", t="inlineStr")
        rich = ET.SubElement(a, S + "is")
        for text in ("鸟", "鸣"):
            ET.SubElement(ET.SubElement(rich, S + "r"), S + "t").text = text
        ET.SubElement(ET.SubElement(rich, S + "rPh", sb="0", eb="1"), S + "t").text = "拼音"
        ET.SubElement(ET.SubElement(row, S + "c", r="C1080", t="s"), S + "v").text = "0"
        ET.SubElement(ET.SubElement(row, S + "c", r="D1080", t="b"), S + "v").text = "0"
        for pos, expr in [("E1080", "D1080*2"), ("F1080", None)]:
            item = ET.SubElement(row, S + "c", r=pos)
            f = ET.SubElement(item, S + "f", t="shared", si="0")
            if expr:
                f.text = expr
                f.set("ref", "E1080:F1080")
        ET.SubElement(ET.SubElement(row, S + "c", r="G1080", t="e"), S + "v").text = "#N/A"
        ET.SubElement(ET.SubElement(row, S + "c", r="H1080", s="1"), S + "v").text = "0"
        value = ET.SubElement(row, S + "c", r="I1080", t="e")
        ET.SubElement(value, S + "f").text = "NA()"
        ET.SubElement(value, S + "v").text = "#N/A"
        ET.SubElement(
            ET.SubElement(row, S + "c", r="J1080", t="str"), S + "v"
        ).text = "上下两行_x000A_原样_x005F_x0041_"

    def strings(root):
        root.clear()
        ET.SubElement(ET.SubElement(root, S + "si"), S + "t").text = "紫色花瓣"

    def properties(root):
        prop = root.find(S + "workbookPr")
        if prop is None:
            prop = ET.SubElement(root, S + "workbookPr")
        prop.set("date1904", "1")

    doc = WorkbookDocument(
        with_parts(
            {
                "xl/workbook.xml": properties,
                "xl/worksheets/sheet2.xml": sheet,
                "xl/sharedStrings.xml": strings,
            }
        )
    )
    for addr, expected in [
        ("B1080", "鸟鸣"),
        ("C1080", "紫色花瓣"),
        ("D1080", "FALSE"),
        ("E1080", "=D1080*2"),
        ("F1080", "=E1080*2"),
        ("G1080", "#N/A"),
        ("H1080", "1904-01-01"),
    ]:
        part = doc.section(None, {"sheet": "北坡", "cell": addr})
        assert part.text == expected and part.sheet_location["hidden"]
    assert doc.section(None, {"sheet": "北坡", "cell": "F1080"}).sheet_location["kind"] == "formula"
    assert doc.section(None, {"sheet": "北坡", "cell": "G1080"}).sheet_location["kind"] == "error"
    assert (
        doc.section(None, {"sheet": "北坡", "cell": "I1080"}).sheet_location["kind"]
        == "cached_error"
    )
    assert doc.section(None, {"sheet": "北坡", "cell": "J1080"}).text == "上下两行\n原样_x0041_"


async def test_two_editions_are_searched_read_cited_and_opened_in_the_original_cell(
    kernel, clock, tmp_path, monkeypatch
):
    k = kernel
    provider = ScriptedProvider()
    model(k, provider)
    chat = k.chat.create()["id"]
    other = k.chat.create()["id"]
    private = actor(k, other)
    app = create_app(tmp_path / "unused", TOKEN, clock=clock)
    app.state.kernel = k
    refs, assets = [], []
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://local"
    ) as client:
        for edition, phrase in enumerate(("清晨", "午后"), 1):
            asset = k.assets.store(chat, "物候.XLSX", sample(edition))
            assets.append(asset)
            if edition == 1:
                with k.db.transaction() as tx:
                    tx.execute(
                        "UPDATE assets SET mime='application/octet-stream' WHERE id=?",
                        (asset["id"],),
                    )
            send(k, chat, "请查北坡石桥的现场笔记，引用张开的时间。", asset)
            found = {}

            async def locate_row(asset=asset, found=found):
                (tab,) = last_tool(provider)["data"]["items"]
                found["sheet"] = tab["sheet"]
                return invoke(
                    "reader__workbook",
                    {"asset_id": asset["id"], "sheet": tab["sheet"], "query": "石桥"},
                )

            async def locate_column(asset=asset, found=found):
                (hit,) = last_tool(provider)["data"]["items"]
                found["row"] = hit["cell"][1:]
                return invoke(
                    "reader__workbook",
                    {"asset_id": asset["id"], "sheet": found["sheet"], "query": "现场笔记"},
                )

            async def inspect_cell(asset=asset, found=found):
                (hit,) = last_tool(provider)["data"]["items"]
                return read(
                    asset,
                    workbook={"sheet": found["sheet"], "cell": hit["cell"][:-1] + found["row"]},
                )

            async def cite(phrase=phrase):
                result = last_tool(provider)
                assert result["data"]["text"] == "阴面第三朵花在" + phrase + "张开。"
                return invoke("reader__cite", {"source_ref": result["source_ref"], "quote": phrase})

            provider.steps.extend(
                [
                    invoke("reader__workbook", {"asset_id": asset["id"], "query": "北"}),
                    locate_row,
                    locate_column,
                    inspect_cell,
                    cite,
                    answer(phrase),
                ]
            )
            turn = await k.scheduler.step()
            assert turn["result"]["status"] == "completed", turn
            k.chat.deliver()
            (citation,) = [
                s for s in k.chat.snapshot(chat)["messages"][-1]["reading_sources"] if s["quoted"]
            ]
            ref = citation["source_ref"]
            refs.append(ref)
            assert citation["sheet_location"]["cell"] == "C3"
            source = k.consolidation.source(ref)
            assert (
                source["reading"]["sha256"] == asset["sha256"]
                and source["reading"]["original_verified"]
            )
            url = "/api/reading/workbook-context/" + ref
            assert (await client.get(url)).status_code == 401
            opened = await client.get(url, headers={"Authorization": "Bearer " + TOKEN})
            assert opened.status_code == 200 and "no-store" in opened.headers["cache-control"]
            assert opened.json() == {
                "before": "阴面第三朵花在",
                "quote": phrase,
                "after": "张开。",
                "row_first": "石桥",
                "column_first": "现场笔记",
            }
            assert k.reading.catalog(actor(k, chat), "物候", 0)["items"][0]["position"] == 0
            with pytest.raises(NotFound):
                k.reading.workbook(private, asset["id"], None, "", 0)
            clock.advance(seconds=12)
        assert refs[0] != refs[1]
        client.headers["Authorization"] = "Bearer " + TOKEN
        url = "/api/reading/workbook-context/" + refs[0]
        file = k.assets.root / assets[0]["id"]
        file.write_bytes(sample(2))
        assert not k.consolidation.source(refs[0])["reading"]["original_verified"]
        assert (await client.get(url)).status_code == 409
        file.write_bytes(sample(1))
        separate = k.assets.store(other, "物候.XLSX", sample(2))
        send(k, other, "查看本会话的原格。", separate)
        provider.steps.extend(
            [read(separate, workbook={"sheet": "北坡", "cell": "C3"}), answer("已查阅。")]
        )
        assert (await k.scheduler.step())["result"]["status"] == "completed"
        k.chat.deliver()
        (independent,) = k.chat.snapshot(other)["messages"][-1]["reading_sources"]
        saved = k.memory.propose(
            MemoryProposal(kind="fact", subjects=["石桥"], content="清晨", source_refs=[refs[0]]),
            operator=True,
        )
        original = WorkbookDocument.context

        def forget_before_display(doc, start, end):
            result = original(doc, start, end)
            k.memory.forget(saved["id"], saved["revision"])
            return result

        with monkeypatch.context() as patch:
            patch.setattr(WorkbookDocument, "context", forget_before_display)
            assert (await client.get(url)).status_code == 404
        assert k.consolidation.source(refs[0]).get("redacted")
        assert (await client.get("/api/reading/workbook-context/" + refs[1])).status_code == 404
        intact = await client.get("/api/reading/workbook-context/" + independent["source_ref"])
        assert intact.json()["quote"] == "阴面第三朵花在午后张开。"


def test_workbook_directory_honors_the_event_boundary_and_does_not_advance_reading(kernel):
    k = kernel
    chat = k.chat.create()["id"]
    first = k.assets.store(chat, "本周物候.xlsx", sample())
    send(k, chat, "查找石桥。", first)
    task = k.scheduler._claim_batch(chat)
    k.activities.claim(task)
    future = k.assets.store(chat, "下周物候.xlsx", sample(2))
    draft = k.assets.store(chat, "草稿.xlsx", sample())
    send(k, chat, "下周补充", future)
    assert k.reading.workbook(task, first["id"], "北坡", "石桥", 0)["items"][0]["cell"] == "A3"
    assert k.reading.catalog(task, "", 0)["items"][0]["position"] == 0
    for item in (future, draft):
        with pytest.raises(NotFound):
            k.reading.workbook(task, item["id"], "北坡", "石桥", 0)
    assert not confirmed(k)


async def test_private_study_resumes_inside_the_same_cell_after_an_interruption(tmp_path, clock):
    def extend(root):
        first = root.find(f"{S}sheetData/{S}row/{S}c/{S}v")
        first.text = "清早的山谷。" * 550 + "叶尖仍有一颗露珠。"

    raw = with_parts({"xl/worksheets/sheet1.xml": extend})
    database = tmp_path / "study"
    with closing(Kernel(database, clock)) as k:
        chat = k.chat.create()["id"]
        plan = question(
            k, clock, question="长观测记录末尾看见了什么？", next_step="核对自用物候手记"
        )
        asset = k.assets.store("@self", "巡查手记", raw, personal_reading=True)
        assert k.reading.personal(0)["items"][0]["reading_format"] == "xlsx"

        async def interrupt():
            part = last_tool(provider)["data"]
            assert part["next_offset"] == PAGE_CHARS and part["sheet_location"]["cell"] == "A1"
            send(k, chat, "在吗？")
            return read(asset)

        provider = ScriptedProvider(read(asset), interrupt)
        enable(k, provider, debounce_seconds=0)
        turn = await k.scheduler.step()
        activity = turn["activity_id"]
        assert turn["result"]["yielded"] == "new_messages" and len(confirmed(k)) == 1
    with closing(Kernel(database, clock)) as k:

        async def greet():
            assert all("reader__workbook" != t.name for t in provider.requests[-1].tools)
            assert not any("清早的山谷" in m.content for m in provider.requests[-1].messages)
            return answer("在。")

        async def cite():
            receipt = last_tool(provider)
            assert (
                receipt["data"]["start"] == PAGE_CHARS
                and receipt["data"]["sheet_location"]["cell"] == "A1"
            )
            return invoke(
                "reader__cite", {"source_ref": receipt["source_ref"], "quote": "叶尖仍有一颗露珠"}
            )

        async def conclude():
            receipt = last_tool(provider)
            return record_reply(
                plan, statement=receipt["data"]["text"], source_refs=[receipt["source_ref"]]
            )

        provider = ScriptedProvider(greet, cite, conclude)
        k.models.register("primary", provider)
        clock.advance(seconds=1)
        assert (await k.scheduler.step())["activity_id"] != activity
        clock.advance(seconds=1)
        done = await k.scheduler.step()
        assert done["activity_id"] == activity and done["result"]["status"] == "completed", done
        saved = k.curiosity.get(plan["id"])
        assert saved["state"] == "resolved"
        (ref,) = saved["resolution"]["evidence_refs"]
        assert k.reading.workbook_context(ref)["quote"] == "叶尖仍有一颗露珠"
        assert k.consolidation.source(ref)["audience"] == "@self"


async def test_invalid_workbook_has_no_confirmed_read_and_recovery_rechecks_the_cell(kernel):
    k = kernel
    chat = k.chat.create()["id"]
    with pytest.raises(ValueError, match="XLSX"):
        k.assets.store("@self", "手记.xlsx", b"no workbook", personal_reading=True)
    bad = k.assets.store(chat, "手记.xlsx", b"no workbook")
    send(k, chat, "读手记", bad)
    provider = ScriptedProvider(read(bad), answer("没有读到单元格。"))
    model(k, provider)
    assert (await k.scheduler.step())["result"]["status"] == "completed"
    assert not last_tool(provider)["ok"] and not confirmed(k)
    assert not k.reading.personal(0)["items"]
    asset = k.assets.store(chat, "物候.xlsx", sample())
    send(k, chat, "查公式保存的结果", asset)
    provider.steps.extend([read(asset, workbook={"sheet": "北坡", "cell": "E2"}), answer("0")])
    k.clock.advance(seconds=12)
    assert (await k.scheduler.step())["result"]["status"] == "completed"
    (call,) = confirmed(k)
    original = ToolResult.model_validate_json(call["result"])
    other = k.reading.read(
        actor(k, chat), asset["id"], None, workbook={"sheet": "北坡", "cell": "D2"}
    )
    assert other["text"] == original.data["text"] == "0"
    with k.db.transaction() as tx:
        tx.execute("UPDATE tool_calls SET status='unknown',result=NULL WHERE id=?", (call["id"],))
        tx.execute("UPDATE work SET status='unknown' WHERE id=?", (call["work_id"],))
    with pytest.raises(ValueError):
        k.recovery.resolve(
            call["work_id"],
            WorkResolution(
                outcome="succeeded", detail="核对原格", tool_result=ToolResult(data=other)
            ),
        )
    k.recovery.resolve(
        call["work_id"],
        WorkResolution(outcome="succeeded", detail="找到原格", tool_result=original),
    )
    assert k.reading.workbook_context("tool:" + call["id"])["formula"] == "=D2/B2"
