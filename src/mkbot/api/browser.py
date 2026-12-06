"""浏览器配置、自主导航、人工接管与实时截图接口。"""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response

from mkbot.browser.service import (
    BrowserGoto,
    BrowserOpen,
    BrowserReview,
    BrowserRevision,
    BrowserScreenshot,
    BrowserTransfer,
    OperatorClick,
    OperatorInteract,
)
from mkbot.runtime.kernel import Kernel


def create_browser_router(kernel_dependency, *, preview_dependency=None):
    router = APIRouter(prefix="/api/browser")
    KernelDependency = Annotated[Kernel, Depends(kernel_dependency)]
    PreviewDependency = Annotated[Kernel, Depends(preview_dependency or kernel_dependency)]

    @router.get("")
    def status(k: KernelDependency):
        return k.browser.status()

    @router.post("/open")
    async def configure(request: BrowserOpen, k: KernelDependency):
        return await k.browser.configure(request)

    @router.post("/navigate")
    async def navigate(request: BrowserGoto, k: KernelDependency):
        return await k.browser.goto(None, request)

    @router.post("/control")
    async def transfer(request: BrowserTransfer, k: KernelDependency):
        return await k.browser.transfer(request)

    @router.post("/close")
    async def close(request: BrowserRevision, k: KernelDependency):
        return await k.browser.unbind(request)

    @router.post("/observe")
    async def observe(k: KernelDependency):
        return await k.browser.observe()

    @router.get("/preview")
    async def preview(
        k: PreviewDependency,
        live: bool = Query(default=True),
    ):
        snap = await k.browser.preview_screenshot(live=live)
        if not snap:
            raise HTTPException(404, "暂无可预览的浏览器画面")
        headers = {
            "Cache-Control": "private, no-store",
            "X-Preview-Captured-At": snap["captured_at"],
        }
        return Response(snap["bytes"], media_type="image/png", headers=headers)

    @router.get("/screenshot")
    async def screenshot(
        k: KernelDependency,
        full_page: bool = Query(default=False),
    ):
        raw = await k.browser.operator_screenshot(BrowserScreenshot(full_page=full_page))
        return Response(
            raw,
            media_type="image/png",
            headers={"Cache-Control": "private, no-store"},
        )

    @router.post("/click")
    async def click(request: OperatorClick, k: KernelDependency):
        return await k.browser.click(None, request, operator_key=request.request_id)

    @router.post("/interact")
    async def interact(request: OperatorInteract, k: KernelDependency):
        return await k.browser.operator_interact(request)

    @router.post("/actions/{key}/review")
    def review(key: str, request: BrowserReview, k: KernelDependency):
        return k.browser.review(key, request)

    return router
