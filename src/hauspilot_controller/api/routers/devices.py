from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from ...domain.auth import Permission, Principal
from ...domain.contracts import Command, CommandRecord, CommandStatus, new_id
from ...domain.devices.models import DeviceSpec
from ...runtime import Runtime
from ..deps import get_runtime, require
from ..schemas import (
    CommandIn,
    CommandOut,
    DeviceDetailOut,
    DeviceIn,
    DeviceOut,
    command_out,
    device_detail_out,
    device_out,
)

router = APIRouter(prefix="/api/v1/devices", tags=["devices"])


def _command_http_status(record: CommandRecord) -> int:
    if record.status not in (CommandStatus.REJECTED, CommandStatus.EXPIRED, CommandStatus.FAILED):
        return 202  # accepted is NOT confirmed: poll the device or listen on the WebSocket
    if record.code == "unknown_device":
        return 404
    if record.code in ("device_unavailable", "adapter_unavailable"):
        return 409
    return 502 if record.status is CommandStatus.FAILED else 422


@router.get("", response_model=list[DeviceOut])
async def list_devices(
    runtime: Runtime = Depends(get_runtime), _: Principal = Depends(require(Permission.READ))
):
    return [device_out(d) for d in runtime.devices.devices()]


@router.get("/{device_id}", response_model=DeviceDetailOut)
async def get_device(
    device_id: str,
    runtime: Runtime = Depends(get_runtime),
    _: Principal = Depends(require(Permission.READ)),
):
    device = runtime.devices.get(device_id)
    if device is None:
        raise HTTPException(status_code=404, detail=f"unknown device {device_id!r}")
    return device_detail_out(device)


@router.put("/{device_id}", response_model=DeviceOut)
async def register_device(
    device_id: str,
    body: DeviceIn,
    runtime: Runtime = Depends(get_runtime),
    _: Principal = Depends(require(Permission.MANAGE_DEVICES)),
):
    """Create or update a device and map it to its integration (e.g. a Home Assistant entity).
    PROPOSED addition: the Handoff endpoint table has no registration route yet."""
    record = await runtime.devices.register(DeviceSpec(
        id=device_id, kind=body.kind, integration_source=body.integration_source,
        external_id=body.external_id, name=body.name, room_id=body.room_id,
        manufacturer=body.manufacturer, model=body.model,
        capabilities=tuple(body.capabilities) if body.capabilities is not None else None))
    return device_out(record)


@router.post("/{device_id}/commands", response_model=CommandOut, status_code=202)
async def send_command(
    device_id: str,
    body: CommandIn,
    runtime: Runtime = Depends(get_runtime),
    principal: Principal = Depends(require(Permission.COMMAND)),
):
    record = await runtime.devices.submit_command(Command(
        command_id=body.command_id or new_id(), device_id=device_id, capability=body.capability,
        action=body.action, requested_by=principal.subject, value=body.value))
    out = command_out(record)
    code = _command_http_status(record)
    if code != 202:
        return JSONResponse(status_code=code, content=jsonable_encoder(out))
    return out
