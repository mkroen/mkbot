import json
from contextlib import closing

from fastapi.testclient import TestClient
from test_conversation_history import fact, invoke, message, reviewed
from test_model_gateway import ScriptedProvider, answer
from test_plugins_agent import note_call
from test_scheduler import enable

from mkbot.api.app import create_app
from mkbot.domain.models import ActivityRequest
from mkbot.models.contracts import ModelReply
from mkbot.runtime.clock import timestamp
from mkbot.runtime.inbox_handling import message_handling
from mkbot.runtime.kernel import Kernel
from mkbot.runtime.lifecycle import audit


async def test_inbox_tracks_exact_boundary_first_receipt_and_repeated_handoff(
    tmp_path, clock, monkeypatch
):
    path = tmp_path / "work"
    with closing(Kernel(path, clock)) as k:
        chat = k.chat.create()["id"]
        incoming = []

        async def interrupt():
            incoming.append(message(k, chat, "请确认开门时间"))
            return ModelReply(tool_calls=[note_call("原稿")])

        enable(k, ScriptedProvider(interrupt, answer("八点开门。"), answer("原稿已写好。")))
        actor = k.activities.create(ActivityRequest(kind="plan", goal="写开放日公告"))["id"]
        assert (await k.scheduler.step())["result"]["yielded"] == "new_messages"
        (event,) = incoming
        before = message_handling(k, event)
        assert not before["review"] and not before["deliveries"]["total"]
        assert before["attention"]["position"] == {
            "kind": "tool",
            "round": 1,
            "index": 1,
            "tool": "notebook__write",
        }
        assert before["attention"]["resume"] == {
            "status": "waiting",
            "dispatched_at": None,
            "progress": None,
        }
        clock.advance(seconds=2)
        review = (await k.scheduler.step())["activity_id"]
        detail = message_handling(k, event)
        assert detail["review"]["id"] == review and detail["decision"] == "reply"
        assert detail["deliveries"]["items"][0]["text"] == "八点开门。"
        assert detail["attention"]["resume"]["status"] == "waiting"

        # 原活动真正被选中时，在工具确认之前读取一次。
        execute = k.plugins.execute
        observed = []

        async def observe(*args, **kwargs):
            observed.append(message_handling(k, event)["attention"]["resume"])
            return await execute(*args, **kwargs)

        monkeypatch.setattr(k.plugins, "execute", observe)
        clock.advance(seconds=2)
        assert (await k.scheduler.step())["activity_id"] == actor
        assert observed[0]["status"] == "dispatched" and observed[0]["progress"] is None

    with closing(Kernel(path, clock)) as k:
        resume = message_handling(k, event)["attention"]["resume"]
        assert resume["status"] == "confirmed"
        assert resume["progress"] == {
            "kind": "tool",
            "round": 1,
            "index": 1,
            "tool": "notebook__write",
            "at": resume["dispatched_at"],
        }
        # 同一时刻内的第二次让出也要截断上一段续做，后来的回执不能倒填。
        with k.db.transaction() as tx:
            audit(
                tx,
                "inbox.attention_received",
                event,
                {"activity_id": actor},
                timestamp(clock.now()),
            )
            audit(tx, "scheduler.dispatched", actor, {}, timestamp(clock.now()))
            audit(tx, "activity.transition", actor, {"status": "completed"}, timestamp(clock.now()))
            audit(tx, "scheduler.attention_shift", actor, {}, timestamp(clock.now()))
            audit(tx, "activity.transition", actor, {"status": "completed"}, timestamp(clock.now()))
        legacy = message_handling(k, event)["attention"]
        assert legacy["position"] is None and legacy["resume"]["status"] == "yielded_again"
        assert legacy["resume"]["progress"] is None


async def test_finished_draft_resumes_at_its_saved_final_step(kernel, clock):
    chat = kernel.chat.create()["id"]
    events = []

    async def write():
        events.append(message(kernel, chat, "你好"))
        return answer("整理完成。")

    enable(kernel, ScriptedProvider(write, answer("你好。")))
    task = kernel.activities.create(ActivityRequest(kind="plan", goal="整理资料"))
    assert (await kernel.scheduler.step())["result"]["yielded"] == "new_messages"
    (event,) = events
    assert message_handling(kernel, event)["attention"]["position"] == {"kind": "finish"}
    clock.advance(seconds=2)
    await kernel.scheduler.step()
    clock.advance(seconds=2)
    assert (await kernel.scheduler.step())["activity_id"] == task["id"]
    resume = message_handling(kernel, event)["attention"]["resume"]
    assert resume["status"] == "confirmed" and resume["progress"]["kind"] == "finish"
    assert len(kernel.models.calls()) == 2


async def test_inbox_exposes_only_current_memory_support_and_actual_delivery(tmp_path, clock):
    path = tmp_path / "memory"
    with closing(Kernel(path, clock)) as k:
        chat = k.chat.create()["id"]
        sources = reviewed(k, chat, ["我喜欢在靠窗的位置读书。", "我会带来自己的纸笔。"])
        window, paper = [
            fact(k, ref, text)
            for ref, text in zip(sources, ["读书时要靠窗", "带自己的纸笔"], strict=True)
        ]
        event = message(k, chat, "读书时我选什么位置？")
        purpose = "按已知的座位偏好回答"
        staged = []

        async def finish():
            staged.append(message_handling(k, event))
            return answer("你喜欢读书时靠窗。")

        enable(
            k,
            ScriptedProvider(
                invoke("memory__mark_used", {"memory_ids": [window["id"]], "purpose": purpose}),
                finish,
            ),
            debounce_seconds=0,
        )
        await k.scheduler.step()
        (before,) = staged
        assert before["reviewing"] and not before["deliveries"]["items"]
        assert {m["id"]: m["use"] for m in before["memory"]["items"]} == {
            window["id"]: "claimed",
            paper["id"]: "selected",
        }
        result = message_handling(k, event, memory_limit=1)
        assert result["memory"]["has_more"] and result["memory"]["items"][0]["use"] == "confirmed"
        assert result["memory"]["items"][0]["purpose"] == purpose
        rest = message_handling(k, event, memory_offset=1, memory_limit=1)["memory"]
        assert not rest["has_more"] and rest["items"][0]["id"] == paper["id"]
        (receipt,) = result["deliveries"]["items"]
        assert receipt["status"] == "sent" and receipt["text"] == "你喜欢读书时靠窗。"
        original = result["review"]["id"]
        with k.db.transaction() as tx:
            commit = tx.execute(
                "SELECT seq,data FROM audit WHERE entity_id=? AND event_type='memory.use_committed'"
                " AND json_array_length(data,'$.confirmed_ids')=1",
                (original,),
            ).fetchone()
            tx.execute(
                "UPDATE audit SET data=json_remove(data,'$.confirmed_ids') WHERE seq=?",
                (commit["seq"],),
            )
        assert message_handling(k, event)["memory"]["items"][0]["use"] == "confirmed"
        with k.db.transaction() as tx:
            tx.execute("UPDATE audit SET data=? WHERE seq=?", (commit["data"], commit["seq"]))
            retry = k.activities.create_in(
                tx,
                ActivityRequest(
                    kind="chat", goal="重新审阅", conversation_id=chat, trigger_event_ids=[event]
                ),
                budget_root=original,
            )
            tx.execute("INSERT INTO inbox_leases VALUES(?,?)", (event, retry))
        k.activities.claim(retry)
        k.memory.search(audience=chat, activity_id=retry, select=True)
        k.memory.claim_use(retry, [window["id"]], purpose)
        # 即使根预算、来信、记忆版本、用途和时间都相同，重试不能借用另一轮的确认记录。
        second = message_handling(k, event)
        assert second["review"]["id"] == retry and second["memory"]["items"][0]["use"] == "claimed"
        with k.db.transaction() as tx:
            tx.execute("DELETE FROM inbox_leases WHERE activity_id=?", (retry,))
        k.activities.transition(retry, "cancelled")
        assert message_handling(k, event)["memory"]["items"][0]["use"] == "confirmed"
        k.memory.forget(window["id"], window["revision"])
        hidden = message_handling(k, event)
        assert hidden["memory"]["items"] == [] and not hidden["memory"]["available"]
        assert hidden["deliveries"]["items"][0]["status"] == "sent"
        assert not any(s in json.dumps(hidden, ensure_ascii=False) for s in ("靠窗", purpose))

    with TestClient(create_app(path, "isolated-inbox-admin", clock=clock)) as client:
        url = f"/api/inbox/{event}/handling"
        headers = {"Authorization": "Bearer isolated-inbox-admin"}
        assert client.get(url).status_code == 401
        resp = client.get(url, headers=headers)
        assert resp.status_code == 200 and resp.json() == hidden
        assert "no-store" in resp.headers["cache-control"]
        assert client.get("/api/inbox/missing/handling", headers=headers).status_code == 404
        assert client.get(url + "?memory_limit=0", headers=headers).status_code == 422
