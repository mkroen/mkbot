import base64
import io
import json
from contextlib import closing
from datetime import timedelta
from functools import partial

import httpx
import pytest
from PIL import Image
from test_api import client as client
from test_conversation_history import invoke
from test_curiosity import actor, question, record_reply
from test_internal_chat import png
from test_model_gateway import PRICES, ScriptedProvider, answer
from test_reading import confirmed, last_tool, send
from test_scheduler import enable, setting

from mkbot.assets.model_media import IMAGE_FORMAT
from mkbot.domain.errors import NotFound
from mkbot.memory.contracts import MemoryProposal
from mkbot.models.http_chat import ChatCompletionProvider
from mkbot.plugins.contracts import ToolResult
from mkbot.runtime.kernel import Kernel
from mkbot.runtime.recovery import WorkResolution


def assign_vision(k, *, http=False):
    roles = k.config.get("models")["content"]["roles"]
    roles["eyes"] = [
        {"provider": "native", "model": "text-only", "prices": PRICES},
        {"provider": "native", "model": "vision-route", "supports_images": True, "prices": PRICES},
    ]
    setting(
        k,
        "models",
        roles=roles,
        task_roles={"vision": "eyes"},
        providers={"native": {"base_url": "https://fixture.invalid/v1"}} if http else {},
    )


async def test_private_shelf_photo_survives_chat_and_restart_with_verifiable_sources(
    tmp_path, clock, monkeypatch
):
    path = tmp_path / "photo"
    visual_calls = []
    pixels = png()

    def respond(request):
        payload = json.loads(request.content)
        parts = payload["messages"][-1]["content"]
        assert payload["model"] == "vision-route" and "tools" not in payload
        assert parts[0]["text"] == "卡片的底色是什么？"
        assert base64.b64decode(parts[1]["image_url"]["url"].split(",")[1]) == pixels
        visual_calls.append(1)
        return httpx.Response(
            200,
            json={
                "model": "vision-served",
                "choices": [
                    {
                        "message": {"content": '{"observation":"卡片底色为红色。"}'},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 23, "completion_tokens": 12},
            },
        )

    monkeypatch.setattr(
        "mkbot.models.gateway.ChatCompletionProvider",
        partial(ChatCompletionProvider, transport=httpx.MockTransport(respond)),
    )
    with closing(Kernel(path, clock)) as k:
        planner = ScriptedProvider()
        enable(k, planner, debounce_seconds=0)
        assign_vision(k, http=True)
        chat = k.chat.create()["id"]
        task = question(
            k, clock, question="卡片底色是什么？", due_at=clock.now() + timedelta(days=1)
        )
        clock.advance(seconds=86400)
        photo = k.assets.store("@self", "样卡.pdf", pixels, personal_reading=True)

        async def choose():
            assert last_tool(planner)["data"]["items"][0]["id"] == photo["id"]
            assert not any(m.images for m in planner.requests[-1].messages)
            return invoke(
                "reader__read", {"asset_id": photo["id"], "image_question": "卡片的底色是什么？"}
            )

        async def interrupt():
            receipt = last_tool(planner)
            assert receipt["data"]["observation"] == "卡片底色为红色。"
            send(k, chat, "现在方便吗？")
            return record_reply(
                task, statement="样卡底色为红色。", source_refs=[receipt["source_ref"]]
            )

        planner.steps.extend([invoke("reader__list", {}), choose, interrupt])
        first = await k.scheduler.step()
        assert first["result"]["yielded"] == "new_messages", first
        (call,) = confirmed(k)
        record = ToolResult.model_validate_json(call["result"])
        data = record.data
        assert data["format"] == IMAGE_FORMAT and "start" not in data and "text" not in data
        assert (data["role"], data["model"], data["served_model"]) == (
            "eyes",
            "vision-route",
            "vision-served",
        )
        assert data["sha256"] == photo["sha256"] and data["origin_ref"] == photo["source_ref"]
        ref = "tool:" + call["id"]

    with closing(Kernel(path, clock)) as k:
        planner = ScriptedProvider()

        async def greet():
            messages = planner.requests[-1].messages
            assert not any(
                m.images or photo["id"] in m.content or "样卡" in m.content or "红色" in m.content
                for m in messages
            )
            return answer("方便。")

        planner.steps.append(greet)
        k.models.register("primary", planner)
        clock.advance(seconds=2)
        assert (await k.scheduler.step())["result"]["status"] == "completed"
        clock.advance(seconds=2)
        resumed = await k.scheduler.step()
        assert resumed["activity_id"] == first["activity_id"]
        saved = k.curiosity.get(task["id"])
        assert saved["state"] == "resolved" and ref in saved["resolution"]["source_refs"]
        assert len(confirmed(k)) == len(visual_calls) == 1
        assert k.db.rows("SELECT id FROM model_calls WHERE role='eyes'") == [
            {"id": data["model_call_id"]}
        ]
        assert k.reading.image_preview(ref) == ("image/png", pixels)
        assert k.reading.image_preview(photo["source_ref"]) == ("image/png", pixels)
        assert k.consolidation.source(ref)["text"] == data["observation"]
        other = actor(k, chat)
        assert k.reading.original(data, chat) == {"redacted": True}
        assert not k.reading.catalog(other, "", 0)["items"]
        with pytest.raises(NotFound):
            k.reading.read(other, photo["id"], None)
        private = actor(k)
        (entry,) = k.reading.catalog(private, "", 0)["items"]
        assert entry["reading_format"] == "image" and "position" not in entry
        with pytest.raises((ValueError, NotFound)):
            k.reading.cite(private, ref, data["observation"], None)
        with k.db.read() as tx:
            passages = k.reading.referenced_passages_in(tx, private, {ref})
            (old,) = k.curiosity._previous_readings([ref], passages)
            assert old["observation"] == data["observation"] and "start" not in old
            assert k.reading.referenced_passages_in(tx, other, {ref}) == {ref: None}
        with k.db.transaction() as tx:
            tx.execute(
                "UPDATE tool_calls SET status='unknown',result=NULL WHERE id=?", (call["id"],)
            )
            tx.execute("UPDATE work SET status='unknown' WHERE id=?", (call["work_id"],))

        def resolve(result):
            return k.recovery.resolve(
                call["work_id"],
                WorkResolution(outcome="succeeded", detail="核对看图记录", tool_result=result),
            )

        with pytest.raises(ValueError, match="模型对原图"):
            resolve(ToolResult(data=data | {"observation": "另一张照片"}))
        resolve(record)
        memory = k.memory.propose(
            MemoryProposal(kind="fact", subjects=["样卡"], content="卡片记录", source_refs=[ref]),
            operator=True,
        )
        assert photo["source_ref"] in memory["scope_refs"] and memory["use_scope"] == ["@self"]
        k.memory.forget(memory["id"], memory["revision"])
        for original in (ref, photo["source_ref"]):
            assert k.consolidation.source(original)["redacted"]
            with pytest.raises(NotFound):
                k.reading.image_preview(original)
        assert not k.reading.personal(0)["items"]


@pytest.mark.parametrize("result", [None, '{"observation":"  "}', '{"text":"捏造的内容"}'])
async def test_unavailable_or_unreadable_picture_produces_no_evidence(kernel, clock, result):
    k = kernel
    asset = k.assets.store("@self", "图片.png", png(), personal_reading=True)
    planner = ScriptedProvider(
        invoke("reader__read", {"asset_id": asset["id"]}), answer("无法核对")
    )
    enable(k, planner)
    if result is not None:
        assign_vision(k)
        k.models.register("native", ScriptedProvider(answer(result)))
    question(k, clock)
    await k.scheduler.step()
    receipt = last_tool(planner)
    assert not receipt["ok"] and not receipt.get("source_ref")
    assert not confirmed(k)
    assert len(k.db.rows("SELECT id FROM model_calls WHERE role='eyes'")) == int(result is not None)


def test_shelf_rejects_animation_and_nonvisual_positions(kernel):
    buf = io.BytesIO()
    red, blue = (Image.new("RGB", (4, 4), c) for c in ("red", "blue"))
    red.save(buf, "GIF", save_all=True, append_images=[blue], duration=200)
    with pytest.raises(ValueError, match="静态图片"):
        kernel.assets.store("@self", "两帧.gif", buf.getvalue(), personal_reading=True)
    image = kernel.assets.store("@self", "样卡.xlsx", png(), personal_reading=True)
    book = kernel.assets.store("@self", "笔记.txt", b"notes", personal_reading=True)
    private = actor(kernel)
    with pytest.raises(ValueError, match="整张"):
        kernel.reading.read(private, image["id"], 12)
    with pytest.raises(ValueError, match="静态图片"):
        kernel.reading.read(private, book["id"], None, image_question="看到了什么？")
    with pytest.raises(ValueError, match="XLSX"):
        kernel.reading.workbook(private, image["id"], None, "", 0)


async def test_same_picture_is_one_source_and_repeat_guard_ignores_call_ids(kernel, clock):
    k = kernel
    photo = k.assets.store("@self", "一号样卡.png", png(), personal_reading=True)
    copy = k.assets.store("@self", "同一张样卡.png", png(), personal_reading=True)
    planner = ScriptedProvider(
        *(invoke("reader__read", {"asset_id": item["id"]}) for item in (photo, copy, photo)),
        answer("核对结束"),
    )
    enable(k, planner)
    assign_vision(k)
    k.models.register(
        "native", ScriptedProvider(*(answer('{"observation":"红色"}') for _ in range(3)))
    )
    question(k, clock)
    await k.scheduler.step()
    calls = k.db.rows(
        "SELECT id,activity_id,invocation_key FROM tool_calls WHERE tool='reader__read' "
        "AND status='succeeded' ORDER BY rowid"
    )
    assert len(calls) == 3
    refs = ["tool:" + call["id"] for call in calls]
    with k.db.read() as tx:
        assert (
            k.reading.question_repetitions_in(
                tx, calls[2]["activity_id"], calls[2]["invocation_key"]
            )
            == 2
        )
        assert not k.reading.has_new_sources_in(tx, refs[1:], refs[:1])
        assert len(k.memory.independent_roots_in(tx, refs)) == 1


def test_original_image_api_checks_scope_bytes_and_forgetting(client):
    k = client.app.state.kernel
    photo = client.post("/api/reading/materials?name=card.png", content=png()).json()
    ref = k.assets.get(photo["id"])["source_ref"]
    path = "/api/reading/image/" + ref
    assert client.get(path, headers={"Authorization": ""}).status_code == 401
    res = client.get(path)
    assert res.content == png() and res.headers["content-type"] == "image/png"
    assert "no-store" in res.headers["cache-control"]
    memory = k.memory.propose(
        MemoryProposal(kind="fact", subjects=["self"], content="样卡", source_refs=[ref]),
        operator=True,
    )
    owner = f"/api/originals/memory/{memory['id']}/{ref}"
    query = {"audience": "@self", "revision": memory["revision"], "view": "image"}
    assert client.get(owner, params=query).content == png()
    assert client.get(owner, params=query | {"audience": "private:bob"}).status_code == 404
    disk = k.assets.root / photo["id"]
    disk.write_bytes(b"changed")
    assert client.get(path).status_code == 409
    disk.write_bytes(png())
    k.memory.forget(memory["id"], memory["revision"])
    assert client.get(path).status_code == client.get(owner, params=query).status_code == 404
