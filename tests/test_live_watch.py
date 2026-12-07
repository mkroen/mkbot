"""验证只读实时围观页 (/watch)、/api/live 时间线以及零干扰只读浏览器画面 (/api/browser/preview)。"""

from __future__ import annotations

from fastapi.testclient import TestClient

from mkbot.api.app import create_app
from mkbot.character.journal import JournalWrite
from mkbot.domain.models import ActivityRequest

PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc`\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


class FakePeekDriver:
    supports_navigation = True

    def __init__(self):
        self.page = object()
        self.binding = None
        self.peek_calls = 0

    def peek_screenshot(self):
        self.peek_calls += 1
        return PNG_1X1, "https://www.bilibili.com/", "哔哩哔哩"

    def close(self):
        self.page = None


def test_watch_page_live_api_and_non_intrusive_preview(tmp_path, clock):
    token = "test-live-watch-admin-token"
    headers = {"Authorization": f"Bearer {token}"}
    with TestClient(create_app(tmp_path, token, clock=clock)) as client:
        live_page = client.get("/live")
        assert live_page.status_code == 200
        assert "只读" in live_page.text
        assert "script-src 'self'" in live_page.headers["content-security-policy"]
        assert "onclick=" not in live_page.text and "style=" not in live_page.text

        old_watch = client.get("/watch", follow_redirects=False)
        assert old_watch.status_code == 307 and old_watch.headers["location"] == "/live"

        admin_page = client.get("/admin")
        assert admin_page.status_code == 200 and "管理工作台" in admin_page.text

        for asset in ("watch.mjs", "watch-app.mjs"):
            r = client.get(f"/static/{asset}")
            assert r.status_code == 200 and len(r.text) > 100

        assert client.get("/api/live").status_code == 401
        assert client.get("/api/browser/preview").status_code == 401
        assert client.get("/api/browser/preview", headers=headers).status_code == 404

        k = client.app.state.kernel
        k.journal.write(
            JournalWrite(
                kind="thought", title="测试冲浪小记", content="刚逛完 B 站和豆瓣，很开心～"
            )
        )

        # Simulate an active character activity owning the browser workspace.
        act = k.activities.create(
            ActivityRequest(kind="idle", goal="上网冲浪", origin="autonomous")
        )
        with k.db.transaction() as tx:
            tx.execute(
                "UPDATE browser_workspace SET url=?,audience='@self',owner=?,revision=7,"
                "state='ready',page_state='ready' WHERE id=1",
                ("https://www.bilibili.com/", act["id"]),
            )
        fake_driver = FakePeekDriver()
        k.browser.driver = fake_driver

        # Non-intrusive preview must return PNG WITHOUT changing owner or revision!
        shot = client.get("/api/browser/preview", headers=headers)
        assert shot.status_code == 200
        assert shot.headers["content-type"] == "image/png"
        assert shot.content == PNG_1X1
        assert fake_driver.peek_calls == 1

        bw = k.browser.status()
        assert bw["owner"] == act["id"]
        assert bw["revision"] == 7

        # /api/live reflects character, journal, preview availability, and category filters.
        live = client.get("/api/live", headers=headers)
        assert live.status_code == 200
        body = live.json()
        assert body["read_only"] is True
        assert body["browser"]["has_preview"] is True
        assert body["browser"]["url"] == "https://www.bilibili.com/"
        assert body["browser"]["title"] == "哔哩哔哩"
        assert any(
            item["category"] == "journal" and "测试冲浪小记" in item["title"]
            for item in body["timeline"]
        )
        assert body["stats"]["journals"] == 1

        for cat in ("all", "browse", "journal", "chat", "memory", "activity"):
            res = client.get(f"/api/live?category={cat}", headers=headers)
            assert res.status_code == 200, cat


def test_watch_password_grants_readonly_access_only(tmp_path, clock, monkeypatch):
    monkeypatch.delenv("MKBOT_ADMIN_PASSWORD", raising=False)
    monkeypatch.setenv("MKBOT_WATCH_PASSWORD", "pass-only-8")
    admin_token = "test-admin-token-for-watch-isolation"
    watch_headers = {"Authorization": "Bearer pass-only-8"}
    wrong_headers = {"Authorization": "Bearer wrong-pass"}

    with TestClient(create_app(tmp_path, admin_token, clock=clock)) as client:
        k = client.app.state.kernel
        k.browser.driver = FakePeekDriver()

        assert client.get("/api/live", headers=wrong_headers).status_code == 401
        assert client.get("/api/live", headers=watch_headers).status_code == 200
        assert client.get("/api/browser/preview", headers=watch_headers).status_code == 200

        # Watch password must NEVER unlock admin/write endpoints.
        assert client.get("/api/status", headers=watch_headers).status_code == 401
        assert client.get("/api/config/persona", headers=watch_headers).status_code == 401
        assert client.post("/api/browser/observe", headers=watch_headers).status_code == 401


def test_admin_password_unlocks_both_admin_and_live_panels(tmp_path, clock, monkeypatch):
    monkeypatch.setenv("MKBOT_ADMIN_PASSWORD", "shared-pass-8")
    monkeypatch.delenv("MKBOT_WATCH_PASSWORD", raising=False)
    admin_token = "test-admin-token-for-shared-password"
    pw_headers = {"Authorization": "Bearer shared-pass-8"}
    wrong_headers = {"Authorization": "Bearer nope"}

    with TestClient(create_app(tmp_path, admin_token, clock=clock)) as client:
        k = client.app.state.kernel
        k.browser.driver = FakePeekDriver()

        assert client.get("/api/status", headers=wrong_headers).status_code == 401
        assert client.get("/api/live", headers=wrong_headers).status_code == 401
        assert client.get("/api/status", headers=pw_headers).status_code == 200
        assert client.get("/api/config/persona", headers=pw_headers).status_code == 200
        assert client.get("/api/live", headers=pw_headers).status_code == 200
        assert client.get("/api/browser/preview", headers=pw_headers).status_code == 200


def test_operator_interactive_browser_takeover_requires_owner_and_admin_auth(
    tmp_path, clock, monkeypatch
):
    monkeypatch.delenv("MKBOT_ADMIN_PASSWORD", raising=False)
    monkeypatch.setenv("MKBOT_WATCH_PASSWORD", "watch-only-8")
    admin_token = "test-admin-token-for-takeover"
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    watch_headers = {"Authorization": "Bearer watch-only-8"}

    class FakeInteractiveDriver(FakePeekDriver):
        def __init__(self):
            super().__init__()
            self.actions = []

        def interact(self, action, authorize, **kwargs):
            authorize()
            self.actions.append((action, kwargs))
            return "https://www.bilibili.com/login", "登录 - 哔哩哔哩"

    with TestClient(create_app(tmp_path, admin_token, clock=clock)) as client:
        assert client.get("/static/browser-takeover.mjs").status_code == 200
        k = client.app.state.kernel
        driver = FakeInteractiveDriver()
        k.browser.driver = driver
        with k.db.transaction() as tx:
            tx.execute(
                "UPDATE browser_workspace SET url=?,audience='@self',owner=NULL,revision=3,"
                "state='ready',page_state='ready' WHERE id=1",
                ("https://www.bilibili.com/",),
            )

        # Watch-only password must be rejected on /interact.
        assert (
            client.post(
                "/api/browser/interact",
                headers=watch_headers,
                json={"action": "click", "x": 100, "y": 100},
            ).status_code
            == 401
        )
        # Must fail with 409 before operator claims ownership.
        assert (
            client.post(
                "/api/browser/interact",
                headers=admin_headers,
                json={"action": "click", "x": 100, "y": 100},
            ).status_code
            == 409
        )
        # Validation checks.
        assert (
            client.post(
                "/api/browser/interact",
                headers=admin_headers,
                json={"action": "key", "key": "F12"},
            ).status_code
            == 422
        )

        # Claim operator ownership and verify click + type + wheel + url update.
        with k.db.transaction() as tx:
            tx.execute("UPDATE browser_workspace SET owner='operator' WHERE id=1")
        res = client.post(
            "/api/browser/interact",
            headers=admin_headers,
            json={"action": "click", "x": 640, "y": 320},
        )
        assert res.status_code == 200
        assert res.json()["url"] == "https://www.bilibili.com/login"
        assert driver.actions[-1][0] == "click"
        assert k.browser.status()["url"] == "https://www.bilibili.com/login"

        res2 = client.post(
            "/api/browser/interact",
            headers=admin_headers,
            json={"action": "type", "text": "千夜子", "submit": True},
        )
        assert res2.status_code == 200
        assert driver.actions[-1][0] == "type"
        assert driver.actions[-1][1]["text"] == "千夜子"


def test_disable_auth_mode_allows_lan_and_basic_auth_proxy(tmp_path, clock, monkeypatch):
    monkeypatch.delenv("MKBOT_ADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("MKBOT_WATCH_PASSWORD", raising=False)
    monkeypatch.setenv("MKBOT_DISABLE_AUTH", "1")
    admin_token = "test-admin-token-for-auth-disabled"

    with TestClient(create_app(tmp_path / "open", admin_token, clock=clock)) as client:
        k = client.app.state.kernel
        k.browser.driver = FakePeekDriver()

        health = client.get("/healthz")
        assert health.status_code == 200
        assert health.json()["auth_required"] is False

        assert client.get("/api/status").status_code == 200
        assert client.get("/api/live").status_code == 200
        assert client.get("/api/browser/preview").status_code == 200
        assert client.post("/api/lifecycle/pause").status_code == 200
        assert client.post("/api/lifecycle/resume").status_code == 200

    monkeypatch.delenv("MKBOT_DISABLE_AUTH", raising=False)
    with TestClient(create_app(tmp_path / "guarded", admin_token, clock=clock)) as guarded:
        assert guarded.get("/healthz").json()["auth_required"] is True
        assert guarded.get("/api/status").status_code == 401
        assert guarded.get("/api/live").status_code == 401
