from __future__ import annotations

from fastapi import APIRouter, Depends

from ...runtime import Runtime
from ..deps import get_runtime

router = APIRouter(tags=["health"])


@router.get("/health/live")
async def live(runtime: Runtime = Depends(get_runtime)):
    """Process liveness. No readiness endpoint is defined yet (starter observation)."""
    return {"status": "ok", "controller_id": runtime.config.controller_id}
