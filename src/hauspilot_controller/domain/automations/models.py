"""Automation rule model: deterministic trigger / condition / action (Handoff §3, M3).

PROPOSED JSON shape (stored as-is in ``automation_rules.definition``)::

    {"id": "motion-light", "name": "...", "enabled": true, "cooldown_seconds": 0,
     "trigger": {"device_id": "hall_motion", "capability": "motion", "value": "detected"},
     "conditions": [{"type": "device_state", "device_id": "hall_light",
                     "capability": "power", "equals": "off"},
                    {"type": "security_mode", "in": ["disarmed", "home"]}],
     "actions": [{"device_id": "hall_light", "capability": "power", "action": "turn_on"}]}
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from ..errors import RuleValidationError

_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,79}$")
CONDITION_TYPES = {"device_state", "security_mode"}


@dataclass(frozen=True, slots=True)
class Trigger:
    device_id: str
    capability: str
    value: Any = None  # None = any value


@dataclass(frozen=True, slots=True)
class Condition:
    type: str
    params: dict[str, Any]


@dataclass(frozen=True, slots=True)
class Action:
    device_id: str
    capability: str
    action: str
    value: Any = None


@dataclass(frozen=True, slots=True)
class AutomationRule:
    id: str
    name: str
    trigger: Trigger
    actions: tuple[Action, ...]
    conditions: tuple[Condition, ...] = ()
    enabled: bool = True
    cooldown_seconds: float = 0.0

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AutomationRule:
        def need(obj: dict[str, Any], key: str, where: str) -> Any:
            if not isinstance(obj, dict) or obj.get(key) in (None, ""):
                raise RuleValidationError(f"{where}: {key!r} is required")
            return obj[key]

        rule_id = need(data, "id", "rule")
        if not isinstance(rule_id, str) or not _ID.match(rule_id):
            raise RuleValidationError("rule id must match [a-z0-9][a-z0-9_-]* (max 80 chars)")
        trig = need(data, "trigger", "rule")
        trigger = Trigger(need(trig, "device_id", "trigger"), need(trig, "capability", "trigger"),
                          trig.get("value"))
        raw_actions = data.get("actions")
        if not isinstance(raw_actions, list) or not raw_actions:
            raise RuleValidationError("rule needs at least one action")
        actions = tuple(
            Action(need(a, "device_id", "action"), need(a, "capability", "action"),
                   need(a, "action", "action"), a.get("value"))
            for a in raw_actions
        )
        conditions = []
        for c in data.get("conditions") or []:
            ctype = need(c, "type", "condition")
            if ctype not in CONDITION_TYPES:
                raise RuleValidationError(f"unknown condition type {ctype!r}")
            if ctype == "device_state":
                for key in ("device_id", "capability", "equals"):
                    need(c, key, "device_state condition")
            elif not isinstance(c.get("in"), list) or not c["in"]:
                raise RuleValidationError("security_mode condition needs a non-empty 'in' list")
            conditions.append(Condition(ctype, {k: v for k, v in c.items() if k != "type"}))
        cooldown = float(data.get("cooldown_seconds", 0) or 0)
        if cooldown < 0:
            raise RuleValidationError("cooldown_seconds must be >= 0")
        for a in actions:  # a rule commanding its own trigger would loop forever
            if (a.device_id, a.capability) == (trigger.device_id, trigger.capability):
                raise RuleValidationError("an action must not command the device that triggers it")
        return cls(rule_id, str(data.get("name") or rule_id), trigger, actions, tuple(conditions),
                   bool(data.get("enabled", True)), cooldown)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "enabled": self.enabled,
            "cooldown_seconds": self.cooldown_seconds,
            "trigger": {"device_id": self.trigger.device_id, "capability": self.trigger.capability,
                        "value": self.trigger.value},
            "conditions": [{"type": c.type, **c.params} for c in self.conditions],
            "actions": [{"device_id": a.device_id, "capability": a.capability, "action": a.action,
                         "value": a.value} for a in self.actions],
        }
