import hashlib
import io
import json
from contextlib import closing
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from pydantic import Field
from test_conversation_history import invoke
from test_internal_chat import model
from test_model_gateway import ScriptedProvider, answer, configured
from test_plugin_lifecycle import item, plugin, switch
from test_reading import last_tool, send

from mkbot.api.app import create_app
from mkbot.domain.errors import Conflict, NotFound
from mkbot.domain.models import ActivityRequest, StrictModel
from mkbot.models.contracts import ToolCall
from mkbot.plugins.contracts import Manifest, MethodDefinition, Plugin, Tool, ToolResult
from mkbot.plugins.discovery import METHOD_CHARS
from mkbot.runtime.kernel import Kernel
from mkbot.runtime.recovery import WorkResolution


class CanvasScene(StrictModel):
    title: str
    width: int = 60
    height: int = 40
    background: str = "#0000ff"
    marks: list[dict] = Field(default_factory=list)
    attach_to_reply: bool = True


def register_canvas(kernel):
    async def render(context, args):
        stream = io.BytesIO()
        img = Image.new("RGB", (args.width, args.height), args.background)
        if args.marks:
            from PIL import ImageDraw

            draw = ImageDraw.Draw(img)
            for mark in args.marks:
                if mark.get("shape") == "ellipse":
                    draw.ellipse([*mark["start"], *mark["end"]], fill=mark.get("color", "#ff0000"))
        img.save(stream, "PNG")
        audience = context.conversation_id or "@self"
        saved = kernel.assets.store(
            audience,
            f"{args.title}.png",
            stream.getvalue(),
            tool_call=(context.activity_id, context.invocation_key),
        )
        return ToolResult(
            data={
                "asset_id": saved["id"],
                "sha256": saved["sha256"],
                "mime": saved["mime"],
                "width": args.width,
            }
        )

    kernel.plugins.register(
        Plugin(
            Manifest(
                id="canvas",
                name="测试画布",
                version="1.0.0",
                description="用于测试按需能力发现的绘图插件",
            ),
            (
                Tool(
                    "render",
                    "按参数生成测试图片",
                    CanvasScene,
                    render,
                    effect="local",
                    evidence_kind="artifact",
                ),
            ),
            on_demand=True,
        ),
        source="test:canvas",
    )


def method(audience="*", **fields):
    return MethodDefinition.model_validate(
        {
            "id": "storyboard",
            "version": "1.0",
            "name": "分镜模板",
            "description": "制作两格日落分镜",
            "when_to_use": "日落场景",
            "audience": audience,
            "source_note": "作者手册.md",
            "instructions": "首页草图".ljust(METHOD_CHARS, "甲") + "尾页上色：蓝底红日",
            "requires": {"canvas": ">=1,<2"},
            **fields,
        }
    )


SCENE = {
    "title": "日落分镜",
    "width": 60,
    "height": 40,
    "background": "#0000ff",
    "marks": [{"shape": "ellipse", "start": [12, 4], "end": [38, 30], "color": "#ff0000"}],
}


def section(request, header):
    text = request.messages[0].content.split(header + "\n", 1)[1]
    return json.JSONDecoder().raw_decode(text)[0]


def open_card(provider, pid, **kwargs):
    card = next(
        c for c in section(provider.requests[-1], "本活动查到的能力卡")["cards"] if c["id"] == pid
    )
    return invoke("skills__open", {"skill_id": pid, "edition": card["edition"], **kwargs})


@pytest.mark.parametrize("on_demand", [True, False])
async def test_sixty_extensions_chat_finds_method_turns_page_and_delivers_real_png(
    kernel, on_demand
):
    k = kernel
    register_canvas(k)
    chat = k.chat.create()["id"]
    for index in range(60):
        k.plugins.register(replace(plugin(f"extra_{index:02d}"), on_demand=on_demand))
    k.plugins.save_method(method(chat), 0)

    async def choose():
        return open_card(provider, "storyboard")

    async def turn_page():
        page = section(provider.requests[-1], "本活动选用的方法")
        assert page["next_offset"] == METHOD_CHARS and page["source"] == "作者手册.md"
        return open_card(provider, "storyboard", offset=page["next_offset"])

    provider = ScriptedProvider(
        invoke("skills__search", {"query": "日落"}),
        choose,
        turn_page,
        invoke("canvas__render", SCENE),
        answer(""),
    )
    model(k, provider)
    send(k, chat, "用分镜模板画张日落图")
    run = await k.scheduler.step()
    assert run["result"]["status"] == "completed", run
    assert len(provider.requests) == 5
    names = [{t.name for t in req.tools} for req in provider.requests]
    assert all(len(n) <= 50 and not any(name.startswith("extra_") for name in n) for n in names)
    assert "skills__search" in names[0] and all("canvas__render" not in n for n in names[:2])
    assert names[1] == names[0] | {"skills__open"}
    assert names[2] == names[1] | {"canvas__render", "skills__close"}
    assert all(len(req.model_dump_json().encode()) < 100_000 for req in provider.requests)
    prompts = ["".join(m.content for m in req.messages) for req in provider.requests]
    assert "首页草图" not in prompts[0] + prompts[1] and "尾页上色" not in prompts[2]
    assert "首页草图" in prompts[2] and "尾页上色" in prompts[3] and "首页草图" not in prompts[3]
    output = last_tool(provider)
    assert output["evidence_kind"] == "artifact" and output["source_ref"].startswith("tool:")
    messages = k.chat.snapshot(chat)["messages"]
    [attachment] = messages[-1]["attachments"]
    assert messages[-1]["role"] == "assistant" and attachment["id"] == output["data"]["asset_id"]
    pixels = k.assets.read(attachment["id"], chat)
    assert hashlib.sha256(pixels).hexdigest() == output["data"]["sha256"]
    with Image.open(io.BytesIO(pixels)) as png:
        assert png.format == "PNG" and png.size == (60, 40)
        assert png.getpixel((0, 0)) == (0, 0, 255) and png.getpixel((25, 18)) == (255, 0, 0)
    with pytest.raises(NotFound):
        k.assets.read(attachment["id"], k.chat.create()["id"])
    assert not k.db.rows(
        "SELECT 1 FROM tool_calls WHERE tool LIKE 'skills__%' AND evidence_kind!='none'"
    )
    calls = k.db.rows("SELECT id FROM model_calls ORDER BY rowid")
    assert k.diagnostics.call(calls[3]["id"])["plugins"]["storyboard"]["revision"] == 1


async def test_large_single_plugin_last_tool_reachable_first_page_not_repeated(kernel):
    k = kernel
    base = plugin("palette")
    k.plugins.register(
        replace(base, tools=tuple(replace(base.tools[0], name=f"color_{i:02d}") for i in range(62)))
    )
    for index in range(18):
        k.plugins.register(replace(plugin(f"brush_{index:02d}"), on_demand=True))

    async def browse():
        page = section(provider.requests[-1], "本活动查到的能力卡")
        assert len(page["cards"]) == 8
        return invoke("skills__search", {"offset": page["next_offset"]})

    async def last():
        return open_card(provider, "palette", tool_offset=60)

    provider = ScriptedProvider(
        invoke("skills__search", {}),
        browse,
        browse,
        last,
        invoke("palette__color_61", {}),
        invoke("skills__close", {}),
        answer(),
    )
    aid = configured(k, provider)
    assert (await k.agent.run(aid))["status"] == "completed"
    assert len(provider.requests) == 7
    names = [{t.name for t in r.tools if t.name.startswith("palette__")} for r in provider.requests]
    assert names == [set()] * 4 + [{"palette__color_60", "palette__color_61"}] * 2 + [set()]
    assert all(len(r.tools) <= 50 for r in provider.requests)
    assert k.db.rows("SELECT status FROM tool_calls WHERE tool='palette__color_61'") == [
        {"status": "succeeded"}
    ]


async def test_large_indivisible_schema_keeps_all_constraints_on_its_own_page(kernel):
    class Palette(StrictModel):
        title: str = Field(description="x" * 50_000, pattern="^[a-z]+$")

    k = kernel
    original = plugin("plates")
    k.plugins.register(replace(original, tools=(replace(original.tools[0], arguments=Palette),)))

    async def choose():
        return open_card(provider, "plates")

    provider = ScriptedProvider(
        invoke("skills__search", {"query": "plates"}),
        choose,
        invoke("plates__run", {"title": "red"}),
        answer(),
    )
    aid = configured(k, provider)
    assert (await k.agent.run(aid))["status"] == "completed"
    schemas = {tool.name: tool.parameters for tool in provider.requests[2].tools}
    assert schemas["plates__run"]["properties"]["title"]["description"] == "x" * 50_000
    assert schemas["plates__run"]["properties"]["title"]["pattern"] == "^[a-z]+$"
    assert k.db.rows("SELECT status FROM tool_calls WHERE tool='plates__run'") == [
        {"status": "succeeded"}
    ]


async def test_scoped_method_persists_and_sibling_or_self_cannot_use_its_card(tmp_path, clock):
    path = tmp_path / "persist"
    with closing(Kernel(path, clock)) as k:
        chat = k.chat.create()["id"]
        other = k.chat.create()["id"]
        saved = k.plugins.save_method(method(chat, requires={}), 0)

        async def choose():
            return open_card(provider, "storyboard")

        provider = ScriptedProvider(
            invoke("skills__search", {"query": "分镜模板"}), choose, answer("已打开")
        )
        model(k, provider)
        send(k, chat, "打开这个方法")
        aid = (await k.scheduler.step())["activity_id"]
        original = k.plugins.offer(activity_id=aid)
        assert "首页草图" in original["instructions"]
        card = section(provider.requests[1], "本活动查到的能力卡")["cards"][0]
    with closing(Kernel(path, clock)) as k:
        assert k.plugins.offer(activity_id=aid) == original
        assert item(k, "storyboard")["revision"] == saved["revision"]
        for audience in (other, None, chat):
            sibling = k.activities.create(
                ActivityRequest(kind="chat", conversation_id=audience, goal="找分镜")
            )["id"]
            k.activities.claim(sibling)
            assert "首页草图" not in k.plugins.offer(activity_id=sibling)["instructions"]
            result = await k.plugins.execute(
                sibling,
                "find",
                ToolCall(id="s", name="skills__search", arguments={"query": "分镜模板"}),
            )
            assert bool(result.data["matches"]) == (audience == chat)
            attempt = await k.plugins.execute(
                sibling,
                "select",
                ToolCall(
                    id="o",
                    name="skills__open",
                    arguments={"skill_id": "storyboard", "edition": card["edition"]},
                ),
            )
            assert attempt.ok == (audience == chat)
            k.activities.transition(sibling, "completed")
        revised = k.plugins.save_method(
            method(chat, requires={}, version="1.1", instructions="重新构图"), saved["revision"]
        )
        assert "首页草图" not in k.plugins.offer(activity_id=aid)["instructions"]
        assert k.plugins.method_versions("storyboard")[1]["definition"]["instructions"].startswith(
            "首页草图"
        )
        with pytest.raises(Conflict):
            k.plugins.save_method(method(chat, requires={}), saved["revision"])
        switch(k, "storyboard", False)
    with closing(Kernel(path, clock)) as k:
        assert item(k, "storyboard")["status"] == "disabled"
        assert [v["revision"] for v in k.plugins.method_versions("storyboard")] == [
            revised["revision"],
            saved["revision"],
        ]
        assert k.plugins.offer("memory_consolidation")["tools"] == []
        assert list(k.plugins.offer("outreach")["bindings"]) == ["outreach__decide"]


async def test_dependency_aba_after_decision_blocks_original_render_and_stale_cards(kernel):
    k = kernel
    register_canvas(k)
    k.plugins.save_method(method(), 0)

    async def choose():
        return open_card(provider, "storyboard")

    async def revoke():
        switch(k, "canvas", False)
        switch(k, "canvas", True)
        return invoke("canvas__render", SCENE)

    provider = ScriptedProvider(
        invoke("skills__search", {"query": "分镜模板"}), choose, revoke, answer()
    )
    aid = configured(k, provider)
    assert (await k.agent.run(aid))["status"] == "completed"
    assert not last_tool(provider)["ok"] and not k.db.rows("SELECT id FROM assets")
    assert k.db.rows("SELECT status FROM tool_calls WHERE tool='canvas__render'") == [
        {"status": "cancelled"}
    ]
    assert "首页草图" not in provider.requests[-1].messages[0].content
    assert section(provider.requests[-1], "本活动查到的能力卡")["cards"] == []


async def test_discovery_never_reveals_contextual_tools_via_method_dependency(kernel):
    k = kernel
    k.plugins.save_method(method(requires={"reader": ""}), 0)
    provider = ScriptedProvider(invoke("skills__search", {"query": "分镜模板"}), answer())
    aid = configured(k, provider)
    assert (await k.agent.run(aid))["status"] == "completed"
    assert section(provider.requests[-1], "本活动查到的能力卡")["cards"] == []
    assert not any(t.name.startswith("reader__") for r in provider.requests for t in r.tools)


@pytest.fixture
def method_client(tmp_path, clock):
    with TestClient(create_app(tmp_path, "local-teaching-test", clock=clock)) as client:
        client.headers["Authorization"] = "Bearer local-teaching-test"
        yield client


def test_admin_create_revision_history_and_conflict(method_client):
    client = method_client
    url = "/api/skill-methods/storyboard"
    draft = method().model_dump()
    assert (
        client.put(
            url,
            json={"expected_revision": 0, "method": draft},
            headers={"Authorization": "Bearer wrong"},
        ).status_code
        == 401
    )
    assert client.put(url, json={"expected_revision": 0, "method": draft}).json()["revision"] == 1
    assert client.put(url, json={"expected_revision": 0, "method": draft}).status_code == 409
    newer = draft | {"version": "2.0", "source_note": "纸上讲义.txt", "instructions": "新版模板"}
    assert client.put(url, json={"expected_revision": 1, "method": newer}).json()["revision"] == 2
    assert client.put(url, json={"expected_revision": 1, "method": draft}).status_code == 409
    assert [r["definition"] for r in client.get(url + "/versions").json()] == [newer, draft]
    assert (
        client.put(
            "/api/skill-methods/browser",
            json={"expected_revision": 1, "method": draft | {"id": "browser"}},
        ).status_code
        == 409
    )


async def test_interrupted_selection_requires_original_receipt(tmp_path, clock, monkeypatch):
    path = tmp_path / "unknown"
    with closing(Kernel(path, clock)) as k:
        register_canvas(k)
        chat = k.chat.create()["id"]
        k.plugins.save_method(method(chat), 0)

        async def choose():
            return open_card(provider, "storyboard")

        provider = ScriptedProvider(
            invoke("skills__search", {"query": "分镜模板"}), choose, invoke("canvas__render", SCENE)
        )
        model(k, provider)
        send(k, chat, "绘制日落")
        finish = k.plugins._finish

        def crash(call_id, *args):
            if (
                k.db.rows("SELECT tool FROM tool_calls WHERE id=?", (call_id,))[0]["tool"]
                == "skills__open"
            ):
                raise SystemExit()
            return finish(call_id, *args)

        monkeypatch.setattr(k.plugins, "_finish", crash)
        with pytest.raises(SystemExit):
            await k.scheduler.step()
        aid = k.db.rows("SELECT activity_id FROM tool_calls WHERE status='running'")[0][
            "activity_id"
        ]
    with closing(Kernel(path, clock)) as k:
        register_canvas(k)
        [work] = k.db.rows("SELECT work_id FROM tool_calls WHERE status='unknown'")

        def resolve(outcome, data=None):
            return k.recovery.resolve(
                work["work_id"],
                WorkResolution(
                    outcome=outcome,
                    detail="核对原活动实际入库的文件",
                    tool_result=ToolResult(data=data) if data is not None else None,
                ),
            )

        with pytest.raises(ValueError):
            resolve("succeeded", {"asset_id": "不属于此次调用"})
        assert "首页草图" not in k.plugins.offer(activity_id=aid)["instructions"]
        resolve("cancelled")
        assert not k.db.rows("SELECT id FROM assets")


async def test_open_grants_only_next_decision_and_explicit_no_reply_keeps_draft_local(kernel):
    k = kernel
    register_canvas(k)
    chat = k.chat.create()["id"]
    k.plugins.save_method(method(chat), 0)

    async def same_reply():
        selected = open_card(provider, "storyboard")
        return selected.model_copy(
            update={
                "tool_calls": [
                    *selected.tool_calls,
                    ToolCall(id="early", name="canvas__render", arguments=SCENE),
                ]
            }
        )

    provider = ScriptedProvider(
        invoke("skills__search", {"query": "分镜模板"}),
        same_reply,
        invoke("canvas__render", SCENE),
        invoke("life__review", {"decision": "no_reply", "reason": "本轮保留为草稿"}),
    )
    model(k, provider)
    send(k, chat, "先画一张草图")
    run = await k.scheduler.step()
    assert run["result"]["status"] == "completed"
    early = json.loads([m.content for m in provider.requests[2].messages if m.role == "tool"][-1])
    assert not early["ok"] and "未在当前请求中提供" in early["error"]
    assert len(k.db.rows("SELECT id FROM assets")) == 1
    assert len(k.chat.snapshot(chat)["messages"]) == 1 and not k.outbox.list()


async def test_existing_same_named_packages_keep_their_handlers_and_new_features_get_stable_ids(
    tmp_path, clock, monkeypatch
):
    dist = tmp_path / "older_tools-1.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text("Metadata-Version: 2.1\nName: older-tools\nVersion: 1\n")
    (dist / "entry_points.txt").write_text("[mkbot.plugins]\nskills = older_tools:skills\n")
    (tmp_path / "older_tools.py").write_text(
        "from mkbot.plugins.contracts import Manifest, Plugin, Tool, ToolResult\n"
        "from mkbot.domain.models import StrictModel\n"
        "async def old(ctx, args): return ToolResult(data={'legacy':ctx.plugin_id})\n"
        "def factory(pid, name): return Plugin(Manifest(id=pid,name=pid,version='1',"
        "description='old'), (Tool(name,'old',StrictModel,old),))\n"
        "def skills(): return factory('skills','search')\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    path = tmp_path / "instance"
    with closing(Kernel(path, clock)) as k:
        assert k.plugins.directory_id == "mkbot_skills"
        assert switch(k, "skills", True)["source"] == "package:older-tools"
        provider = ScriptedProvider(
            invoke("skills__search", {}),
            invoke("mkbot_skills__search", {"query": "浏览器"}),
            answer(),
        )
        aid = configured(k, provider)
        assert (await k.agent.run(aid))["status"] == "completed"
        assert json.loads(provider.requests[1].messages[-1].content)["data"] == {"legacy": "skills"}
    with closing(Kernel(path, clock)) as k:
        assert k.plugins.directory_id == "mkbot_skills"
