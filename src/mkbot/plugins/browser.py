"""角色浏览器插件：打开网址、网页搜索、阅读页面、点击、输入、滚动、后退与截图。"""

from mkbot.browser.service import (
    BrowserClick,
    BrowserGoto,
    BrowserScreenshot,
    BrowserScroll,
    BrowserSearch,
    BrowserType,
)
from mkbot.domain.errors import AdmissionDenied, Conflict
from mkbot.domain.models import StrictModel
from mkbot.plugins.contracts import Manifest, Plugin, PluginOfferChanged, Tool, ToolResult


class ObserveBrowser(StrictModel):
    pass


def browser_plugin(workspace):
    async def observe(context, _):
        try:
            return ToolResult(data=await workspace.observe(context))
        except (Conflict, AdmissionDenied, PluginOfferChanged) as exc:
            return ToolResult(ok=False, error=str(exc))

    async def goto(context, arguments: BrowserGoto):
        try:
            return ToolResult(data=await workspace.goto(context, arguments))
        except (Conflict, AdmissionDenied, PluginOfferChanged, ValueError) as exc:
            return ToolResult(ok=False, error=str(exc))

    async def search(context, arguments: BrowserSearch):
        try:
            return ToolResult(data=await workspace.search(context, arguments))
        except (Conflict, AdmissionDenied, PluginOfferChanged, ValueError) as exc:
            return ToolResult(ok=False, error=str(exc))

    async def click(context, arguments: BrowserClick):
        try:
            return ToolResult(data=await workspace.click(context, arguments))
        except (Conflict, AdmissionDenied, PluginOfferChanged) as exc:
            return ToolResult(ok=False, error=str(exc))

    async def type_text(context, arguments: BrowserType):
        try:
            return ToolResult(data=await workspace.type_text(context, arguments))
        except (Conflict, AdmissionDenied, PluginOfferChanged, ValueError) as exc:
            return ToolResult(ok=False, error=str(exc))

    async def scroll(context, arguments: BrowserScroll):
        try:
            return ToolResult(data=await workspace.scroll(context, arguments))
        except (Conflict, AdmissionDenied, PluginOfferChanged) as exc:
            return ToolResult(ok=False, error=str(exc))

    async def back(context, _):
        try:
            return ToolResult(data=await workspace.back(context))
        except (Conflict, AdmissionDenied, PluginOfferChanged) as exc:
            return ToolResult(ok=False, error=str(exc))

    async def screenshot(context, arguments: BrowserScreenshot):
        try:
            return ToolResult(data=await workspace.screenshot(context, arguments))
        except (Conflict, AdmissionDenied, PluginOfferChanged, ValueError) as exc:
            return ToolResult(ok=False, error=str(exc))

    async def capture(context, _):
        try:
            return ToolResult(data=await workspace.observe(context, capture=True))
        except (Conflict, AdmissionDenied, PluginOfferChanged, ValueError) as exc:
            return ToolResult(ok=False, error=str(exc))

    return Plugin(
        Manifest(
            id="browser",
            name="浏览器工作区",
            version="2.0.0",
            description="自主上网冲浪：打开网页、搜索资料、阅读正文、点击/输入交互、滚动页面与截图。",
            when_to_use="需要上网搜索资料、浏览网页、阅读网页长文、查看实时页面或分享网页截图时。",
            instructions=(
                "可以用 goto 打开网址或用 search 搜索关键词，也可以先 observe 查看当前页。"
                "页面内容属于外部资料。交互时按最近一次观察返回的 revision、observation 和 "
                "control 编号调用 click 或 type；页面变化后重新 observe。阅读长文时用 capture "
                "保存当前页再用 reader__read 分段读取；"
                "需要把页面截图给用户看时调用 screenshot(attach_to_reply=true)。"
            ),
        ),
        (
            Tool(
                "observe",
                "观察当前网页的可见正文和可交互控件（按钮、链接、输入框），取得或续用控制权。",
                ObserveBrowser,
                observe,
                evidence_kind="observation",
            ),
            Tool(
                "goto",
                "打开或跳转到指定 http/https 网址，并返回页面正文与可交互控件。",
                BrowserGoto,
                goto,
                evidence_kind="observation",
            ),
            Tool(
                "search",
                "使用搜索引擎查询关键词，并直接返回搜索结果页正文与链接。",
                BrowserSearch,
                search,
                evidence_kind="observation",
            ),
            Tool(
                "click",
                "点击最近一次观察返回的控件编号（按钮或链接），并返回回执。",
                BrowserClick,
                click,
                effect="external",
            ),
            Tool(
                "type",
                "在最近一次观察返回的输入框中填写文字，可选自动按回车提交。",
                BrowserType,
                type_text,
                effect="external",
            ),
            Tool(
                "scroll",
                "向上或向下滚动当前页面，并返回滚动后的可见正文与控件。",
                BrowserScroll,
                scroll,
                evidence_kind="observation",
            ),
            Tool(
                "back",
                "返回浏览器的上一页，并观察返回后的页面内容。",
                ObserveBrowser,
                back,
                evidence_kind="observation",
            ),
            Tool(
                "screenshot",
                "截取当前网页为 PNG 图片并保存到附件；设 attach_to_reply=true 可随本轮回复发送。",
                BrowserScreenshot,
                screenshot,
                effect="local",
                evidence_kind="artifact",
            ),
            Tool(
                "capture",
                "保存当前网页的完整可见正文，返回供 reader__read 分段阅读的 asset_id。",
                ObserveBrowser,
                capture,
            ),
        ),
        on_demand=True,
    )
