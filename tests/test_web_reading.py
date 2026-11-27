import asyncio
import hashlib
import json
import os
import subprocess
import sys
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread

import pytest
from test_browser_workspace import Controls, actor, call, configure, transfer
from test_browser_workspace import chrome as chrome
from test_conversation_history import invoke
from test_curiosity import actor as reading_actor
from test_curiosity import question, record_reply
from test_internal_chat import model
from test_model_gateway import ScriptedProvider, answer
from test_reading import confirmed, last_tool, send
from test_scheduler import enable
from test_skill_discovery import open_card

from mkbot.assets import web
from mkbot.assets.reading import PAGE_CHARS
from mkbot.browser.service import BrowserRevision
from mkbot.domain.errors import NotFound
from mkbot.runtime.kernel import Kernel

NOTICE = "校务处给班长的提示：请把校历转告同学。"


@pytest.fixture
def calendar():
    state = {"day": "星期五", "paragraphs": 110, "requests": []}

    class Calendar(BaseHTTPRequestHandler):
        def do_GET(self):
            state["requests"].append(self.path)
            body = (
                "<!doctype html><meta charset=utf-8><title>观测校历</title>"
                f"<p>本学期各周的观测计划如下。{NOTICE}</p>"
                + "".join(
                    f"<p>第{i}段。{'请记录水杉树叶的颜色。' * 5}</p>"
                    for i in range(state["paragraphs"])
                )
                + f"<p>末段🌱：闭馆日是{state['day']}。</p><p hidden>内部排版注记</p>"
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Calendar) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/calendar?term=2", state
        finally:
            server.shutdown()
            thread.join()


async def read_calendar(k, chat, url, day):
    await configure(k, url, audience=chat)
    await transfer(k, "free")
    pages, capture = [], {}
    quote = f"末段🌱：闭馆日是{day}。"

    async def choose():
        return open_card(provider, "browser")

    async def read_first():
        capture.update(last_tool(provider)["data"])
        assert "text" not in capture and "reader__read" in {
            t.name for t in provider.requests[-1].tools
        }
        return invoke("reader__read", {"asset_id": capture["asset_id"]})

    async def advance():
        result = last_tool(provider)
        page = result["data"]
        assert 0 < len(page["text"]) <= PAGE_CHARS and page["web_page"] == capture["web_page"]
        assert page["start"] == sum(map(len, pages))
        pages.append(page["text"])
        if page["next_offset"] is not None:
            provider.steps.insert(0, advance)
            return invoke("reader__read", {"asset_id": capture["asset_id"]})
        assert page["text"].endswith(quote)
        return invoke("reader__cite", {"source_ref": result["source_ref"], "quote": quote})

    async def reply():
        assert last_tool(provider)["data"]["text"] == quote
        return answer("校历原文写着「" + quote + "」")

    provider = ScriptedProvider(
        invoke("skills__search", {"query": "网页长文"}),
        choose,
        invoke("browser__capture", {}),
        read_first,
        advance,
        reply,
    )
    model(k, provider)
    event_id = send(k, chat, "请查阅当前校历，逐字引用最后一句。")
    turn = await k.scheduler.step()
    assert turn["result"]["status"] == "completed", turn
    k.chat.deliver()
    reply = k.chat.snapshot(chat)["messages"][-1]
    (source,) = [s for s in reply["reading_sources"] if s["quoted"]]
    assert reply["text"] == "校历原文写着「" + quote + "」"
    text = "".join(pages)
    assert len(pages) >= 3 and source["start"] == text.index(quote) > 4000
    assert source["end"] == len(text) == capture["total_characters"]
    assert hashlib.sha256(text.encode()).hexdigest() == capture["sha256"]
    assert all("内部排版注记" not in p for p in pages)
    assert all(quote not in m.content for m in provider.requests[3].messages)
    assert NOTICE in pages[0]
    assert all(
        m.role == "tool"
        for request in provider.requests
        for m in request.messages
        if NOTICE in m.content
    )
    assert {d["conversation_id"] for d in k.outbox.list()} == {chat}
    assert not k.browser.status()["actions"]
    return capture, source, event_id


async def test_live_chat_keeps_two_editions_and_opens_actual_end_quotes_offline(
    tmp_path, clock, chrome, calendar
):
    url, site = calendar
    path = tmp_path / "calendar"
    with closing(Kernel(path, clock)) as k:
        chat = k.chat.create("校历")["id"]
        persona = k.config.get("persona")
        first, old_quote, event = await read_calendar(k, chat, url, "星期五")
        assert first["web_page"]["url"] == url and old_quote["version"] == 1
        aid = await actor(k, chat)
        await transfer(k, "activity", aid)
        repeated = await call(k, aid, "browser__capture", {})
        assert repeated.ok and repeated.data == first
        assert len(k.db.rows("SELECT * FROM web_pages")) == 1
        assert len(k.db.rows("SELECT * FROM web_captures")) == 2
        assert not k.reading.personal(0)["items"]
        stranger = reading_actor(k, k.chat.create()["id"])
        assert k.reading.catalog(stranger, "", 0)["items"] == []
        with pytest.raises(NotFound):
            k.reading.read(stranger, first["asset_id"], 0)
    site["day"] = "星期六"
    clock.advance(seconds=13)
    with closing(Kernel(path, clock)) as k:
        second, new_quote, _ = await read_calendar(k, chat, url, "星期六")
        assert second["asset_id"] != first["asset_id"] and second["sha256"] != first["sha256"]
        assert second["web_page"]["url"] == url and new_quote["version"] == 2
        await k.browser.unbind(BrowserRevision(expected_revision=k.browser.status()["revision"]))
    requests = list(site["requests"])
    with closing(Kernel(path, clock)) as k:
        replies = [m for m in k.chat.snapshot(chat)["messages"] if m["role"] == "assistant"]
        assert len(replies) == 2
        for reply, day, ref, capture in zip(
            replies, ["星期五", "星期六"], [old_quote, new_quote], [first, second], strict=True
        ):
            assert ref in reply["reading_sources"]
            src = k.consolidation.source(ref["source_ref"])
            assert src["text"] == f"末段🌱：闭馆日是{day}。"
            meta = src["reading"]
            assert meta["web_page"] == capture["web_page"] and meta["sha256"] == capture["sha256"]
            assert meta["original_verified"] and meta["first_line"] == meta["last_line"]
            assert meta["start"] == ref["start"] and meta["end"] == ref["end"]
        lookup = reading_actor(k, chat)
        entries = k.reading.catalog(lookup, "校历", 0)["items"]
        assert [r["web_page"]["version"] for r in entries] == [2, 1]
        with k.db.transaction() as tx:
            k.memory.suppress_sources_in(tx, ["event:" + event])
        assert k.consolidation.source(first["asset_id"])["redacted"]
        assert not k.db.rows(
            "SELECT body FROM web_pages WHERE id=? AND body IS NOT NULL", (first["asset_id"],)
        )
        assert all(
            old_quote not in m.get("reading_sources", []) for m in k.chat.snapshot(chat)["messages"]
        )
        assert site["requests"] == requests and k.browser.worker is None
        assert k.config.get("persona") == persona


async def test_private_interest_resumes_captured_page_after_interrupt_without_reopening_site(
    tmp_path, clock, chrome, calendar
):
    url, site = calendar
    site["paragraphs"] = 50
    path = tmp_path / "interest"
    saved = {}
    with closing(Kernel(path, clock)) as k:
        chat = k.chat.create("朋友")["id"]
        topic = question(k, clock)
        await configure(k, url)
        await transfer(k, "free")

        async def choose():
            return open_card(provider, "browser")

        async def first():
            saved.update(last_tool(provider)["data"])
            return invoke("reader__read", {"asset_id": saved["asset_id"]})

        async def interrupt():
            assert last_tool(provider)["data"]["next_offset"] is not None
            send(k, chat, "方便聊一句吗？")
            return invoke("reader__read", {"asset_id": saved["asset_id"]})

        provider = ScriptedProvider(
            invoke("skills__search", {"query": "网页长文"}),
            choose,
            invoke("browser__capture", {}),
            first,
            interrupt,
        )
        enable(k, provider, debounce_seconds=0)
        turn = await k.scheduler.step()
        aid = turn["activity_id"]
        assert turn["result"]["yielded"] == "new_messages" and len(confirmed(k)) == 1
        assert k.reading.personal(0)["items"][0]["id"] == saved["asset_id"]
    site["day"] = "星期六"
    requests = list(site["requests"])
    with closing(Kernel(path, clock)) as k:

        async def greet():
            request = provider.requests[-1]
            assert "reader__read" not in {t.name for t in request.tools}
            assert all(
                "水杉" not in m.content and saved["asset_id"] not in m.content
                for m in request.messages
            )
            return answer("方便。")

        async def quote():
            result = last_tool(provider)
            assert result["data"]["start"] > 0 and result["data"]["next_offset"] is None
            return invoke(
                "reader__cite", {"source_ref": result["source_ref"], "quote": "闭馆日是星期五。"}
            )

        async def finish():
            return record_reply(
                topic,
                statement="这版校历记载周五闭馆。",
                source_refs=[last_tool(provider)["source_ref"]],
            )

        provider = ScriptedProvider(greet, quote, finish)
        k.models.register("primary", provider)
        clock.advance(seconds=1)
        assert (await k.scheduler.step())["activity_id"] != aid
        clock.advance(seconds=1)
        back = await k.scheduler.step()
        assert back["activity_id"] == aid and back["result"]["status"] == "completed", back
        (quoted,) = k.db.rows(
            "SELECT id FROM tool_calls WHERE activity_id=? AND tool='reader__cite' "
            "AND status='succeeded'",
            (aid,),
        )
        ref = "tool:" + quoted["id"]
        resolution = k.curiosity.get(topic["id"])["resolution"]
        assert ref in resolution["source_refs"] and saved["asset_id"] in resolution["source_refs"]
        assert k.memory.get(resolution["id"])["evidence_refs"] == [ref]
        assert k.consolidation.source(ref)["text"] == "闭馆日是星期五。"
        assert k.consolidation.source(ref)["reading"]["web_page"] == saved["web_page"]
        assert {c["activity_id"] for c in confirmed(k)} == {aid} and len(confirmed(k)) == 2
        assert site["requests"] == requests and k.browser.worker is None


class ChangingPage(Controls):
    def __init__(self):
        super().__init__()
        self.body = "周五开放。"
        self.entered, self.release = Event(), Event()
        self.release.set()

    def perform(self, action, observation, control, authorize):
        if action != "capture":
            return super().perform(action, observation, control, authorize)
        authorize()
        self.entered.set()
        assert self.release.wait(8)
        return {"title": "公告", "url": self.binding[0], "text": self.body}


async def test_capture_uses_its_conversation_edge_and_keeps_the_live_binding_out_of_old_quotes(
    kernel,
):
    k = kernel
    k.browser.driver = ChangingPage()
    chat = k.chat.create()["id"]
    send(k, chat, "先到的来信")
    earlier = k.scheduler._claim_batch(chat)
    k.activities.claim(earlier)
    send(k, chat, "稍后才提供新资料")
    saver = await actor(k, chat)
    await configure(k, audience=chat)
    await transfer(k, "activity", saver)
    first = (await call(k, saver, "browser__capture", {})).data
    assert not k.reading.catalog(earlier, "", 0)["items"]
    with pytest.raises(NotFound):
        k.reading.read(earlier, first["asset_id"], 0)
    old = k.reading.read(saver, first["asset_id"], 0)
    await configure(k, "http://localhost/another", audience=chat)
    await transfer(k, "activity", saver)
    other = (await call(k, saver, "browser__capture", {})).data
    assert other["asset_id"] != first["asset_id"] and other["sha256"] == first["sha256"]
    assert other["web_page"]["version"] == 1
    assert k.reading.original(old, chat)["reading"]["web_page"] == first["web_page"]
    assert k.reading.original(old, "@self") == {"redacted": True}
    with k.db.transaction() as tx:
        tx.execute("UPDATE web_pages SET body='不同的正文' WHERE id=?", (first["asset_id"],))
    opened = k.reading.original(old, chat)
    assert not opened["reading"]["original_verified"] and opened["text"] == old["text"]
    assert opened["reading"]["web_page"] == first["web_page"]


async def test_capture_rechecks_lease_and_refuses_to_republish_a_forgotten_edition(kernel):
    k = kernel
    page = k.browser.driver = ChangingPage()
    await configure(k)
    first, second = await actor(k), await actor(k)
    await transfer(k, "activity", first)
    page.release.clear()
    capture = asyncio.create_task(call(k, first, "browser__capture", {}))
    try:
        assert await asyncio.to_thread(page.entered.wait, 3)
        handoff = asyncio.create_task(transfer(k, "activity", second))
        await asyncio.sleep(0)
        assert k.browser.status()["state"] == "switching"
    finally:
        page.release.set()
    assert not (await capture).ok and (await handoff)["owner"] == second
    assert not k.db.rows("SELECT id FROM web_pages")
    record = (await call(k, second, "browser__capture", {})).data
    seen = k.reading.read(second, record["asset_id"], 0)
    assert seen["text"] == page.body
    preview = k.reading.forget_preview(record["asset_id"])
    assert preview["excerpt"] == page.body[:240]
    assert k.reading.forget_personal(record["asset_id"], preview["impact"])["forgotten"]
    assert k.reading.forget_personal(record["asset_id"])["already_forgotten"]
    assert k.consolidation.source(record["asset_id"])["redacted"]
    assert not k.reading.personal(0)["items"]
    fresh = await actor(k)
    await transfer(k, "activity", fresh)
    refused = await call(k, fresh, "browser__capture", {})
    assert not refused.ok and "遗忘" in refused.error
    page.body = "周二开放。"
    current = (await call(k, fresh, "browser__capture", {})).data
    assert current["web_page"]["version"] == 2 and current["asset_id"] != record["asset_id"]
    assert [r["id"] for r in k.reading.personal(0)["items"]] == [current["asset_id"]]


async def interrupted_capture(path, committed):
    k = Kernel(path)
    k.browser.driver = ChangingPage()
    await configure(k)
    aid = await actor(k)
    await transfer(k, "activity", aid)
    if committed:

        def quit_before_reply(*args, **kwargs):
            os._exit(23)

        k.plugins._finish = quit_before_reply
    else:
        save = k.reading.capture_in

        def quit_before_commit(tx, context, data):
            save(tx, context, data)
            os._exit(23)

        k.reading.capture_in = quit_before_commit
    await call(k, aid, "browser__capture", {}, key="interrupted-capture")


@pytest.mark.parametrize("committed", [False, True])
def test_process_loss_resolves_only_the_captured_version_without_revisiting(tmp_path, committed):
    path = tmp_path / "capture"
    result = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), str(path), str(int(committed))],
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 23, result.stderr.decode(errors="replace")
    with closing(Kernel(path)) as k:
        [row] = k.db.rows("SELECT * FROM tool_calls WHERE invocation_key='interrupted-capture'")
        info = k.recovery.inspect(row["work_id"])
        assert row["status"] == info["work"]["status"] == ("succeeded" if committed else "failed")
        assert k.browser.worker is None and not k.models.calls()
        if committed:
            receipt = json.loads(row["result"])["data"]
            with k.db.read() as tx:
                assert receipt == web.capture_receipt(tx, row["id"])
            aid = reading_actor(k)
            assert k.reading.read(aid, receipt["asset_id"], 0)["text"] == "周五开放。"
        else:
            assert not k.reading.personal(0)["items"]
            assert not k.db.rows("SELECT id FROM memory_sources WHERE kind='web_page'")


async def test_chrome_rejects_oversize_rendered_text_without_saving_a_prefix(
    kernel, chrome, calendar
):
    url, site = calendar
    site["paragraphs"] = 8000
    k = kernel
    await configure(k, url)
    aid = await actor(k)
    await transfer(k, "activity", aid)
    preview = await call(k, aid, "browser__observe", {})
    assert preview.ok and len(preview.data["text"]) == 4000
    result = await call(k, aid, "browser__capture", {})
    assert not result.ok and "1 MiB" in result.error
    assert not k.reading.personal(0)["items"] and not k.db.rows("SELECT * FROM web_captures")


if __name__ == "__main__":
    asyncio.run(interrupted_capture(Path(sys.argv[1]), bool(int(sys.argv[2]))))
