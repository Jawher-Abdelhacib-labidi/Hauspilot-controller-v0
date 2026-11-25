"""Simulator routes: DEVELOPMENT ONLY and UNAUTHENTICATED (as in the starter README).

They are mounted only when ENVIRONMENT is development or test, and must never reach a
customer network. ``POST /doors/{device_id}`` keeps the starter's contract.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Response

from ...runtime import Runtime
from ..deps import get_runtime
from ..schemas import (
    DeviceOut,
    DoorResult,
    DoorUpdate,
    SimActionIn,
    SimActionResult,
    SimDeviceIn,
    SimFaultIn,
    device_out,
)

router = APIRouter(prefix="/api/v1/simulator", tags=["simulator (development only)"])


def _sim(runtime: Runtime):
    if runtime.simulator is None:
        raise HTTPException(status_code=404, detail="the simulator is not enabled")
    return runtime.simulator


@router.post("/doors/{device_id}", response_model=DoorResult)
async def update_door(device_id: str, body: DoorUpdate, runtime: Runtime = Depends(get_runtime)):
    """Open or close a virtual door; the device is created on first use (409 if the id
    belongs to another kind, 422 for an invalid state)."""
    sim = _sim(runtime)
    await sim.ensure_device(device_id, "door_sensor")  # DeviceKindConflict -> 409
    result = await sim.act(device_id, "open" if body.state == "open" else "close")
    if result.status == "rejected":
        raise HTTPException(status_code=422, detail=result.reason)
    return DoorResult(device_id=device_id, state=body.state, event_id=result.event_id)


@router.post("/devices", response_model=DeviceOut, status_code=201)
async def create_device(body: SimDeviceIn, runtime: Runtime = Depends(get_runtime)):
    sim = _sim(runtime)
    await sim.ensure_device(body.id, body.kind, name=body.name, announce=True)
    device = runtime.devices.require(body.id)
    return device_out(device)


@router.post("/devices/{device_id}/actions", response_model=SimActionResult)
async def act(device_id: str, body: SimActionIn, runtime: Runtime = Depends(get_runtime)):
    """open/close, trigger/clear, set_temperature, switch, setpoint, activate/deactivate,
    disconnect/reconnect, replay (re-delivers the last event: test T07)."""
    sim = _sim(runtime)
    try:
        result = await sim.act(device_id, body.action, body.value)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return SimActionResult(device_id=device_id, status=result.status, event_id=result.event_id,
                           reason=result.reason)


@router.post("/devices/{device_id}/faults", status_code=204)
async def set_fault(device_id: str, body: SimFaultIn, runtime: Runtime = Depends(get_runtime)):
    """Fault injection: fail_commands (T11) or ignore_commands (unconfirmed)."""
    _sim(runtime).set_fault(device_id, body.fault, body.enabled)
    return Response(status_code=204)
