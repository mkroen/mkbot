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
