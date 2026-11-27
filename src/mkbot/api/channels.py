from typing import Annotated

from fastapi import APIRouter, Depends

from mkbot.channels.routes import conversations
from mkbot.runtime.kernel import Kernel


def create_channel_router(kernel_dependency, adapter_types):
    router = APIRouter()
    KernelDependency = Annotated[Kernel, Depends(kernel_dependency)]

    @router.get("/api/channels")
    def adapters(k: KernelDependency):
        return k.channels.inventory()

    @router.get("/api/channels/conversations")
    def routes(k: KernelDependency):
        return conversations(k.db)

    for adapter in adapter_types:
        router.include_router(adapter.router(kernel_dependency))
    return router
