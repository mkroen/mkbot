"""Step 5 离线验证：Octopus 角色手记、精简自然提示词、视频关键帧识读与自主浏览器。"""

from __future__ import annotations

import base64
import io
import subprocess
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from test_internal_chat import model, png
from test_model_gateway import ScriptedProvider, answer
from test_scheduler import setting

from mkbot.api.app import create_app
from mkbot.assets import video
from mkbot.browser.policy import BrowserSettings, search_url, validate_url
from mkbot.channels.internal import ChatMessage
from mkbot.domain.models import ActivityRequest
from mkbot.models.contracts import ToolCall


class MockNavDriver:
    supports_navigation = True

    def __init__(self):
        self.binding = None
        self.allow_cross_origin = False
        self.history: list[str] = []
        self.current_url = ""
        self.typed: list[tuple[int, str, bool]] = []
        self.scroll_y = 0

    def open(self, url, audience, visible, *, allow_cross_origin=False):
        self.binding = (url, audience, bool(visible))
        self.allow_cross_origin = bool(allow_cross_origin)
        self.current_url = url
        self.history = [url]

    def close(self):
        self.binding = None
        self.allow_cross_origin = False

    def check(self):
        if not self.binding:
            raise RuntimeError("closed")

    def navigate(self, url, authorize):
        self.check()
        authorize()
        self.current_url = url
        self.history.append(url)
        return url

    def go_back(self, authorize):
        self.check()
        authorize()
        if len(self.history) > 1:
            self.history.pop()
            self.current_url = self.history[-1]
        return self.current_url

    def screenshot(self, full_page, authorize):
        self.check()
        authorize()
        return png(), self.current_url, "Mock Page"

    def perform(
        self,
        action,
        observation,
        control,
        authorize,
        *,
        text_input=None,
        scroll_delta=0,
        submit=False,
    ):
        self.check()
        authorize()
        if action == "observe":
            return {
                "url": self.current_url,
                "title": f"Title:{self.current_url}",
                "text": f"Page content at {self.current_url} (scroll={self.scroll_y})",
                "scroll_y": self.scroll_y,
                "scroll_height": 2400,
                "controls": [
                    {"control": 1, "kind": "input:text", "label": "搜索框"},
                    {"control": 2, "kind": "button", "label": "提交"},
                ],
            }
        if action == "type":
            self.typed.append((control, text_input, submit))
            return {"typed": True}
        if action == "scroll":
            self.scroll_y = max(0, self.scroll_y + scroll_delta)
            return {"scrolled": True, "scroll_y": self.scroll_y, "scroll_height": 2400}
        return {"clicked": True}


def tiny_mp4() -> bytes:
    """用随包 ffmpeg 生成一段 1.2 秒的纯色小 MP4，离线不依赖外部素材。"""
    from imageio_ffmpeg import get_ffmpeg_exe

    with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as tmp:
        out = Path(tmp.name)
    try:
        res = subprocess.run(
            [
                get_ffmpeg_exe(),
                "-y",
                "-nostdin",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=c=blue:s=160x120:d=1.2:r=10",
                "-c:v",
                "mpeg4",
                "-pix_fmt",
                "yuv420p",
                str(out),
            ],
            capture_output=True,
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert res.returncode == 0, res.stderr.decode("utf-8", errors="replace")
        return out.read_bytes()
    finally:
        out.unlink(missing_ok=True)


async def test_octopus_journal_continuity_and_privacy_isolation(kernel, clock):
    k = kernel
    idle1 = k.activities.create(ActivityRequest(kind="idle", goal="睡前整理", origin="autonomous"))[
        "id"
    ]
    k.activities.claim(idle1)
    write_res = await k.plugins.execute(
        idle1,
        "w1",
        ToolCall(
            id="c1",
            name="journal__write",
            arguments={
                "kind": "wakeup_note",
                "title": "醒后看天文新闻",
                "content": "记得查一下下周流星雨的观测时间。",
                "tags": ["天文", "兴趣"],
            },
        ),
    )
    assert write_res.ok
    note_id = write_res.data["id"]
    assert write_res.data["status"] == "open"

    list_res = await k.plugins.execute(
        idle1, "l1", ToolCall(id="c2", name="journal__list", arguments={"status": "open"})
    )
    assert list_res.ok and len(list_res.data["items"]) == 1
    k.activities.transition(idle1, "completed")

    # 下一次自主空闲活动自动看到自己留给醒后自己的手记
    idle2 = k.activities.create(
        ActivityRequest(kind="idle", goal="醒来后自由活动", origin="autonomous")
    )["id"]
    k.activities.claim(idle2)
    prompts = k.context.build(k.activities.get(idle2))
    journal_msg = next(
        (m.content for m in prompts if m.content.startswith("我的手记与未完之事：\n")), None
    )
    assert journal_msg is not None and "下周流星雨" in journal_msg

    # 私人手记绝对不泄漏到外部聊天会话，聊天会话也无法调用手记工具
    chat = k.chat.create("闲聊")["id"]
    chat_act = k.activities.create(
        ActivityRequest(kind="chat", goal="回答消息", conversation_id=chat)
    )["id"]
    k.activities.claim(chat_act)
    chat_prompts = k.context.build(k.activities.get(chat_act))
    assert not any("我的手记与未完之事" in m.content for m in chat_prompts)
    assert "下周流星雨" not in "\n".join(m.content for m in chat_prompts)

    # 完成后可以结案
    done_res = await k.plugins.execute(
        idle2,
        "r1",
        ToolCall(
            id="c3",
            name="journal__resolve",
            arguments={"note_id": note_id, "status": "done", "closing_note": "已经查完时间"},
        ),
    )
    assert done_res.ok and done_res.data["status"] == "done"


def test_journal_http_api_crud(tmp_path, clock):
    token = "test-journal-admin-token"
    with TestClient(create_app(tmp_path, token, clock=clock)) as client:
        headers = {"Authorization": f"Bearer {token}"}
        assert client.get("/api/journal").status_code == 401
        created = client.post(
            "/api/journal",
            headers=headers,
            json={"kind": "thread", "title": "学做咖啡", "content": "想试试手冲水温 90 度"},
        )
        assert created.status_code == 201
        nid = created.json()["id"]
        listed = client.get("/api/journal", headers=headers, params={"status": "open"})
        assert listed.status_code == 200 and len(listed.json()) == 1
        resolved = client.post(
            f"/api/journal/{nid}/resolve",
            headers=headers,
            json={"note_id": nid, "status": "done", "closing_note": "试过了很香"},
        )
        assert resolved.status_code == 200 and resolved.json()["status"] == "done"
        deleted = client.delete(f"/api/journal/{nid}", headers=headers)
        assert deleted.status_code == 200 and deleted.json()["deleted"] is True


def test_browser_url_policy_and_search_builder():
    cfg = BrowserSettings(allowed_domains=["example.com"], blocked_domains=["bad.example.com"])
    assert validate_url("https://docs.example.com/guide", cfg) == "https://docs.example.com/guide"
    with pytest.raises(ValueError, match="http"):
        validate_url("file:///etc/passwd", cfg)
    with pytest.raises(ValueError, match="账号密码"):
        validate_url("https://user:pass@example.com/", cfg)
    with pytest.raises(ValueError, match="禁止"):
        validate_url("https://bad.example.com/x", cfg)
    with pytest.raises(ValueError, match="允许"):
        validate_url("https://other.org/", cfg)
    assert "bing.com/search?q=python+async" in search_url("python async", "bing")
    assert "duckduckgo.com" in search_url("mkbot", "duckduckgo")


async def test_autonomous_browser_goto_search_type_scroll_back_and_screenshot(kernel):
    k = kernel
    driver = k.browser.driver = MockNavDriver()
    chat = k.chat.create("帮我查资料")["id"]
    aid = k.activities.create(
        ActivityRequest(kind="chat", goal="上网查资料并截图", conversation_id=chat)
    )["id"]
    k.activities.claim(aid)
    cards = (
        await k.plugins.execute(
            aid, "find", ToolCall(id="s1", name="skills__search", arguments={"query": "浏览器"})
        )
    ).data
    edition = dict(cards["matches"])["browser"]
    assert (
        await k.plugins.execute(
            aid,
            "open",
            ToolCall(
                id="s2", name="skills__open", arguments={"skill_id": "browser", "edition": edition}
            ),
        )
    ).ok

    # 1. 自主打开网页
    view = await k.plugins.execute(
        aid,
        "g1",
        ToolCall(id="c1", name="browser__goto", arguments={"url": "https://example.com/news"}),
    )
    assert view.ok and view.data["url"] == "https://example.com/news"
    assert len(view.data["controls"]) == 2

    # 2. 在输入框输入并提交
    typed = await k.plugins.execute(
        aid,
        "t1",
        ToolCall(
            id="c2",
            name="browser__type",
            arguments={
                "revision": view.data["revision"],
                "observation": view.data["observation"],
                "control": 1,
                "text": "Octopus Initiative",
                "submit": True,
            },
        ),
    )
    assert typed.ok and driver.typed == [(1, "Octopus Initiative", True)]

    # 3. 向下滚动
    scrolled = await k.plugins.execute(
        aid,
        "sc1",
        ToolCall(id="c3", name="browser__scroll", arguments={"direction": "down", "amount": 600}),
    )
    assert scrolled.ok and scrolled.data["scroll_y"] == 600

    # 4. 搜索关键词并后退
    searched = await k.plugins.execute(
        aid,
        "sr1",
        ToolCall(id="c4", name="browser__search", arguments={"query": "Gemini API"}),
    )
    assert searched.ok and "bing.com/search?q=Gemini+API" in searched.data["url"]

    backed = await k.plugins.execute(
        aid, "bk1", ToolCall(id="c5", name="browser__back", arguments={})
    )
    assert backed.ok and backed.data["url"] == "https://example.com/news"

    # 5. 截图并声明附带回复
    shot = await k.plugins.execute(
        aid,
        "sh1",
        ToolCall(
            id="c6",
            name="browser__screenshot",
            arguments={"full_page": False, "attach_to_reply": True},
        ),
    )
    assert shot.ok and shot.data["mime"] == "image/png" and shot.data["attached"] is True
    attachments = k.assets.reply_attachments(aid, chat)
    assert len(attachments) == 1 and attachments[0]["id"] == shot.data["asset_id"]

    # 6. 关闭自主导航策略时拒绝 goto
    setting(k, "browser", allow_autonomous_navigation=False)
    blocked = await k.plugins.execute(
        aid,
        "g2",
        ToolCall(id="c7", name="browser__goto", arguments={"url": "https://example.org/"}),
    )
    assert not blocked.ok and "禁止" in blocked.error


async def test_video_upload_inline_preview_and_keyframe_vision_extraction(tmp_path, clock):
    mp4 = tiny_mp4()
    meta = video.probe(mp4, "demo.mp4")
    assert meta["width"] == 160 and meta["height"] == 120 and meta["duration_ms"] >= 900

    token = "test-video-admin-token"
    with TestClient(create_app(tmp_path, token, clock=clock)) as client:
        headers = {"Authorization": f"Bearer {token}"}
        conv = client.post(
            "/api/chat/conversations", headers=headers, json={"title": "视频测试"}
        ).json()
        cid = conv["id"]
        uploaded = client.post(
            f"/api/chat/conversations/{cid}/assets",
            headers=headers,
            params={"name": "demo.mp4"},
            content=mp4,
        )
        assert uploaded.status_code == 201
        asset = uploaded.json()
        assert asset["kind"] == "video" and asset["model_access"] == "video"

        inline = client.get(
            f"/api/chat/conversations/{cid}/assets/{asset['id']}",
            headers=headers,
            params={"inline": "true"},
        )
        assert inline.status_code == 200
        assert inline.headers["content-disposition"].startswith("inline;")

        k = client.app.state.kernel
        provider = ScriptedProvider(answer("这是一段蓝色的短视频。"))
        model(k, provider, vision=True)
        k.chat.send(
            cid,
            ChatMessage(
                request_id="vid-1", text="看看这段视频里是什么颜色？", asset_ids=[asset["id"]]
            ),
        )
        step = await k.scheduler.step()
        assert step["result"]["status"] == "completed"
        req = provider.requests[0]
        img_msgs = [m for m in req.messages if m.images]
        assert len(img_msgs) == 1
        assert img_msgs[0].images[0].asset_id == asset["id"]
        assert img_msgs[0].images[0].frame_ms is not None
        # 验证 data_url 提取出合法 JPEG 帧
        data_url = k.assets.image_data_url(step["activity_id"], img_msgs[0].images[0])
        assert data_url.startswith("data:image/jpeg;base64,")
        raw_jpg = base64.b64decode(data_url.split(",", 1)[1])
        with Image.open(io.BytesIO(raw_jpg)) as frame:
            assert frame.size == (160, 120)
            r, g, b = frame.getpixel((80, 60))
            assert b > 180 and r < 80


def test_streamlined_system_prompt_is_concise_and_persona_first(kernel):
    k = kernel
    chat = k.chat.create("日常聊天")["id"]
    aid = k.activities.create(ActivityRequest(kind="chat", goal="自然聊天", conversation_id=chat))[
        "id"
    ]
    k.activities.claim(aid)
    messages = k.context.build(k.activities.get(aid))
    sys_text = messages[0].content
    rules_part = sys_text.split("角色配置（版本", 1)[0]
    assert len(rules_part) < 450, f"System prompt rules too verbose: {len(rules_part)} chars"
    assert "真实、自然" in rules_part
    assert "可用能力：\n" in sys_text
