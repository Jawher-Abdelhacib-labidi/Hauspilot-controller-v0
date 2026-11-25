from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from ...domain.auth import Permission, Principal
from ...domain.security.models import SecurityMode
from ...runtime import Runtime
from ..deps import authenticated, get_runtime, require
from ..schemas import (
    ArmIn,
    SecurityEventOut,
    SecurityStatusOut,
    security_event_out,
    security_status_out,
)

router = APIRouter(prefix="/api/v1/security", tags=["security"])


@router.get("/status", response_model=SecurityStatusOut)
async def status(
    runtime: Runtime = Depends(get_runtime), _: Principal = Depends(require(Permission.READ))
):
    return security_status_out(runtime.security.status())


# arm/disarm only authenticate: the Security Engine checks the permission itself so that a
# denied attempt is recorded as a security event (test T12). PermissionDenied -> HTTP 403.
@router.post("/arm", response_model=SecurityStatusOut)
async def arm(
    body: ArmIn,
    runtime: Runtime = Depends(get_runtime),
    principal: Principal = Depends(authenticated),
):
    return security_status_out(await runtime.security.arm(SecurityMode(body.mode), principal))


@router.post("/disarm", response_model=SecurityStatusOut)
async def disarm(
    runtime: Runtime = Depends(get_runtime), principal: Principal = Depends(authenticated)
):
    return security_status_out(await runtime.security.disarm(principal))


@router.get("/events", response_model=list[SecurityEventOut])
async def security_events(
    limit: int = Query(100, ge=1, le=500),
    runtime: Runtime = Depends(get_runtime),
    _: Principal = Depends(require(Permission.READ)),
):
    return [security_event_out(e) for e in await runtime.security.recent_events(limit)]
