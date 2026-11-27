import asyncio
from contextlib import closing
from datetime import UTC, datetime

import httpx
from fastapi import APIRouter
from test_model_gateway import ScriptedProvider, answer
from test_scheduler import enable, setting

from mkbot.api.app import create_app
from mkbot.domain.models import InboundEvent, StrictModel
from mkbot.runtime.kernel import Kernel


class DemoChannelSettings(StrictModel):
    enabled: bool = False
    token_env: str = "DEMO_CHANNEL_TOKEN"


class DemoChannel:
    id = config_key = "demo"
    title = "演示外部渠道"
    settings_type = DemoChannelSettings
    receives = ("text",)
    sends = ("text",)
    status_path = "/api/channels/demo"

    def __init__(self, kernel):
        self.k = kernel
        self.changed = asyncio.Event()
        self.forgotten: list[str] = []
        self.finalized: list[str] = []

    @staticmethod
    def router(kernel_dependency):
        router = APIRouter()

        @router.get("/api/channels/demo")
        async def status():
            return {"ok": True}

        return router

    def config(self):
        row = self.k.config.get(self.config_key)
        return DemoChannelSettings.model_validate(row["content"]), row["revision"]

    def recover(self):
        pass

    async def run(self):
        while not self.k._stopped:
            self.changed.clear()
            await asyncio.sleep(0.05)

    async def prepare(self, activity):
        pass

    def outreach_block(self, route):
        return None if self.config()[0].enabled else "等待渠道启用"

    def on_source_forgotten_in(self, tx, source_id):
        self.forgotten.append(source_id)

    def on_events_finalized_in(self, tx, event_ids):
        self.finalized.extend(event_ids)


async def test_web_chat_is_available_with_no_external_adapters(tmp_path, clock):
    from test_internal_chat import model
    from test_reading import send

    with closing(Kernel(tmp_path, clock)) as k:
        assert k.channels.inventory() == []
        app = create_app(tmp_path, "isolated-test-admin-token")
        app.state.kernel = k
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            assert (await client.get("/api/channels")).status_code == 401
            client.headers["Authorization"] = "Bearer isolated-test-admin-token"
            assert (await client.get("/api/channels")).json() == []
            assert (await client.post("/channels/onebot/events")).status_code == 404
            assert (await client.post("/channels/tencent/events")).status_code == 404
            assert (await client.get("/")).is_success
        chat = k.chat.create()["id"]
        model(k, ScriptedProvider(answer("网页已收到")))
        send(k, chat, "只使用内置渠道")
        await k.scheduler.step()
        assert k.chat.snapshot(chat)["messages"][-1]["text"] == "网页已收到"


async def test_external_channel_plugin_lifecycle_and_hooks(tmp_path, clock):
    with closing(Kernel(tmp_path, clock, channel_adapters=(DemoChannel,))) as k:
        inventory = k.channels.inventory()
        assert len(inventory) == 1
        assert inventory[0]["id"] == "demo"
        assert inventory[0]["status_path"] == "/api/channels/demo"
        assert "properties" in inventory[0]["config_schema"]

        adapter = k.channels.get("demo")
        setting(k, "demo", enabled=True)
        route = "demo:bot1:private:u1"
        with k.db.transaction() as tx:
            tx.execute(
                "INSERT INTO channel_routes VALUES(?,'demo','bot1','private','u1')",
                (route,),
            )
            first = k.inbox.receive_in(
                tx,
                InboundEvent(
                    source="demo-bot1",
                    external_id="m1",
                    conversation_id=route,
                    conversation_kind="private",
                    sender_id="u1",
                    text="第一条消息",
                    occurred_at=datetime(2026, 11, 20, 9, 0, tzinfo=UTC),
                ),
            )
            second = k.inbox.receive_in(
                tx,
                InboundEvent(
                    source="demo-bot1",
                    external_id="m2",
                    conversation_id=route,
                    conversation_kind="private",
                    sender_id="u1",
                    text="引用追问",
                    occurred_at=datetime(2026, 11, 20, 9, 1, tzinfo=UTC),
                ),
                reply_to="event:" + first["id"],
            )
        enable(k, ScriptedProvider(answer("收到追问")), debounce_seconds=0)
        await k.scheduler.step()
        assert first["id"] in adapter.finalized
        assert second["id"] in adapter.finalized

        # 测试通用撤回标记与遗忘钩子
        with k.db.transaction() as tx:
            k.inbox.mark_recalled_in(tx, first["id"], 1795165300, "u1")
        page = k.inbox.page("all", "", 0, 20)
        recalled_item = next(item for item in page["items"] if item["id"] == first["id"])
        assert recalled_item["qq_recalled_at"] == "1795165300"
        assert recalled_item["payload"] == {"text": ""}

        with k.db.transaction() as tx:
            k.memory.suppress_sources_in(tx, {"event:" + second["id"]})
        assert "event:" + second["id"] in adapter.forgotten
