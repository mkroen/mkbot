"""实例本地快照备份与还原接口。"""

import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import Field

from mkbot.domain.errors import Conflict
from mkbot.domain.models import StrictModel
from mkbot.runtime.clock import timestamp
from mkbot.runtime.kernel import Kernel
from mkbot.runtime.lifecycle import audit
from mkbot.storage.backups import BackupStore


class SavedPoint(StrictModel):
    point: str = Field(pattern=r"^[0-9a-f]{64}$")


def create_backup_router(kernel):
    router = APIRouter(prefix="/api/backups")
    dependency = Annotated[Kernel, Depends(kernel)]

    def store(k):
        source = k.db.path.resolve().parent
        return BackupStore(source.with_name(source.name + ".backups"), k.clock)

    async def run(operation, *args, **kwargs):
        try:
            return await asyncio.to_thread(operation, *args, **kwargs)
        except OSError as exc:
            raise Conflict("无法访问备份或还原目录：" + str(exc)) from None

    @router.get("")
    async def view(k: dependency):
        status = await run(store(k).status)
        restored = k.db.rows(
            "SELECT json_extract(data,'$.destination') AS destination,"
            "json_extract(data,'$.point') AS point,occurred_at FROM audit "
            "WHERE entity_id='main' AND event_type='backup.copy_ready' ORDER BY seq DESC LIMIT 1"
        )
        return status | {"restored": restored[0] if restored else None}

    @router.post("")
    async def capture(k: dependency, request: SavedPoint | None = None):
        return await run(store(k).capture, k.db.path.parent, request.point if request else None)

    @router.post("/verify")
    async def verify(request: SavedPoint, k: dependency):
        return await run(store(k).verify, request.point)

    @router.post("/restore")
    async def restore(request: SavedPoint, k: dependency):
        source = k.db.path.resolve().parent
        result = await run(store(k).restore_managed, source, request.point)
        with k.db.transaction() as tx:
            audit(
                tx,
                "backup.copy_ready",
                "main",
                {
                    "basis": request.point,
                    "point": result["point"],
                    "destination": result["destination"],
                },
                timestamp(k.clock.now()),
            )
        return result

    return router
