import base64
import json
from functools import partial
from pathlib import Path

import httpx
import pytest
from test_audio_reading import NOTICE, hearing, utterance
from test_internal_chat import model
from test_model_gateway import PRICES, ScriptedProvider, answer
from test_pdf_ocr import SCAN
from test_pdf_reading import read
from test_reading import last_tool, send
from test_scheduler import setting

from mkbot.assets import ocr, speech
from mkbot.assets.pdf import PdfReader
from mkbot.channels.reply_speech import speech_route
from mkbot.models.http_chat import ChatCompletionProvider


@pytest.mark.parametrize("audio", [False, True])
@pytest.mark.parametrize("explicit", [False, True], ids=["automatic", "assigned"])
async def test_native_input_reaches_capable_route_and_preserves_original(
    kernel, monkeypatch, audio, explicit
):
    chat = kernel.chat.create()["id"]
    asset = kernel.assets.store(
        chat, "notice.wav" if audio else "scan.pdf", NOTICE if audio else SCAN
    )
    send(kernel, chat, "请读原文", asset)
    location = {"audio_ms": 0} if audio else {"page": 2}
    planner = ScriptedProvider(read(asset, **location), answer("已查原件"))
    model(kernel, planner)
    cfg = kernel.config.get("models")["content"]
    roles = cfg["roles"]
    roles["planner"][0]["supports_audio"] = audio
    native_role = "dedicated" if explicit else "ears" if audio else "perception"
    roles[native_role] = [
        {"provider": "native", "model": "incompatible", "prices": PRICES},
        {
            "provider": "native",
            "model": "media-fixture",
            "prices": PRICES,
            "supports_images": not audio,
            "supports_audio": audio,
        },
    ]
    assignments = {"perception": native_role} if audio else {}
    if explicit:
        roles["perception"] = [roles[native_role][-1] | {"model": "automatic-media"}]
        assignments = {"hearing" if audio else "vision": native_role}
    setting(
        kernel,
        "models",
        roles=roles,
        task_roles=assignments,
        providers={"native": {"base_url": "https://fixture.invalid/v1"}},
        local_media_fallback=False,
    )
    received = []

    capability = kernel.chat.snapshot(chat)
    assert capability["reader_enabled"]
    assert capability["reader_inputs"]["audio" if audio else "pdf"] == native_role

    def native(req):
        payload = json.loads(req.content)
        assert payload["model"] == "media-fixture" and "tools" not in payload
        part = payload["messages"][-1]["content"][-1]
        if audio:
            assert part["type"] == "input_audio" and part["input_audio"]["format"] == "wav"
            pcm, _ = speech.decode(NOTICE, "wav", 0)
            assert base64.b64decode(part["input_audio"]["data"]) == speech.wav_bytes(pcm)
        else:
            assert part["type"] == "image_url"
            assert base64.b64decode(part["image_url"]["url"].split(",")[1]) == PdfReader.preview(
                SCAN, 2, pixels=1536
            )
        received.append(payload["model"])
        direct_observation = explicit and audio and len(received) == 1
        return httpx.Response(
            200,
            json={
                "model": "actual-media",
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {"observation" if direct_observation else "text": "图书馆集合"}
                            )
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 40, "completion_tokens": 12},
            },
        )

    monkeypatch.setattr(
        "mkbot.models.gateway.ChatCompletionProvider",
        partial(ChatCompletionProvider, transport=httpx.MockTransport(native)),
    )
    monkeypatch.setattr(ocr, "recognize", lambda *args: pytest.fail("unexpected local OCR"))
    monkeypatch.setattr(speech, "recognize", lambda *args: pytest.fail("unexpected local ASR"))
    done = await kernel.scheduler.step()
    assert done["result"]["status"] == "completed"
    assert received == ["media-fixture"] * (2 if explicit and audio else 1)
    receipt = last_tool(planner)["data"]
    assert receipt["text"] == "图书馆集合"
    if audio:
        assert receipt["audio"]["engine"] == "音频模型"
        assert any(m.audio for m in planner.requests[0].messages) == (not explicit)
    else:
        assert (
            receipt["pdf_page"]["number"] == 2
            and receipt["ocr"]["engine"] == "视觉模型 actual-media"
        )
    calls = kernel.db.rows(
        "SELECT m.role,json_extract(a.data,'$.parent_tool_call_id') AS parent_tool_call_id "
        "FROM model_calls m JOIN audit a ON a.entity_id=m.id "
        "AND a.event_type='model.started' ORDER BY m.rowid"
    )
    assert [c["role"] for c in calls] == (
        ([native_role] if explicit and audio else []) + ["planner", native_role, "planner"]
    )
    assert calls[-2]["parent_tool_call_id"]


async def test_missing_modality_is_reported_without_local_fallback(kernel):
    chat = kernel.chat.create()["id"]
    asset = kernel.assets.store(chat, "scan.pdf", SCAN)
    send(kernel, chat, "查看第二页", asset)
    planner = ScriptedProvider(read(asset, page=2), answer("当前无法识读"))
    model(kernel, planner)
    setting(kernel, "models", local_media_fallback=False)
    assert kernel.chat.snapshot(chat)["reader_inputs"]["pdf"] is None
    await kernel.scheduler.step()
    result = last_tool(planner)
    assert not result["ok"] and "无法查看扫描页" in result["error"]
    assert not kernel.db.rows("SELECT * FROM pdf_transcripts")


@pytest.fixture
def project_gpt_profile():
    path = Path(__file__).resolve().parents[1] / "examples" / "models-by-task.json"
    return json.loads(path.read_text("utf-8"))


@pytest.mark.parametrize("allow_plugin", [False, True])
async def test_project_gpt_profile_receives_only_the_audio_plugins_text(
    kernel, monkeypatch, project_gpt_profile, allow_plugin
):
    cfg = project_gpt_profile
    assert speech_route(cfg) is None
    for routes in cfg["roles"].values():
        assert all(not r["supports_audio"] and not r["supports_audio_output"] for r in routes)
    # Use an in-process text adapter under the shipped provider name.
    setting(kernel, "models", **(cfg | {"providers": {}, "local_media_fallback": allow_plugin}))
    cid = kernel.chat.create()["id"]
    asset = kernel.assets.store(cid, "notice.wav", NOTICE)
    send(kernel, cid, "读取这条留言", asset)
    provider = ScriptedProvider(read(asset, audio_ms=0), answer())
    kernel.models.register("primary", provider)
    segments = hearing(monkeypatch, lambda pcm: [utterance("周二在图书馆集合", 0, 1000)])
    done = await kernel.scheduler.step()
    assert done["result"]["status"] == "completed", done
    assert [r.model for r in provider.requests] == ["gpt-6-luna", "gpt-6-luna"]
    assert all(r.audio_output_voice is None for r in provider.requests)
    assert not any(m.audio for r in provider.requests for m in r.messages)
    receipt = last_tool(provider)
    assert receipt["ok"] is allow_plugin and bool(segments) is allow_plugin
    if allow_plugin:
        assert "周二在图书馆集合" in receipt["data"]["text"] and receipt["source_ref"]
    else:
        assert "本机听写未启用" in receipt["error"]
