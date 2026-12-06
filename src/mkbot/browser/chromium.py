"""用独立配置目录启动 Chromium。支持自主导航、输入、滚动、后退、截图与隔离世界观察。"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from contextlib import suppress
from importlib.resources import files
from urllib.parse import urlsplit

from mkbot.assets.web import MAX_WEB_BYTES
from mkbot.domain.errors import Conflict

logger = logging.getLogger(__name__)


def _brief_error(exc: Exception) -> str:
    line = (str(exc).strip().splitlines() or [""])[0]
    line = re.sub(r"https?://\S+", "<url>", line)
    summary = f"{type(exc).__name__}: {line[:140]}" if line else type(exc).__name__
    return summary


class BrowserUnavailable(Conflict):
    pass


class Chromium:
    supports_navigation = True

    def __init__(self, profiles):
        self.profiles = profiles
        self.playwright = self.context = self.page = self.session = None
        self.origin = None
        self.binding = None
        self.allow_cross_origin = False
        self.script = files(__package__).joinpath("page.js").read_text("utf-8")

    def open(self, url, audience, visible, *, allow_cross_origin: bool = False):
        self.close()
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            raise BrowserUnavailable("请安装 mkbot 的 browser 可选依赖") from None
        channel = os.environ.get("MKBOT_BROWSER_CHANNEL", "chrome")
        if channel not in ("chrome", "msedge", "chromium"):
            raise BrowserUnavailable("浏览器渠道须为 chrome、msedge 或 chromium")
        target = urlsplit(url)
        self.origin = f"{target.scheme}://{target.netloc}"
        self.allow_cross_origin = bool(allow_cross_origin)
        profile_key = audience if allow_cross_origin else f"{audience}\n{self.origin}"
        scope = hashlib.sha256(profile_key.encode()).hexdigest()
        try:
            self.playwright = sync_playwright().start()
            self.context = self.playwright.chromium.launch_persistent_context(
                self.profiles / scope,
                channel=channel,
                headless=not visible,
                viewport={"width": 1280, "height": 800},
                accept_downloads=False,
                chromium_sandbox=True,
                timeout=15_000,
            )
            self.page = self.context.pages[0] if self.context.pages else self.context.new_page()
            self.page.goto(url, wait_until="domcontentloaded", timeout=15_000)
            self.session = self.context.new_cdp_session(self.page)
            current_origin = self.page.evaluate("location.origin")
            if not allow_cross_origin and current_origin != self.origin:
                raise BrowserUnavailable("起始页已跳转到其他网站，请核对绑定地址")
            self.origin = current_origin or self.origin
            self.binding = (url, audience, bool(visible))
        except BrowserUnavailable:
            self.close()
            raise
        except Exception as exc:
            logger.warning("打开独立浏览器失败 (channel=%s): %s", channel, _brief_error(exc))
            self.close()
            raise BrowserUnavailable(
                f"无法打开独立浏览器，请核对浏览器安装、起始页和配置目录（{_brief_error(exc)}）"
            ) from None

    def check(self):
        if not self.session or self.page.is_closed():
            raise BrowserUnavailable("浏览器窗口已关闭，请重新打开工作区")
        try:
            return self.session.send("Page.getFrameTree")["frameTree"]["frame"]["id"]
        except Exception:
            raise BrowserUnavailable("浏览器连接已中断，请重新打开工作区") from None

    def navigate(self, url, authorize):
        self.check()
        authorize()
        try:
            self.page.goto(url, wait_until="domcontentloaded", timeout=15_000)
            self.origin = self.page.evaluate("location.origin")
            if self.binding:
                self.binding = (self.page.url, self.binding[1], self.binding[2])
            return self.page.url
        except Exception as exc:
            logger.warning("浏览器页面跳转失败: %s", _brief_error(exc))
            raise BrowserUnavailable(
                f"页面跳转失败或超时，请核对网址和网络连接（{_brief_error(exc)}）"
            ) from None

    def go_back(self, authorize):
        self.check()
        authorize()
        try:
            self.page.go_back(wait_until="domcontentloaded", timeout=12_000)
            self.origin = self.page.evaluate("location.origin")
            return self.page.url
        except Exception:
            raise BrowserUnavailable("浏览器无法后退到上一页") from None

    def screenshot(self, full_page, authorize) -> tuple[bytes, str, str]:
        self.check()
        authorize()
        try:
            raw = self.page.screenshot(type="png", full_page=bool(full_page), timeout=10_000)
            return raw, self.page.url, self.page.title()[:180]
        except Exception:
            raise BrowserUnavailable("浏览器截图失败") from None

    def peek_screenshot(self) -> tuple[bytes, str, str] | None:
        """只读抓取当前视口截图，不检查或变更控制权，异常时静默返回 None。"""
        if not self.page or self.page.is_closed():
            return None
        try:
            raw = self.page.screenshot(type="png", full_page=False, timeout=4_000)
            return raw, self.page.url, (self.page.title() or "")[:180]
        except Exception:
            return None

    def interact(
        self,
        action: str,
        authorize,
        *,
        x: float | None = None,
        y: float | None = None,
        button: str = "left",
        click_count: int = 1,
        delta_x: float = 0.0,
        delta_y: float = 0.0,
        text: str = "",
        submit: bool = False,
        key: str = "",
    ) -> tuple[str, str]:
        """人工接管模式下的直接鼠标/键盘/导航交互。"""
        self.check()
        authorize()
        try:
            if action == "click":
                if x is None or y is None:
                    raise ValueError("点击操作需要提供坐标 x 和 y")
                self.page.mouse.click(x, y, button=button, click_count=click_count)
                self.page.wait_for_timeout(250)
                with suppress(Exception):
                    self.page.wait_for_load_state("domcontentloaded", timeout=1_500)
            elif action == "wheel":
                if x is not None and y is not None:
                    self.page.mouse.move(x, y)
                self.page.mouse.wheel(delta_x, delta_y)
                self.page.wait_for_timeout(180)
            elif action == "type":
                if text:
                    self.page.keyboard.insert_text(text)
                if submit:
                    self.page.keyboard.press("Enter")
                    with suppress(Exception):
                        self.page.wait_for_load_state("domcontentloaded", timeout=3_000)
                self.page.wait_for_timeout(200)
            elif action == "key":
                if not key:
                    raise ValueError("按键操作需要提供键名")
                self.page.keyboard.press(key)
                self.page.wait_for_timeout(200)
                with suppress(Exception):
                    self.page.wait_for_load_state("domcontentloaded", timeout=1_500)
            elif action == "back":
                with suppress(Exception):
                    self.page.go_back(wait_until="domcontentloaded", timeout=10_000)
            elif action == "forward":
                with suppress(Exception):
                    self.page.go_forward(wait_until="domcontentloaded", timeout=10_000)
            elif action == "reload":
                self.page.reload(wait_until="domcontentloaded", timeout=15_000)
            else:
                raise ValueError(f"不支持的交互动作：{action}")
            self.origin = self.page.evaluate("location.origin")
            if self.binding:
                self.binding = (self.page.url, self.binding[1], self.binding[2])
            return self.page.url, (self.page.title() or "")[:180]
        except ValueError:
            raise
        except Exception as exc:
            logger.warning("人工接管浏览器交互失败 (%s): %s", action, _brief_error(exc))
            raise BrowserUnavailable(f"浏览器交互失败（{_brief_error(exc)}）") from None

    def perform(
        self,
        action,
        observation,
        control,
        authorize,
        *,
        text_input: str | None = None,
        scroll_delta: int = 0,
        submit: bool = False,
    ):
        frame = self.check()
        try:
            world = self.session.send(
                "Page.createIsolatedWorld", {"frameId": frame, "worldName": "mkbot-workspace"}
            )
        except Exception:
            raise BrowserUnavailable("浏览器连接已中断，请重新打开工作区") from None
        arguments = json.dumps(
            [
                action,
                self.origin,
                observation,
                control,
                MAX_WEB_BYTES,
                self.allow_cross_origin,
                text_input,
                scroll_delta,
            ]
        )
        parameters = {
            "contextId": world["executionContextId"],
            "expression": f"{self.script}(...{arguments})",
            "returnByValue": True,
            "userGesture": action in ("click", "type"),
            "timeout": 4000,
        }
        authorize()
        try:
            response = self.session.send("Runtime.evaluate", parameters)
        except Exception:
            raise BrowserUnavailable("浏览器连接中断，请核对页面的实际状态") from None
        if response.get("exceptionDetails") or "value" not in response["result"]:
            raise BrowserUnavailable("页面执行中断，请核对浏览器中的实际状态")
        result = response["result"]["value"]
        if result.get("refused"):
            raise Conflict(result["refused"])
        if action == "type" and submit:
            with suppress(Exception):
                self.page.keyboard.press("Enter")
                self.page.wait_for_load_state("domcontentloaded", timeout=5000)
        return result

    def close(self):
        if self.context:
            with suppress(Exception):
                self.context.close()
        if self.playwright:
            with suppress(Exception):
                self.playwright.stop()
        self.playwright = self.context = self.page = self.session = None
        self.binding = None
        self.allow_cross_origin = False
