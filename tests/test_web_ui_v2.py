"""验证新版 6 模块零构建 Web UI 与其依赖的核心管理接口。"""

from __future__ import annotations

from fastapi.testclient import TestClient

from mkbot.api.app import create_app


def test_web_ui_v2_serves_clean_csp_assets_and_api_endpoints(tmp_path, clock):
    token = "test-web-ui-v2-admin-token"
    with TestClient(create_app(tmp_path, token, clock=clock)) as client:
        index = client.get("/")
        assert index.status_code == 200
        assert "私聊对话" in index.text and "插件与 MCP" in index.text
        assert "script-src 'self'" in index.headers["content-security-policy"]
        assert "onclick=" not in index.text and "style=" not in index.text

        for asset in ("style.css", "api.mjs", "chat.mjs", "views.mjs", "app.mjs"):
            resp = client.get(f"/static/{asset}")
            assert resp.status_code == 200, asset
            assert len(resp.text) > 100

        headers = {"Authorization": f"Bearer {token}"}
        for path in (
            "/healthz",
            "/api/status",
            "/api/chat/conversations",
            "/api/chat/route",
            "/api/character/body",
            "/api/journal",
            "/api/plans",
            "/api/browser",
            "/api/memory",
            "/api/people",
            "/api/channels",
            "/api/plugins",
            "/api/mcp/servers",
            "/api/backups",
            "/api/config/persona",
            "/api/config/models",
            "/api/config/scheduler",
            "/api/config/browser",
            "/api/config/mcp",
        ):
            r = client.get(path, headers=headers)
            assert r.status_code == 200, (path, r.status_code, r.text)


def test_detailed_console_serves_all_modules_and_backend_endpoints(tmp_path, clock, monkeypatch):
    monkeypatch.setenv("MKBOT_DISABLE_AUTH", "1")
    token = "test-console-admin-token-0000"
    with TestClient(create_app(tmp_path, token, clock=clock)) as client:
        page = client.get("/console")
        assert page.status_code == 200
        assert "单轮诊断" in page.text and "主动联系" in page.text
        assert "script-src 'self'" in page.headers["content-security-policy"]
        assert "onclick=" not in page.text and "style=" not in page.text
        assert "/static/console/app.js" in page.text

        for asset in (
            "style.css",
            "chat.css",
            "app.js",
            "affect.mjs",
            "body.mjs",
            "chat.mjs",
            "chat-format.mjs",
            "commitments.mjs",
            "consolidation.mjs",
            "curiosity.mjs",
            "diagnostics.mjs",
            "memory-dependencies.mjs",
            "memory-review.mjs",
            "outreach.mjs",
            "plan-changes.mjs",
            "plan-followup.mjs",
            "root-budgets.mjs",
            "self-context.mjs",
        ):
            resp = client.get(f"/static/console/{asset}")
            assert resp.status_code == 200, asset
            assert len(resp.text) > 100

        for path in (
            "/healthz",
            "/api/status",
            "/api/statistics?hours=24",
            "/api/scheduler",
            "/api/activities",
            "/api/inbox",
            "/api/character/body",
            "/api/character/affect",
            "/api/plans",
            "/api/curiosity",
            "/api/memory",
            "/api/memory-consolidation",
            "/api/people",
            "/api/outreach",
            "/api/memory-reviews",
            "/api/plugins",
            "/api/usage",
            "/api/root-budgets",
            "/api/audit",
            "/api/diagnostics/activities",
        ):
            r = client.get(path)
            assert r.status_code == 200, (path, r.status_code, r.text)

        self_ctx = client.post("/api/character/self-context", json={"audience": "@self"})
        assert self_ctx.status_code == 200, self_ctx.text
