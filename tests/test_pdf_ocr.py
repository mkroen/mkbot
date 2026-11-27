import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
from threading import Barrier, Event

import pytest
from test_conversation_history import invoke
from test_curiosity import actor, question, record_reply
from test_internal_chat import model
from test_model_gateway import ScriptedProvider, answer
from test_pdf_reading import FIXTURES, cite, read
from test_reading import confirmed, last_tool, send
from test_scheduler import enable

from mkbot.assets import ocr
from mkbot.assets.pdf import PdfReader, ScanRequired
from mkbot.assets.reading import PAGE_CHARS
from mkbot.domain.errors import ContextInvalidated, NotFound
from mkbot.memory.contracts import MemoryProposal
from mkbot.plugins.contracts import ToolResult
from mkbot.runtime.kernel import Kernel
from mkbot.runtime.recovery import WorkResolution

SCAN = (FIXTURES / "field-scan.pdf").read_bytes()
RAIN = "蓝色雨衣"


def test_installed_ocr_reads_the_real_scanned_page():
    reader = PdfReader()
    with pytest.raises(ScanRequired):
        reader.section(SCAN, sha256(SCAN).hexdigest(), None, 2)
    try:
        engine, language, text = ocr.recognize(reader.preview(SCAN, 2, pixels=2048))
    except ocr.OcrUnavailable as exc:
        if os.environ.get("MKBOT_TESSERACT_LANG"):
            raise
        pytest.skip(str(exc))
    assert engine and language
    line = "".join(text.upper().split())
    assert "EASTGATE" in line and "09" in line


def recognizer(monkeypatch, first, second):
    pages = {PdfReader.preview(SCAN, n, pixels=2048): n for n in (1, 2)}
    seen = []

    def recognize(image):
        number = pages[image]
        seen.append(number)
        return "fixture", "zh", (first, second)[number - 1]

    monkeypatch.setattr(ocr, "recognize", recognize)
    return seen


async def test_scan_chat_quotes_physical_page_then_resumes_every_gap_after_restart(
    tmp_path, clock, monkeypatch
):
    pages = recognizer(monkeypatch, "北" * PAGE_CHARS + "门", "集合地点：东门\n请带" + RAIN)
    path = tmp_path / "scanned-chat"
    with closing(Kernel(path, clock)) as k:
        chat = k.chat.create()["id"]
        asset = k.assets.store(chat, "交接单.pdf", SCAN)
        send(k, chat, "先查雨天安排，引用需要带的东西。", asset)

        async def quote():
            return cite(last_tool(provider), RAIN)

        provider = ScriptedProvider(
            read(asset, page=2), quote, answer("扫描件转写中写着蓝色雨衣。")
        )
        model(k, provider)
        assert (await k.scheduler.step())["result"]["status"] == "completed"
        k.chat.deliver()
        linked = k.chat.snapshot(chat)["messages"][-1]["reading_sources"][-1]
        assert linked["quoted"] and linked["ocr"] == "fixture" and linked["page"] == 2
        ref = linked["source_ref"]
        assert k.reading.pdf_preview(ref) == PdfReader.preview(SCAN, 2)
        assert pages == [2]

    with closing(Kernel(path, clock)) as k:
        expected = k.consolidation.source(ref)
        assert expected["text"] == RAIN and expected["reading"]["original_verified"]
        clock.advance(seconds=12)
        send(k, chat, "从之前漏掉的第一页读起。")

        async def first_page():
            entry = last_tool(provider)["data"]["items"][0]
            assert entry["ocr_position"] == {"page": 1, "offset": 0}
            return read(asset)

        provider = ScriptedProvider(
            invoke("reader__list", {}), first_page, answer("已读第一页上半段。")
        )
        k.models.register("primary", provider)
        assert (await k.scheduler.step())["result"]["status"] == "completed"
        chunk = last_tool(provider)["data"]
        assert chunk["pdf_page"]["number"] == 1 and chunk["next_offset"] == PAGE_CHARS
        assert chunk["next_page"] is None and pages == [2, 1]
        clock.advance(seconds=12)
        send(k, chat, "接着读完。")

        async def catalog():
            tail = last_tool(provider)["data"]
            assert tail["text"] == "门" and tail["start"] == PAGE_CHARS and tail["next_page"] == 2
            return invoke("reader__list", {})

        provider.steps.extend([read(asset), catalog, answer("两页均已读过。")])
        assert (await k.scheduler.step())["result"]["status"] == "completed"
        assert last_tool(provider)["data"]["items"][0]["ocr_position"] == {
            "page": None,
            "offset": 0,
        }
        assert pages == [2, 1]
        second, first, _ = confirmed(k)
        with k.db.read() as tx:
            assert k.reading.has_new_sources_in(
                tx, ["tool:" + first["id"], "tool:" + second["id"]], ["tool:" + first["id"]]
            )


async def test_recovery_uses_the_bound_transcript_and_forgetting_revokes_only_that_edition(
    kernel, monkeypatch
):
    k = kernel
    seen = recognizer(monkeypatch, "集合地点：北门", "请带" + RAIN)
    chat = k.chat.create()["id"]
    asset = k.assets.store(chat, "日程.pdf", SCAN)
    send(k, chat, "查第二页。", asset)
    provider = ScriptedProvider(read(asset, page=2, ocr=True), answer(RAIN))
    model(k, provider)
    assert (await k.scheduler.step())["result"]["status"] == "completed"
    (call,) = confirmed(k)
    result = ToolResult.model_validate_json(call["result"])
    with k.db.transaction() as tx:
        tx.execute("UPDATE tool_calls SET status='unknown',result=NULL WHERE id=?", (call["id"],))
        tx.execute("UPDATE work SET status='unknown' WHERE id=?", (call["work_id"],))

    def resolve(data):
        k.recovery.resolve(
            call["work_id"],
            WorkResolution(
                outcome="succeeded",
                detail="核对原页和保存的转写",
                tool_result=ToolResult(data=data),
            ),
        )

    original = result.data
    for forged in (
        {"pdf_page": original["pdf_page"] | {"number": 1}},
        {"ocr": original["ocr"] | {"engine": "changed"}},
        {"text": "请带红色雨衣"},
    ):
        with pytest.raises(ValueError):
            resolve(original | forged)
    resolve(original)
    assert seen == [2]
    ref = "tool:" + call["id"]
    assert k.consolidation.source(ref)["reading"]["original_verified"]
    other = k.chat.create()["id"]
    edition = k.assets.store(other, "日程.pdf", SCAN)
    send(k, other, "查这份扫描件。", edition)
    other_activity = actor(k, other)
    with pytest.raises(NotFound):
        k.reading.read(other_activity, asset["id"], None, 2)
    assert k.reading.read(other_activity, edition["id"], None, 2)["text"] == "请带" + RAIN
    assert seen == [2, 2]
    memory = k.memory.propose(
        MemoryProposal(kind="fact", subjects=["展馆"], content=RAIN, source_refs=[ref]),
        operator=True,
    )
    k.memory.forget(memory["id"], memory["revision"])
    assert k.consolidation.source(ref).get("redacted")
    with pytest.raises(NotFound):
        k.reading.pdf_preview(ref)
    assert [r["asset_id"] for r in k.db.rows("SELECT asset_id FROM pdf_transcripts")] == [
        edition["id"]
    ]
    assert not k.db.rows("SELECT 1 FROM pdf_transcript_reads")
    assert k.reading.read(other_activity, edition["id"], None, 2)["text"] == "请带" + RAIN
    assert seen == [2, 2]


async def test_personal_scan_resumes_on_page_two_after_a_private_interrupt(
    tmp_path, clock, monkeypatch
):
    seen = recognizer(monkeypatch, "集合地点：北门", "集合地点：东门\n请带" + RAIN)
    path = tmp_path / "study"
    with closing(Kernel(path, clock)) as k:
        chat = k.chat.create()["id"]
        item = question(k, clock, question="雨天要带什么？", next_step="查自用的展馆交接单")
        asset = k.assets.store("@self", "交接单", SCAN, personal_reading=True)
        assert k.reading.personal(0)["items"][0]["reading_format"] == "pdf" and not seen

        async def incoming():
            assert last_tool(provider)["data"]["pdf_page"]["number"] == 1
            send(k, chat, "在吗？")
            return read(asset)

        provider = ScriptedProvider(read(asset), incoming)
        enable(k, provider, debounce_seconds=0)
        first = await k.scheduler.step()
        assert first["result"]["yielded"] == "new_messages" and seen == [1]

    with closing(Kernel(path, clock)) as k:

        async def greet():
            assert "reader__read" not in {t.name for t in provider.requests[-1].tools}
            assert all(asset["id"] not in m.content for m in provider.requests[-1].messages)
            return answer("在。")

        async def quote():
            receipt = last_tool(provider)
            assert receipt["data"]["pdf_page"]["number"] == 2
            return cite(receipt, RAIN)

        async def record():
            return record_reply(
                item, statement=RAIN, source_refs=[last_tool(provider)["source_ref"]]
            )

        provider = ScriptedProvider(greet, quote, record)
        k.models.register("primary", provider)
        clock.advance(seconds=1)
        assert (await k.scheduler.step())["activity_id"] != first["activity_id"]
        clock.advance(seconds=1)
        resumed = await k.scheduler.step()
        assert (
            resumed["activity_id"] == first["activity_id"]
            and resumed["result"]["status"] == "completed"
        )
        finding = k.curiosity.get(item["id"])["resolution"]
        (ref,) = k.memory.get(finding["id"])["evidence_refs"]
        source = k.consolidation.source(ref)
        assert source["text"] == RAIN and source["reading"]["ocr"]["engine"] == "fixture"
        assert source["reading"]["original_verified"] and seen == [1, 2]


def test_forgetting_while_engine_is_running_cannot_restore_a_page(kernel, monkeypatch):
    k = kernel
    chat = k.chat.create()["id"]
    asset = k.assets.store(chat, "交接单.pdf", SCAN)
    event = send(k, chat, "查交接单。", asset)
    memory = k.memory.propose(
        MemoryProposal(
            kind="fact", subjects=["展馆"], content="有一份交接单", source_refs=["event:" + event]
        ),
        operator=True,
    )
    activity = actor(k, chat)
    started, finish = Event(), Event()

    def recognize(data):
        started.set()
        assert finish.wait(timeout=10)
        return "fixture", "zh", RAIN

    monkeypatch.setattr(ocr, "recognize", recognize)
    with ThreadPoolExecutor(max_workers=1) as pool:
        reading = pool.submit(k.reading.read, activity, asset["id"], None, 2)
        try:
            assert started.wait(timeout=10)
            k.memory.forget(memory["id"], memory["revision"])
        finally:
            finish.set()
        with pytest.raises((NotFound, ContextInvalidated)):
            reading.result(timeout=10)
    assert not k.db.rows("SELECT 1 FROM pdf_transcripts")


def test_simultaneous_reads_return_one_immutable_observation(kernel, monkeypatch):
    k = kernel
    chat = k.chat.create()["id"]
    asset = k.assets.store(chat, "交接单.pdf", SCAN)
    send(k, chat, "查交接单。", asset)
    activity = actor(k, chat)
    ready = Barrier(2)

    def recognize(data):
        return "fixture", "zh", f"第 {ready.wait(timeout=10)} 份转写"

    monkeypatch.setattr(ocr, "recognize", recognize)
    with ThreadPoolExecutor(max_workers=2) as pool:
        reads = [pool.submit(k.reading.read, activity, asset["id"], None, 2) for _ in range(2)]
        first, second = [r.result(timeout=15) for r in reads]
    assert first == second and len(k.db.rows("SELECT 1 FROM pdf_transcripts")) == 1


async def test_failed_recognition_creates_no_page_or_observation(kernel, monkeypatch):
    k = kernel
    chat = k.chat.create()["id"]
    asset = k.assets.store(chat, "交接单.pdf", SCAN)
    send(k, chat, "读扫描件。", asset)

    def missing(data):
        raise ValueError("本机没有可用的 PDF 文字识别引擎")

    monkeypatch.setattr(ocr, "recognize", missing)
    provider = ScriptedProvider(read(asset), answer("当前无法识读这一页。"))
    model(k, provider)
    assert (await k.scheduler.step())["result"]["status"] == "completed"
    assert "识别引擎" in last_tool(provider)["error"] and not confirmed(k)
    assert not k.db.rows("SELECT 1 FROM pdf_transcripts")


def test_tesseract_uses_installed_languages_and_receives_only_the_image(monkeypatch):
    calls = []

    def run(args, data=None, **kwargs):
        calls.append((args, data))
        if "--list-langs" in args:
            return "List of available languages (3):\nchi_sim\r\neng\r\nosd\n"
        return "蓝 色 雨 衣\r\nEAST GATE\n"

    monkeypatch.setattr(ocr, "_run", run)
    monkeypatch.setattr(ocr.shutil, "which", lambda name: "tesseract")
    monkeypatch.setenv("MKBOT_TESSERACT_LANG", "chi_sim+eng")
    png = PdfReader.preview(SCAN, 2)
    assert ocr.recognize(png) == ("Tesseract", "chi_sim+eng", "蓝色雨衣\nEAST GATE")
    assert calls[-1] == (["tesseract", "stdin", "stdout", "-l", "chi_sim+eng"], png)
    monkeypatch.setenv("MKBOT_TESSERACT_LANG", "deu")
    with pytest.raises(ValueError, match="缺少指定"):
        ocr.recognize(png)
