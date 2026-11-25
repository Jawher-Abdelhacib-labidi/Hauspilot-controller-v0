"""Capability catalogue per device kind (Plan §6, §6.1; Handoff §3, §6).

What can be *read* and what can be *commanded* are recorded separately. Blinds and other
estimated positions (decision D9: measured vs estimated) are deliberately not modelled yet.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class CapabilityDef:
    name: str
    values: tuple[Any, ...] | None = None  # enumerated states
    minimum: float | None = None  # numeric range
    maximum: float | None = None
    unit: str | None = None
    actions: tuple[str, ...] = ()  # accepted commands; () means read-only

    @property
    def commandable(self) -> bool:
        return bool(self.actions)

    def accepts(self, value: Any) -> bool:
        """True if ``value`` is a legal reading or target. None means 'unknown reading'."""
        if value is None:
            return True
        if self.values is not None:
            return value in self.values
        if isinstance(value, bool) or not isinstance(value, int | float):
            return False
        if self.minimum is not None and value < self.minimum:
            return False
        return not (self.maximum is not None and value > self.maximum)


@dataclass(frozen=True, slots=True)
class KindDef:
    kind: str
    label: str
    primary: str  # capability summarised in the legacy ``devices.state`` column
    capabilities: tuple[CapabilityDef, ...]

    def capability(self, name: str) -> CapabilityDef | None:
        for cap in self.capabilities:
            if cap.name == name:
                return cap
        return None


_POWER = CapabilityDef("power", values=("on", "off"), actions=("turn_on", "turn_off"))
_BRIGHTNESS = CapabilityDef("brightness", minimum=0, maximum=100, unit="%", actions=("set",))
_CONTACT = CapabilityDef("contact", values=("open", "closed"))
_MOTION = CapabilityDef("motion", values=("detected", "clear"))
_TEMPERATURE = CapabilityDef("temperature", minimum=-50, maximum=100, unit="°C")
_SETPOINT = CapabilityDef("setpoint", minimum=5, maximum=35, unit="°C", actions=("set",))
_ALARM = CapabilityDef("alarm", values=("active", "idle"), actions=("activate", "deactivate"))
_STATUS = CapabilityDef("status", values=("idle", "recording", "streaming"))

KINDS: dict[str, KindDef] = {
    k.kind: k
    for k in (
        KindDef("door_sensor", "Door / window contact", "contact", (_CONTACT,)),
        KindDef("motion_sensor", "Motion sensor", "motion", (_MOTION,)),
        KindDef("temperature_sensor", "Temperature sensor", "temperature", (_TEMPERATURE,)),
        KindDef("light", "Light", "power", (_POWER, _BRIGHTNESS)),
        KindDef("smart_plug", "Smart plug", "power", (_POWER,)),
        KindDef("thermostat", "Thermostat", "temperature", (_TEMPERATURE, _SETPOINT)),
        KindDef("siren", "Siren", "alarm", (_ALARM,)),
        KindDef("camera", "Camera (status only)", "status", (_STATUS,)),
    )
}

_ACTION_TARGET = {"turn_on": "on", "turn_off": "off", "activate": "active", "deactivate": "idle"}


def expected_value(action: str, value: Any) -> Any:
    """The state that confirms a command (Plan §9.2: accepted is not confirmed)."""
    return value if action == "set" else _ACTION_TARGET.get(action)


def values_match(expected: Any, actual: Any) -> bool:
    if (
        isinstance(expected, int | float)
        and isinstance(actual, int | float)
        and not isinstance(expected, bool)
        and not isinstance(actual, bool)
    ):
        return math.isclose(expected, actual, abs_tol=0.5)
    return expected == actual


_EVENT_TYPES = {
    ("contact", "open"): "door_open",  # names kept from the starter (README flow)
    ("contact", "closed"): "door_closed",
    ("motion", "detected"): "motion_detected",
    ("motion", "clear"): "motion_cleared",
}


def event_type_for(capability: str, value: Any) -> str:
    """Human-readable event_type kept for compatibility with the starter's ``/events``."""
    if capability == "availability":
        return f"availability_{value}"
    try:
        known = _EVENT_TYPES.get((capability, value))
    except TypeError:  # unhashable value
        known = None
    return known or f"{capability}_{str(value).lower().replace(' ', '_')}"
