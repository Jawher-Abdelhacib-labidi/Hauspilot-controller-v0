from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Response

from ...domain.auth import Permission, Principal
from ...domain.automations.models import AutomationRule
from ...runtime import Runtime
from ..deps import get_runtime, require
from ..schemas import RunOut

router = APIRouter(prefix="/api/v1/automations", tags=["automations"])


@router.get("")
async def list_rules(
    runtime: Runtime = Depends(get_runtime), _: Principal = Depends(require(Permission.READ))
):
    """PROPOSED endpoints: rule configuration is not in the Handoff's endpoint table."""
    return [r.to_dict() for r in runtime.automations.rules()]


@router.put("/{rule_id}")
async def put_rule(
    rule_id: str,
    body: dict[str, Any] = Body(...),
    runtime: Runtime = Depends(get_runtime),
    _: Principal = Depends(require(Permission.MANAGE_AUTOMATIONS)),
):
    rule = AutomationRule.from_dict({**body, "id": rule_id})  # invalid -> RuleValidationError -> 422
    return (await runtime.automations.save_rule(rule)).to_dict()


@router.delete("/{rule_id}", status_code=204)
async def delete_rule(
    rule_id: str,
    runtime: Runtime = Depends(get_runtime),
    _: Principal = Depends(require(Permission.MANAGE_AUTOMATIONS)),
):
    if not await runtime.automations.delete_rule(rule_id):
        raise HTTPException(status_code=404, detail=f"unknown rule {rule_id!r}")
    return Response(status_code=204)


@router.get("/{rule_id}/runs", response_model=list[RunOut])
async def rule_runs(
    rule_id: str,
    limit: int = Query(50, ge=1, le=500),
    runtime: Runtime = Depends(get_runtime),
    _: Principal = Depends(require(Permission.READ)),
):
    runs = await runtime.automations.runs(rule_id, limit)
    return [RunOut(id=r.id, rule_id=r.rule_id, status=r.status, started_at=r.started_at,
                   event_id=r.event_id, detail=r.detail) for r in runs]
