from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from ...domain.auth import Permission, Principal
from ...runtime import Runtime
from ..deps import get_runtime, require
from ..schemas import EventOut, event_out

router = APIRouter(prefix="/api/v1/events", tags=["events"])


@router.get("", response_model=list[EventOut])
async def list_events(
    limit: int = Query(100, ge=1, le=500),
    device_id: str | None = None,
    runtime: Runtime = Depends(get_runtime),
    _: Principal = Depends(require(Permission.READ)),
):
    """Latest events, newest first. Paging and filters beyond these two are still to define."""
    async with runtime.store.read() as tx:
        events = await tx.events.recent(limit, device_id)
    return [event_out(e) for e in events]
