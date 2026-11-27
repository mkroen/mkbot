import json
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import httpx
import pytest
from test_model_gateway import ScriptedProvider
from test_scheduler import choice, enable, receive, setting

from mkbot.api.app import create_app
from mkbot.domain.errors import Conflict
from mkbot.runtime.kernel import Kernel

SECRET = "local-only-tencent-fixture"
TOKEN = "local-only-issued-token"
ADMIN = "isolated-test-admin-token"
PRIVATE = "C2C_MESSAGE_CREATE"
AT = "GROUP_AT_MESSAGE_CREATE"
GROUP = "GROUP_MESSAGE_CREATE"


@contextmanager
def platform():
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, data))
            if self.path == "/app/getAppAccessToken":
                ok = data == {"appId": "101", "clientSecret": SECRET}
                status, result = (
                    (200, {"access_token": TOKEN, "expires_in": "7200"})
                    if ok
                    else (401, {"message": "local diagnostic " + SECRET})
                )
            elif self.headers.get("Authorization") != "QQBot " + TOKEN:
                status, result = 401, {}
            elif data["msg_id"].startswith("lost"):
                self.close_connection = True
                return
            elif data["msg_id"].startswith("denied"):
                status, result = 403, {}
            else:
                status, result = 200, {"id": "reply-" + data["msg_id"]}
            body = json.dumps(result).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", calls
        finally:
            server.shutdown()
            thread.join()


def admin(path, kernel):
    app = create_app(path, ADMIN)
    app.state.kernel = kernel
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def packet(clock, typ, mid, bot_text=None):
    return {
        "op": 0,
        "t": typ,
        "d": {
            "id": mid,
            "timestamp": clock.now().isoformat(),
            "group_openid": "GROUP_test",
            "author": {"user_openid" if typ == PRIVATE else "member_openid": "USER_test"},
            "content": bot_text or ("来信 " + mid),
        },
    }


async def signed(client, event, account="101"):
    ed = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.ed25519")
    key = ed.Ed25519PrivateKey.from_private_bytes((SECRET.encode() * 32)[:32])
    ts = "1780000000"
    raw = json.dumps(event, ensure_ascii=False).encode()
    return await client.post(
        "/channels/tencent/events",
        content=raw,
        headers={
            "x-bot-appid": account,
            "x-signature-timestamp": ts,
            "x-signature-ed25519": key.sign(ts.encode() + raw).hex(),
        },
    )


async def challenge(client, account="101"):
    return await client.post(
        "/channels/tencent/events",
        headers={"x-bot-appid": account},
        json={"op": 13, "d": {"event_ts": "1780000000", "plain_token": "setup-nonce"}},
    )


async def test_connection_probes_have_separate_proof_and_credential_scope(
    tmp_path, clock, monkeypatch
):
    ed = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.ed25519")
    monkeypatch.setenv("MKBOT_TENCENT_SECRET", SECRET)
    with platform() as (url, calls), closing(Kernel(tmp_path, clock)) as k:
        monkeypatch.setattr("mkbot_channel_tencent.channel.API_BASE", url)
        setting(k, "tencent", enabled=True, app_id="101")
        route = "/api/channels/tencent"
        check = route + "/check-credentials"
        async with admin(tmp_path, k) as client:
            payload = {"expected_revision": k.config.get("tencent")["revision"]}
            assert (await client.post(check, json=payload)).status_code == 401
            assert (await challenge(client, "900")).status_code == 403
            accepted = await challenge(client)
            key = ed.Ed25519PrivateKey.from_private_bytes((SECRET.encode() * 32)[:32])
            key.public_key().verify(
                bytes.fromhex(accepted.json()["signature"]), b"1780000000setup-nonce"
            )
            assert accepted.json()["plain_token"] == "setup-nonce" and not k.inbox.list()
            event = packet(clock, PRIVATE, "one")
            assert (
                await client.post(
                    "/channels/tencent/events", json=event, headers={"x-bot-appid": "101"}
                )
            ).status_code == 401
            assert not k.inbox.list()
            client.headers["Authorization"] = "Bearer " + ADMIN
            snapshot = await client.get(route)
            assert "no-store" in snapshot.headers["Cache-Control"]
            connection = snapshot.json()["connection"]
            assert (
                connection["callback"]["state"] == "answered" and connection["credential"] is None
            )
            assert all(not r["count"] and not r["reply"] for r in snapshot.json()["scenarios"])
            assert not calls
            assert (await client.post(check, json=payload)).json()["state"] == "issued"
            assert (await client.post(check, json=payload)).json()["state"] == "issued"
            assert [p for p, _ in calls] == ["/app/getAppAccessToken"] * 2
            setting(k, "tencent", enabled=False, secret_env="TENCENT_ALT_FIXTURE")
            assert not (await client.get(route)).json()["connection"]["callback"]
            assert (await client.post(check, json=payload)).status_code == 409 and len(calls) == 2
            payload = {"expected_revision": k.config.get("tencent")["revision"]}
            assert (await client.post(check, json=payload)).json()["state"] == "failed" and len(
                calls
            ) == 2
            monkeypatch.setenv("TENCENT_ALT_FIXTURE", "different-local-secret")
            failure = (await client.post(check, json=payload)).json()
            assert failure["detail"] == "凭证接口返回 HTTP 401"
            monkeypatch.setenv("TENCENT_ALT_FIXTURE", SECRET)
            assert (await client.post(check, json=payload)).json()["state"] == "issued"
            assert len(calls) == 4 and not k.outbox.list()
            assert (await client.get(route + "?limit=0")).status_code == 422
            assert (await client.get(route + "?view=bad")).status_code == 422
            setting(k, "tencent", app_id="202")
            assert (await client.get(route)).json()["connection"]["credential"] is None
        text = json.dumps(k.db.rows("SELECT * FROM tencent_connection_checks"))
        assert all(secret not in text for secret in (SECRET, TOKEN, "setup-nonce"))
    with closing(Kernel(tmp_path, clock)) as reopened:
        setting(reopened, "tencent", app_id="101", secret_env="MKBOT_TENCENT_SECRET")
        connection = reopened.channels.get("tencent").status()["connection"]
        assert (
            connection["callback"]["state"] == "answered"
            and connection["credential"]["state"] == "issued"
        )


async def test_config_change_during_issuance_cannot_publish_a_stale_check(kernel, monkeypatch):
    monkeypatch.setenv("MKBOT_TENCENT_SECRET", SECRET)
    setting(kernel, "tencent", app_id="101")
    adapter = kernel.channels.get("tencent")

    async def change(req):
        setting(kernel, "tencent", app_id="202")
        return httpx.Response(200, json={"access_token": TOKEN, "expires_in": 1000})

    adapter.transport = httpx.MockTransport(change)
    with pytest.raises(Conflict):
        await adapter.check_credentials(adapter.config()[1])
    assert not kernel.db.rows("SELECT * FROM tencent_connection_checks") and adapter.token is None


async def test_full_group_stream_uses_explicit_self_mentions_for_attention(
    tmp_path, clock, monkeypatch
):
    monkeypatch.setenv("MKBOT_TENCENT_SECRET", SECRET)
    with platform() as (url, calls), closing(Kernel(tmp_path, clock)) as k:
        monkeypatch.setattr("mkbot_channel_tencent.channel.API_BASE", url)
        setting(k, "tencent", enabled=True, app_id="101")
        adapter = k.channels.get("tencent")
        enable(k, ScriptedProvider(choice("reply", text="两点到")), debounce_seconds=0)
        cases = [
            ("direct", [{"is_you": True, "scope": "single"}], True),
            ("other", [{"is_you": False, "scope": "single"}], False),
            ("room", [{"scope": "all"}], False),
        ]
        async with admin(tmp_path, k) as client:
            for mid, mentions, directed in cases:
                event = packet(clock, GROUP, mid)
                event["d"]["mentions"] = mentions
                assert (await signed(client, event)).is_success
                assert k.inbox.list()[0]["payload"]["directed"] is directed
                if directed:
                    assert (await k.scheduler.step())["activity_id"]
                    assert (await adapter.dispatch_once())["status"] == "sent"
        row = adapter.status()["scenarios"][2]
        assert row["event_type"] == GROUP and row["count"] == 3
        assert row["reply"]["reply_to"] == "direct" and row["incoming"]["message_id"] == "room"
        assert calls[-1][0] == "/v2/groups/GROUP_test/messages"


async def seed(k, path, clock):
    """走签名收件、模型审阅、按原信投递和核对全部四条路径。"""
    setting(k, "tencent", enabled=True, app_id="101")
    cases = [
        (PRIVATE, "private-first"),
        (AT, "group-mention"),
        (GROUP, "lost-checked"),
        (GROUP, "denied-full"),
        (GROUP, "lost-last"),
        (AT, "group-second"),
        (AT, "group-third"),
    ]
    enable(
        k,
        ScriptedProvider(*(choice("reply", text="已核对时间") for _ in cases)),
        debounce_seconds=0,
        conversation_cooldown_seconds=0,
    )
    adapter = k.channels.get("tencent")
    async with admin(path, k) as client:
        client.headers["Authorization"] = "Bearer " + ADMIN
        assert (await challenge(client)).is_success
        for typ, mid in cases:
            clock.advance(seconds=3)
            event = packet(clock, typ, mid)
            assert (await signed(client, event)).is_success
            assert (await signed(client, event)).is_success
            turn = await k.scheduler.step()
            assert turn.get("activity_id"), (mid, turn)
            delivered = await adapter.dispatch_once()
            assert delivered["status"] == (
                "unknown"
                if mid.startswith("lost")
                else "failed"
                if mid.startswith("denied")
                else "sent"
            )
            if mid == "lost-checked":
                rec = await client.post(
                    "/api/deliveries/" + delivered["id"] + "/reconcile",
                    json={
                        "status": "sent",
                        "detail": "管理员在单独的测试接收端核对",
                        "receipt": {
                            "channel": "tencent",
                            "reply_to": mid,
                            "seq": 1,
                            "message_id": "manual-id",
                        },
                    },
                )
                assert rec.is_success, rec.text
        for i in range(29):
            receive(k, "用于检验翻页的留言 " + str(i))
        setting(k, "scheduler", enabled=False)
    return adapter.status()


async def test_account_scoped_receipts_survive_paging_restart_and_upgrade(
    tmp_path, clock, monkeypatch
):
    monkeypatch.setenv("MKBOT_TENCENT_SECRET", SECRET)
    with platform() as (url, calls), closing(Kernel(tmp_path, clock)) as k:
        monkeypatch.setattr("mkbot_channel_tencent.channel.API_BASE", url)
        state = await seed(k, tmp_path, clock)
        adapter = k.channels.get("tencent")
        matrix = {s["event_type"]: s for s in state["scenarios"]}
        assert {t: r["count"] for t, r in matrix.items()} == {PRIVATE: 1, AT: 3, GROUP: 3}
        assert matrix[PRIVATE]["reply"]["message_id"] == "reply-private-first"
        assert matrix[AT]["reply"]["reply_to"] == "group-third" and matrix[GROUP]["reply"] is None
        assert matrix[GROUP]["incoming"]["message_id"] == "lost-last"
        paths = [path for path, _ in calls]
        assert paths.count("/app/getAppAccessToken") == 2
        assert paths.count("/v2/users/USER_test/messages") == 1
        assert paths.count("/v2/groups/GROUP_test/messages") == 6
        assert all(d["msg_seq"] == 1 for p, d in calls if p.endswith("/messages"))
        issues = adapter.status("issues", 0, 1)
        assert issues["deliveries"][0]["reply_to"] == "lost-last" and issues["page"]["has_more"]
        assert adapter.status("issues", 1, 1)["deliveries"][0]["error"].endswith("403）")
        old = next(d for d in state["deliveries"] if d["reply_to"] == "lost-checked")
        assert old["confirmation"] == "operator" and old["message_id"] == "manual-id"
        eid = matrix[PRIVATE]["reply"]["event_id"]
        async with admin(tmp_path, k) as client:
            client.headers["Authorization"] = "Bearer " + ADMIN
            page = (
                await client.get(
                    "/api/inbox/page",
                    params={"anchor": eid, "limit": 6, "status": "pending", "q": "ignore"},
                )
            ).json()
            assert (
                page["offset"] == 30
                and page["status"] == "all"
                and eid in {e["id"] for e in page["items"]}
            )
            assert (await client.get("/api/inbox/page?anchor=missing")).status_code == 404
        for i in range(33):
            k.outbox.enqueue(
                "alternate" + str(i), "tencent:101:group:GROUP_test", {"text": "待发送"}
            )
        assert adapter.status()["scenarios"] == state["scenarios"]
        assert len(adapter.status("sent")["deliveries"]) == 5
        setting(k, "tencent", app_id="202")
        adapter.receive(*adapter.config(), packet(clock, PRIVATE, "private-first"))
        other = adapter.status()
        assert not other["deliveries"] and other["scenarios"][0]["count"] == 1
        assert (
            other["scenarios"][0]["incoming"]["event_id"] != eid
            and other["scenarios"][0]["reply"] is None
        )
        setting(k, "tencent", app_id="101", enabled=False)
        with k.db.transaction() as tx:
            tx.execute("ALTER TABLE tencent_messages DROP COLUMN event_type")
            # The historical settlement predates the explicit sender origin.
            tx.execute(
                "UPDATE audit SET data=json_remove(data,'$.origin') WHERE entity_id=? "
                "AND event_type='delivery.settled'",
                (matrix[PRIVATE]["reply"]["id"],),
            )
    with closing(Kernel(tmp_path, clock)) as reopened:
        adapter = reopened.channels.get("tencent")
        upgraded = adapter.status("sent")
        matrix = {s["event_type"]: s for s in upgraded["scenarios"]}
        assert {t: r["count"] for t, r in matrix.items()} == {PRIVATE: 1, AT: 3, GROUP: 3}
        assert not matrix[PRIVATE]["reply"] and not matrix[GROUP]["reply"]
        assert [d["confirmation"] for d in upgraded["deliveries"] if d["event_id"] == eid] == [
            "historical"
        ]
        assert matrix[AT]["reply"]["message_id"] == "reply-group-third"
        assert await adapter.dispatch_once() is None
