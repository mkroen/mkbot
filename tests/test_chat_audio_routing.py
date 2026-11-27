import asyncio
import base64
import json
from contextlib import closing
from datetime import timedelta
from functools import partial

import httpx
import pytest
from test_audio_reading import NOTICE, frames
from test_internal_chat import png
from test_model_gateway import PRICES, ScriptedProvider, answer
from test_plugin_lifecycle import switch
from test_reading import send
from test_scheduler import setting

from mkbot.assets import speech
from mkbot.channels.internal import ChatMessage
from mkbot.domain.errors import AdmissionDenied
from mkbot.domain.models import SleepRequest
from mkbot.models.contracts import ModelReply, ProviderError
from mkbot.models.http_chat import ChatCompletionProvider
from mkbot.runtime import chat_media
from mkbot.runtime.inbox_handling import message_handling
from mkbot.runtime.kernel import Kernel
from mkbot.storage.database import encode


def assigned(request):
    body = next(m.content for m in request.messages if m.content.startswith("当前会话的最近记录"))
    return [row for row in json.loads(body.split("\n", 1)[1]) if row["assigned"]]


def route(name, *, hears=False, sees=False):
    return {
        "model": name,
        "provider": name,
        "supports_images": sees,
        "supports_audio": hears,
        "prices": PRICES,
    }


def setup(k, chat, media, peers):
    for name, provider in peers.items():
        k.models.register(name, provider)
    setting(
        k,
        "models",
        roles={"talk": chat, "media": media},
        task_roles={"chat": "talk", "perception": "media"},
        local_media_fallback=False,
    )
    switch(k, "reader", False)


def heard(text, model="reported-ears"):
    return ModelReply(text=encode({"observation": text}), served_model=model)


def letter(k, cid, assets, text="按录音选出图里对应的颜色", ref=None):
    return k.chat.send(
        cid,
        ChatMessage(
            request_id=text,
            text=text,
            asset_ids=[a["id"] for a in assets],
            reply_to="event:" + ref if ref else None,
        ),
    )["id"]


@pytest.mark.parametrize("same_media", [False, True], ids=["separate", "together"])
async def test_explicit_media_groups_handle_originals_even_when_chat_accepts_both(
    kernel, same_media
):
    k = kernel
    talk = ScriptedProvider(ModelReply(text="东门，蓝色。", served_model="served-talk"))
    picture = ScriptedProvider(
        ModelReply(
            text=encode({"image_observation": "蓝色", "audio_observation": "东门"}),
            served_model="served-media",
        )
        if same_media
        else heard("蓝色", "served-media")
    )
    sound = ScriptedProvider(heard("东门", "served-hearing"))
    setup(
        k,
        [route("talker", sees=True, hears=True)],
        [route("auto", sees=True, hears=True)],
        {"talker": talk, "vision": picture, "hearing": sound, "auto": ScriptedProvider()},
    )
    groups = k.config.get("models")["content"]["roles"] | {
        "covers": [route("vision", sees=True, hears=same_media)],
        "voices": [route("hearing", hears=True)],
    }
    setting(
        k,
        "models",
        roles=groups,
        task_roles={
            "chat": "talk",
            "perception": "media",
            "vision": "covers",
            "hearing": "covers" if same_media else "voices",
        },
    )
    cid = k.chat.create()["id"]
    image = k.assets.store(cid, "cover.png", png())
    audio = k.assets.store(cid, "notice.wav", NOTICE)
    eid = letter(k, cid, [image, audio])
    done = await k.scheduler.step()
    assert done["result"]["status"] == "completed", done
    assert len(picture.requests) == len(talk.requests) == 1
    assert len(sound.requests) == int(not same_media)
    pic_request = picture.requests[0].messages[-1]
    assert [p.asset_id for p in pic_request.images] == [image["id"]]
    clip_request = pic_request if same_media else sound.requests[0].messages[-1]
    assert [c.asset_id for c in clip_request.audio] == [audio["id"]]
    if not same_media:
        assert not pic_request.audio and not clip_request.images
    assert not any(m.images or m.audio for m in talk.requests[0].messages)
    detail = message_handling(k, eid)
    assert [r["role"] for r in detail["media_readings"]] == (
        ["covers"] if same_media else ["covers", "voices"]
    )
    [decision] = detail["chat_calls"]["items"]
    assert decision["served_model"] == "served-talk"
    assert decision["source_inputs"] == decision["batch_inputs"] == {"images": 0, "audio": 0}
    assert k.chat.snapshot(cid)["messages"][-1]["text"] == "东门，蓝色。"


async def test_one_assigned_group_with_disjoint_models_only_retries_the_failed_read(kernel, clock):
    k = kernel
    talk = ScriptedProvider(answer("北门的红色纸条"))
    picture = ScriptedProvider(heard("红色纸条"))
    ear = ScriptedProvider(ProviderError("rate_limit", retry_after_seconds=5))
    replacement = ScriptedProvider(heard("北门"))
    setup(
        k,
        [route("both", sees=True, hears=True)],
        [route("eye", sees=True), route("ear", hears=True)],
        {"both": talk, "eye": picture, "ear": ear, "replacement": replacement},
    )
    roles = {"chat": "talk", "vision": "media", "hearing": "media"}
    setting(k, "models", task_roles=roles)
    cid = k.chat.create()["id"]
    eid = letter(
        k, cid, [k.assets.store(cid, "pic.png", png()), k.assets.store(cid, "clip.wav", NOTICE)]
    )
    aid = (await k.scheduler.step())["activity_id"]
    assert len(picture.requests) == len(ear.requests) == 1 and not talk.requests
    groups = k.config.get("models")["content"]["roles"] | {
        "later": [route("replacement", hears=True)]
    }
    setting(k, "models", roles=groups, task_roles=roles | {"hearing": "later"})
    k.scheduler.resume(aid, models_revision=k.config.get("models")["revision"])
    clock.advance(seconds=90)
    assert (await k.scheduler.step())["result"]["status"] == "completed"
    assert len(picture.requests) == len(replacement.requests) == len(talk.requests) == 1
    assert not any(m.images for m in replacement.requests[0].messages)
    calls = list(reversed(k.models.calls()))
    assert [(c["role"], c["attempt"]) for c in calls] == [
        ("media", 1),
        ("media", 1),
        ("later", 2),
        ("talk", 1),
    ]
    assert calls[1]["request_key"] == calls[2]["request_key"]
    assert [r["role"] for r in message_handling(k, eid)["media_readings"]] == ["media", "later"]


async def test_joint_perception_receives_only_one_letters_pixels_and_first_audio_window(
    kernel, clock, monkeypatch
):
    talk = ScriptedProvider(answer("蓝色"))
    setup(
        kernel,
        [route("talker")],
        [
            route("picture", sees=True),
            route("sound", hears=True),
            route("joint", hears=True, sees=True),
        ],
        {"talker": talk},
    )
    setting(kernel, "models", providers={"joint": {"base_url": "https://fixture.invalid/v1"}})
    setting(kernel, "diagnostics", enabled=True)
    cid = kernel.chat.create()["id"]
    wake = clock.now() + timedelta(minutes=30)
    kernel.lifecycle.request_sleep(SleepRequest(earliest_wake_at=wake, latest_wake_at=wake))
    other = send(kernel, cid, "同批另一封私人说明")
    pcm = frames(NOTICE) * 8
    limit = speech.WINDOW_MS * speech.BYTES_PER_MS
    assert len(pcm) > limit
    picture = kernel.assets.store(cid, "private.png", png())
    recording = kernel.assets.store(cid, "private.wav", speech.wav_bytes(pcm))
    eid = letter(kernel, cid, [picture, recording])
    wire = []

    def native(req):
        data = json.loads(req.content)
        assert data["model"] == "joint" and len(data["messages"]) == 2 and "tools" not in data
        text, pic, clip = data["messages"][1]["content"]
        assert json.loads(text["text"]) == {"随信提问": "按录音选出图里对应的颜色"}
        assert base64.b64decode(pic["image_url"]["url"].split(",")[1]) == png()
        assert base64.b64decode(clip["input_audio"]["data"]) == speech.wav_bytes(pcm[:limit])
        assert "private" not in str(data) and "另一封" not in str(data)
        wire.append(True)
        return httpx.Response(
            200,
            json={
                "model": "served-joint",
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": encode(
                                {
                                    "image_observation": "左边是蓝色色块",
                                    "audio_observation": "录音说蓝色",
                                }
                            )
                        },
                    }
                ],
                "usage": {"prompt_tokens": 104, "completion_tokens": 15},
            },
        )

    monkeypatch.setattr(
        "mkbot.models.gateway.ChatCompletionProvider",
        partial(ChatCompletionProvider, transport=httpx.MockTransport(native)),
    )
    clock.advance(seconds=1800)
    done = await kernel.scheduler.step()
    assert done["result"]["status"] == "completed", done
    assert wire == [True] and len(talk.requests) == 1
    request = talk.requests[0]
    assert not any(m.audio or m.images for m in request.messages)
    assert not any(t.name.startswith("reader__") for t in request.tools)
    assert [f["model_access"] for f in assigned(request)[-1]["attachments"]] == [
        "vision_observation",
        "audio_observation",
    ]
    report = next(m.content for m in request.messages if m.content.startswith(chat_media.MIXED))
    assert "录音说蓝色" in report and recording["id"] in report and picture["id"] in report
    [receipt] = message_handling(kernel, eid)["media_readings"]
    assert (receipt["kind"], receipt["model"], receipt["served_model"]) == (
        "audiovisual",
        "joint",
        "served-joint",
    )
    assert not message_handling(kernel, other)["media_readings"]
    assert len({c["activity_id"] for c in kernel.models.calls()}) == 1 and not kernel.db.rows(
        "SELECT 1 FROM tool_calls"
    )


@pytest.mark.parametrize("dedicated", [False, True])
async def test_disjoint_chat_routes_use_the_visual_route_and_keep_raw_audio(
    kernel, clock, dedicated
):
    eye, talk = (
        ScriptedProvider(heard("红色方块")),
        ScriptedProvider(answer("两份都看过"), answer("只听本条")),
    )
    setup(
        kernel,
        [route("eyes", sees=True), route("ears", hears=True)],
        [route("helper", sees=dedicated)],
        {"helper" if dedicated else "eyes": eye, "ears": talk},
    )
    cid = kernel.chat.create()["id"]
    pic = kernel.assets.store(cid, "card.png", png())
    rec = kernel.assets.store(cid, "first.wav", NOTICE)
    eid = letter(kernel, cid, [pic, rec])
    done = await kernel.scheduler.step()
    assert done["result"]["status"] == "completed", done
    assert len(eye.requests) == 1 and eye.requests[0].model == ("helper" if dedicated else "eyes")
    assert not any(m.audio for m in eye.requests[0].messages)
    assert [a.asset_id for m in talk.requests[0].messages for a in m.audio] == [rec["id"]]
    assert not any(m.images for m in talk.requests[0].messages)
    assert [r["kind"] for r in message_handling(kernel, eid)["media_readings"]] == ["vision"]
    clock.advance(seconds=12)
    next_rec = kernel.assets.store(cid, "second.wav", NOTICE)
    new = send(kernel, cid, "听这条", next_rec)
    assert (await kernel.scheduler.step())["result"]["status"] == "completed"
    assert len(eye.requests) == 1 and not message_handling(kernel, new)["media_readings"]
    assert [a.asset_id for m in talk.requests[-1].messages for a in m.audio] == [next_rec["id"]]
    assert not any(m.images for m in talk.requests[-1].messages)


async def test_single_joint_chat_route_gets_both_originals_without_auxiliary_call(kernel):
    chat = ScriptedProvider(answer("联合读取"))
    extra = ScriptedProvider()
    setup(
        kernel,
        [route("one", sees=True), route("two", hears=True), route("both", sees=True, hears=True)],
        [route("aux", sees=True, hears=True)],
        {"both": chat, "aux": extra},
    )
    cid = kernel.chat.create()["id"]
    eid = letter(
        kernel,
        cid,
        [
            kernel.assets.store(cid, "image.png", png()),
            kernel.assets.store(cid, "clip.wav", NOTICE),
        ],
    )
    assert (await kernel.scheduler.step())["result"]["status"] == "completed"
    assert not extra.requests and len(chat.requests) == 1
    assert any(m.images for m in chat.requests[0].messages) and any(
        m.audio for m in chat.requests[0].messages
    )
    assert not message_handling(kernel, eid)["media_readings"]


async def test_native_receipts_attribute_each_letter_and_its_quote_with_snapshots_off(
    kernel, clock
):
    k = kernel
    talk = ScriptedProvider(answer("收到了"), answer("已核对两条来信"))
    setup(
        k,
        [route("both", sees=True, hears=True)],
        [route("aux", sees=True)],
        {"both": talk, "aux": ScriptedProvider()},
    )
    setting(k, "diagnostics", enabled=False)
    setting(k, "models", task_roles={"chat": "talk", "vision": "talk", "hearing": "talk"})
    cid = k.chat.create()["id"]
    first = letter(k, cid, [k.assets.store(cid, "image.png", png())], "这张图先留着")
    assert (await k.scheduler.step())["result"]["status"] == "completed"
    wake = clock.now() + timedelta(minutes=30)
    k.lifecycle.request_sleep(SleepRequest(earliest_wake_at=wake, latest_wake_at=wake))
    reply = letter(
        k, cid, [k.assets.store(cid, "clip.wav", NOTICE)], "听录音，再对照上张图", ref=first
    )
    text = send(k, cid, "我还发了一条纯文字")
    clock.advance(seconds=1800)
    assert (await k.scheduler.step())["result"]["status"] == "completed"
    [with_quote] = message_handling(k, reply)["chat_calls"]["items"]
    [other] = message_handling(k, text)["chat_calls"]["items"]
    assert other["call_id"] == with_quote["call_id"]
    assert with_quote["source_inputs"] == other["batch_inputs"] == {"images": 1, "audio": 1}
    assert other["source_inputs"] == {"images": 0, "audio": 0}
    assert (other["role"], other["round"], other["attempt"], other["served_model"]) == (
        "talk",
        1,
        1,
        None,
    )
    with k.db.transaction() as tx:
        row = tx.execute(
            "SELECT status,payload,metrics FROM model_input_snapshots WHERE call_id=?",
            (other["call_id"],),
        ).fetchone()
        assert row["status"] == "disabled" and row["payload"] is None
        assert reply not in row["metrics"] and "image.png" not in row["metrics"]
        tx.execute(
            "UPDATE model_input_snapshots SET metrics=json_remove(metrics,'$.assigned_media') "
            "WHERE call_id=?",
            (other["call_id"],),
        )
    [legacy] = message_handling(k, text)["chat_calls"]["items"]
    assert legacy["source_inputs"] is None and legacy["batch_inputs"] == other["batch_inputs"]


async def test_joint_observation_preserves_each_unreadable_modality(kernel):
    talk = ScriptedProvider(answer("只看清了蓝圈"))
    mixed = ModelReply(text=encode({"image_observation": "蓝圈", "audio_observation": ""}))
    setup(
        kernel,
        [route("text")],
        [route("joint", sees=True, hears=True)],
        {"text": talk, "joint": ScriptedProvider(mixed)},
    )
    cid = kernel.chat.create()["id"]
    eid = letter(
        kernel,
        cid,
        [kernel.assets.store(cid, "pic.png", png()), kernel.assets.store(cid, "clip.wav", NOTICE)],
    )
    assert (await kernel.scheduler.step())["result"]["status"] == "completed"
    [reading] = message_handling(kernel, eid)["media_readings"]
    assert reading["status"] == "partial" and reading["observation"] == "图片 · 蓝圈"
    assert reading["modalities"] == {"images": "observed", "audio": "unreadable"}
    [picture, audio] = assigned(talk.requests[0])[0]["attachments"]
    assert picture["model_access"] == "vision_observation"
    assert audio["model_access"] != "audio_observation"
    assert any('"audio":"unreadable"' in m.content for m in talk.requests[0].messages)


@pytest.mark.parametrize("direct", [False, True], ids=["retain-picture", "retain-other-recording"])
async def test_local_decode_failure_keeps_the_other_original_and_produces_one_answer(
    kernel, direct
):
    talk = ScriptedProvider(answer("有一段录音无法解码"))
    eyes = ScriptedProvider(heard("红色"))
    setup(
        kernel,
        [route("text", hears=direct)],
        [route("joint", sees=True, hears=True)],
        {"text": talk, "joint": eyes},
    )
    cid = kernel.chat.create()["id"]
    broken = kernel.assets.store(cid, "不完整.wav", NOTICE[:100])
    good = (
        kernel.assets.store(cid, "原件.wav", NOTICE)
        if direct
        else kernel.assets.store(cid, "色卡.png", png())
    )
    eid = letter(kernel, cid, [broken, good])
    done = await kernel.scheduler.step()
    assert done["result"]["status"] == "completed", done
    assert len(talk.requests) == 1 and len(kernel.outbox.list()) == 1
    assert len(kernel.models.calls()) == (1 if direct else 2)
    [bad, other] = assigned(talk.requests[0])[0]["attachments"]
    assert (
        bad["audio_input_error"] == "本机未能从这份录音解码出原声"
        and "audio_input_error" not in other
    )
    if direct:
        assert [a.asset_id for m in talk.requests[0].messages for a in m.audio] == [good["id"]]
        assert not message_handling(kernel, eid)["media_readings"] and not eyes.requests
    else:
        assert [r["kind"] for r in message_handling(kernel, eid)["media_readings"]] == ["vision"]
        assert [i.asset_id for m in eyes.requests[0].messages for i in m.images] == [good["id"]]
        assert not any(m.audio for r in (eyes.requests[0], talk.requests[0]) for m in r.messages)


async def test_distinct_letters_in_one_wake_batch_never_become_one_joint_read(kernel, clock):
    joint = ScriptedProvider(heard("红圆"), heard("蓝色"))
    talk = ScriptedProvider(answer("分两条收到"))
    setup(
        kernel,
        [route("text")],
        [route("joint", sees=True, hears=True)],
        {"text": talk, "joint": joint},
    )
    cid = kernel.chat.create()["id"]
    wake = clock.now() + timedelta(minutes=30)
    kernel.lifecycle.request_sleep(SleepRequest(earliest_wake_at=wake, latest_wake_at=wake))
    first = send(kernel, cid, "单独的图片问题", kernel.assets.store(cid, "pic.png", png()))
    second = send(kernel, cid, "另一封的录音问题", kernel.assets.store(cid, "clip.wav", NOTICE))
    clock.advance(seconds=1800)
    assert (await kernel.scheduler.step())["result"]["status"] == "completed"
    assert len(joint.requests) == 2 and len(talk.requests) == 1
    before, after = [r.messages[-1] for r in joint.requests]
    assert json.loads(before.content) == {"随图提问": "单独的图片问题"}
    assert before.images and not before.audio
    assert json.loads(after.content) == {"随录音提问": "另一封的录音问题"}
    assert after.audio and not after.images
    assert [r["kind"] for r in message_handling(kernel, first)["media_readings"]] == ["vision"]
    assert [r["kind"] for r in message_handling(kernel, second)["media_readings"]] == ["hearing"]


@pytest.mark.parametrize("direct", [True, False], ids=["direct-audio", "delegate-audio"])
async def test_incoming_picture_without_eyes_does_not_block_a_supported_recording(kernel, direct):
    ears = ScriptedProvider(heard("约在北门"))
    talk = ScriptedProvider(answer("在北门，图片无法查看"))
    setup(
        kernel,
        [route("text", hears=direct)],
        [route("hearing", hears=True)],
        {"text": talk, "hearing": ears},
    )
    setting(kernel, "diagnostics", enabled=True)
    cid = kernel.chat.create()["id"]
    pic = kernel.assets.store(cid, "ticket.png", png())
    rec = kernel.assets.store(cid, "notice.wav", NOTICE)
    eid = letter(kernel, cid, [pic, rec])
    assert (await kernel.scheduler.step())["result"]["status"] == "completed"
    final = talk.requests[0]
    assert any(m.content.startswith(chat_media.NO_IMAGES) for m in final.messages)
    assert assigned(final)[0]["attachments"][0]["model_access"] == "metadata"
    assert not any(m.images for m in final.messages) and len(ears.requests) == int(not direct)
    audio_request = final if direct else ears.requests[0]
    assert [a.asset_id for m in audio_request.messages for a in m.audio] == [rec["id"]]
    assert [r["kind"] for r in message_handling(kernel, eid)["media_readings"]] == (
        [] if direct else ["hearing"]
    )


async def test_older_checkpoint_without_an_audio_slot_uses_newly_adopted_hearing_route(
    kernel, clock
):
    cid = kernel.chat.create()["id"]
    before = ScriptedProvider(ProviderError("rate_limit", retry_after_seconds=5))
    setup(kernel, [route("old")], [route("metadata-only")], {"old": before})
    clip = kernel.assets.store(cid, "old.wav", NOTICE)
    send(kernel, cid, "当时说了什么", clip)
    first = await kernel.scheduler.step()
    aid = first["activity_id"]
    frozen = kernel.activities.get(aid)["checkpoint"]
    messages = frozen["agent"]["messages"]
    messages[:] = [m for m in messages if not m["content"].startswith(chat_media.NO_AUDIO)]
    with kernel.db.transaction() as tx:
        tx.execute("UPDATE activities SET checkpoint=? WHERE id=?", (encode(frozen), aid))
    ears, talk = ScriptedProvider(heard("北门")), ScriptedProvider(answer("北门"))
    setup(kernel, [route("text")], [route("ears", hears=True)], {"ears": ears, "text": talk})
    kernel.scheduler.resume(aid, models_revision=kernel.config.get("models")["revision"])
    clock.advance(seconds=90)
    done = await kernel.scheduler.step()
    assert done["activity_id"] == aid and done["result"]["status"] == "completed", done
    assert len(before.requests) == len(ears.requests) == len(talk.requests) == 1
    assert [a.asset_id for a in ears.requests[0].messages[-1].audio] == [clip["id"]]
    assert not any(m.audio for m in talk.requests[0].messages)


async def test_hearing_quotes_the_old_original_for_a_new_question_and_forgetting_hides_both(
    kernel, clock
):
    ears, talk = (
        ScriptedProvider(heard("在北馆集合"), heard("三点")),
        ScriptedProvider(answer("北馆"), answer("不客气"), answer("三点")),
    )
    setup(kernel, [route("text")], [route("ears", hears=True)], {"ears": ears, "text": talk})
    cid = kernel.chat.create()["id"]
    rec = kernel.assets.store(cid, "notice.wav", NOTICE)
    eid = send(kernel, cid, "在哪里集合", rec)
    assert (await kernel.scheduler.step())["result"]["status"] == "completed"
    clock.advance(seconds=12)
    other = send(kernel, cid, "谢谢")
    await kernel.scheduler.step()
    assert len(ears.requests) == 1 and not message_handling(kernel, other)["media_readings"]
    clock.advance(seconds=12)
    quote = letter(kernel, cid, [], "请再听原声，几点？", eid)
    assert (await kernel.scheduler.step())["result"]["status"] == "completed"
    assert [m.content for m in ears.requests[1].messages if m.role == "user"] == [
        encode({"随录音提问": "请再听原声，几点？"})
    ]
    assert ears.requests[1].messages[-1].audio == ears.requests[0].messages[-1].audio
    assert message_handling(kernel, quote)["media_readings"][0]["observation"] == "三点"
    assert message_handling(kernel, eid)["media_readings"][0]["observation"] == "在北馆集合"
    assert not kernel.db.rows("SELECT 1 FROM audio_transcripts")
    kernel.scheduler.replies.forget_event(eid)
    assert (
        not message_handling(kernel, eid)["media_readings"]
        and not message_handling(kernel, quote)["media_readings"]
    )


async def test_paused_split_reading_rebinds_without_reading_the_picture_twice(tmp_path, clock):
    with closing(Kernel(tmp_path, clock)) as k:

        async def pause():
            k.scheduler.request_pause(k.models.calls()[0]["activity_id"])
            return heard("绿色纸条", "original-eyes")

        setup(
            k,
            [route("text")],
            [route("eyes", sees=True), route("ears", hears=True)],
            {
                "text": ScriptedProvider(),
                "eyes": ScriptedProvider(pause),
                "ears": ScriptedProvider(),
            },
        )
        cid = k.chat.create()["id"]
        eid = letter(
            k,
            cid,
            [k.assets.store(cid, "pic.png", png()), k.assets.store(cid, "notice.wav", NOTICE)],
        )
        first = await k.scheduler.step()
        assert first["result"].get("yielded") == "activity_pause", first
        assert [c["model"] for c in k.models.calls()] == ["eyes"]
    with closing(Kernel(tmp_path, clock)) as k:
        audio, text = ScriptedProvider(heard("集合地点在东门")), ScriptedProvider(answer("东门"))
        k.models.register("new", audio)
        k.models.register("text", text)
        setting(
            k,
            "models",
            roles={"talk": [route("text")], "media": [route("new", hears=True, sees=True)]},
        )
        k.scheduler.resume(first["activity_id"], models_revision=k.config.get("models")["revision"])
        clock.advance(seconds=12)
        assert (await k.scheduler.step())["result"]["status"] == "completed"
        assert len(audio.requests) == 1 and not any(m.images for m in audio.requests[0].messages)
        assert len(text.requests) == 1
        readings = message_handling(k, eid)["media_readings"]
        assert [(r["kind"], r["served_model"]) for r in readings] == [
            ("vision", "original-eyes"),
            ("hearing", "reported-ears"),
        ]
        assert len(k.models.calls()) == 3 and len(k.outbox.list()) == 1


@pytest.mark.parametrize(
    "reply,status",
    [
        (heard(""), "unreadable"),
        (answer("bad format"), "incomplete"),
        (ProviderError("timeout"), "unknown"),
    ],
)
async def test_hearing_distinguishes_unreadable_from_unknown_outcome(kernel, reply, status):
    talk = ScriptedProvider(answer("请重发一段清楚的录音。"))
    setup(
        kernel,
        [route("talk")],
        [route("ear", hears=True)],
        {"talk": talk, "ear": ScriptedProvider(reply)},
    )
    cid = kernel.chat.create()["id"]
    eid = send(kernel, cid, "再听一下", kernel.assets.store(cid, "clip.wav", NOTICE))
    await kernel.scheduler.step()
    data = message_handling(kernel, eid)
    [reading] = data["media_readings"]
    assert reading["status"] == status and not reading["observation"] and not data["vision"]
    if status == "unknown":
        assert not talk.requests and not kernel.outbox.list() and data["review"]["stopped_reason"]
        groups = kernel.config.get("models")["content"]["roles"]
        groups["talk"][0]["supports_audio"] = True
        setting(kernel, "models", roles=groups, task_roles={"chat": "talk", "hearing": "talk"})
        with pytest.raises(AdmissionDenied, match="核对"):
            kernel.scheduler.resume(
                data["review"]["id"], models_revision=kernel.config.get("models")["revision"]
            )
        assert len(kernel.models.calls()) == 1 and not data["chat_calls"]["items"]
    else:
        assert status in next(
            m.content for m in talk.requests[0].messages if m.content.startswith(chat_media.HEARING)
        )


async def test_forget_while_listening_scrubs_observation_and_pending_answer(kernel):
    started, release = asyncio.Event(), asyncio.Event()

    async def wait():
        started.set()
        await release.wait()
        return heard("已遗忘的录音口令")

    talk = ScriptedProvider()
    setup(
        kernel,
        [route("text")],
        [route("ear", hears=True)],
        {"text": talk, "ear": ScriptedProvider(wait)},
    )
    setting(kernel, "diagnostics", enabled=True)
    cid = kernel.chat.create()["id"]
    eid = send(kernel, cid, "听录音", kernel.assets.store(cid, "clip.wav", NOTICE))
    job = asyncio.create_task(kernel.scheduler.step())
    try:
        await asyncio.wait_for(started.wait(), 5)
        kernel.scheduler.replies.forget_event(eid)
    finally:
        release.set()
        await job
    assert not talk.requests and not kernel.outbox.list()
    assert not message_handling(kernel, eid)["media_readings"]
    assert kernel.db.rows("SELECT status,response FROM model_calls") == [
        {"status": "invalidated", "response": None}
    ]
    assert not kernel.db.rows("SELECT 1 FROM model_input_snapshots WHERE payload IS NOT NULL")
