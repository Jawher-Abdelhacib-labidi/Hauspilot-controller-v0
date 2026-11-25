"""Automation Engine: deterministic rules that work offline (Handoff §3; M3 acceptance:
a virtual motion event turns on a virtual light while the cloud is disconnected).

Actions go through the normal command path (Device Manager), so validation, status tracking
and confirmation are identical to a command from the tablet.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING, Any

from ...persistence.records import AutomationRuleRecord, AutomationRunRecord
from ..capabilities import values_match
from ..contracts import (
    CommandStatus,
    Command,
    NormalizedEvent,
    new_id,
    utcnow,
)
from ..devices.manager import DeviceManager
from .models import AutomationRule

if TYPE_CHECKING:
    from ...persistence.ports import Store

log = logging.getLogger(__name__)
_OK = (CommandStatus.ACCEPTED, CommandStatus.CONFIRMED)


class AutomationEngine:
    def __init__(
        self,
        store: Store,
        devices: DeviceManager,
        *,
        mode_provider: Callable[[], str],
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._store = store
        self._devices = devices
        self._mode = mode_provider
        self._clock = clock
        self._rules: dict[str, AutomationRule] = {}
        self._last_run: dict[str, datetime] = {}

    async def start(self) -> None:
        async with self._store.read() as tx:
            records = await tx.automations.rules()
        self._rules = {}
        for rec in records:
            try:
                self._rules[rec.id] = AutomationRule.from_dict({**rec.definition, "id": rec.id,
                                                                "enabled": rec.enabled})
            except Exception:
                log.exception("ignoring invalid stored rule %s", rec.id)

    def rules(self) -> list[AutomationRule]:
        return sorted(self._rules.values(), key=lambda r: r.id)

    def get(self, rule_id: str) -> AutomationRule | None:
        return self._rules.get(rule_id)

    async def save_rule(self, rule: AutomationRule) -> AutomationRule:
        now = self._clock()
        async with self._store.transaction() as tx:
            existing = next((r for r in await tx.automations.rules() if r.id == rule.id), None)
            await tx.automations.save_rule(AutomationRuleRecord(
                rule.id, rule.name, rule.enabled, rule.to_dict(),
                existing.created_at if existing else now, now))
        self._rules[rule.id] = rule
        return rule

    async def delete_rule(self, rule_id: str) -> bool:
        async with self._store.transaction() as tx:
            removed = await tx.automations.delete_rule(rule_id)
        self._rules.pop(rule_id, None)
        self._last_run.pop(rule_id, None)
        return removed

    async def runs(self, rule_id: str | None = None, limit: int = 100) -> list[AutomationRunRecord]:
        async with self._store.read() as tx:
            return await tx.automations.recent_runs(rule_id, limit)

    # ------------------------------------------------------------------ evaluation
    async def on_event(self, event: NormalizedEvent) -> None:
        for rule in self.rules():
            t = rule.trigger
            if (rule.enabled and t.device_id == event.device_id and t.capability == event.capability
                    and (t.value is None or t.value == event.value)):
                try:
                    await self._run(rule, event)
                except Exception:
                    log.exception("automation %s failed", rule.id)

    def _condition_ok(self, rule: AutomationRule) -> tuple[bool, str | None]:
        for c in rule.conditions:
            if c.type == "device_state":
                device = self._devices.get(c.params["device_id"])
                state = device.states.get(c.params["capability"]) if device else None
                if state is None or not values_match(c.params["equals"], state.value):
                    return False, f"condition not met: {c.params['device_id']}.{c.params['capability']}"
            elif self._mode() not in c.params["in"]:
                return False, f"condition not met: security mode is {self._mode()}"
        return True, None

    async def _run(self, rule: AutomationRule, event: NormalizedEvent) -> None:
        now = self._clock()
        last = self._last_run.get(rule.id)
        if rule.cooldown_seconds and last and (now - last).total_seconds() < rule.cooldown_seconds:
            await self._record(rule, event, "skipped", {"reason": "cooldown"})
            return
        ok, reason = self._condition_ok(rule)
        if not ok:
            await self._record(rule, event, "skipped", {"reason": reason})
            return
        self._last_run[rule.id] = now
        results: list[dict[str, Any]] = []
        for a in rule.actions:
            rec = await self._devices.submit_command(Command(
                new_id(), a.device_id, a.capability, a.action, f"automation:{rule.id}", a.value))
            results.append({"command_id": rec.command_id, "device_id": a.device_id,
                            "status": rec.status.value, "code": rec.code})
        failed = any(r["status"] not in {s.value for s in _OK} for r in results)
        await self._record(rule, event, "failed" if failed else "executed", {"commands": results})

    async def _record(self, rule: AutomationRule, event: NormalizedEvent, status: str,
                      detail: dict[str, Any]) -> None:
        async with self._store.transaction() as tx:
            await tx.automations.add_run(AutomationRunRecord(
                new_id(), rule.id, status, self._clock(), event.event_id, detail))
