"""Pure mapping between Home Assistant entities and HausPilot capabilities (IOT-07).

No I/O here, so it is fully unit-testable. HA entity ids are *external ids*: the Device
Manager maps them to stable HausPilot device ids; they are never used as identity.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from ...domain.contracts import AVAILABILITY_CAPABILITY, AdapterEvent, Availability, from_iso

SOURCE = "home_assistant"
CONTACT_CLASSES = {"door", "window", "garage_door", "opening"}
MOTION_CLASSES = {"motion", "occupancy", "presence", "moving"}


def parse_timestamp(text: str | None, default: datetime) -> datetime:
    if not text:
        return default
    try:
        return from_iso(text)
    except ValueError:
        return default


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def normalise_state(
    entity_id: str,
    state: str | None,
    attributes: dict[str, Any] | None,
    timestamp: datetime,
    *,
    initial: bool = False,
) -> list[AdapterEvent]:
    """Turn one HA state object into zero or more normalised adapter events."""
    attrs = attributes or {}
    domain = entity_id.split(".", 1)[0]

    def ev(capability: str, value: Any, availability: Availability = Availability.ONLINE):
        return AdapterEvent(SOURCE, entity_id, capability, value, timestamp, availability,
                            None, initial)

    if state in (None, "unavailable", "unknown"):
        offline = state != "unknown"
        value = "offline" if offline else "unknown"
        return [ev(AVAILABILITY_CAPABILITY, value, Availability(value))]
    device_class = attrs.get("device_class")
    if domain == "binary_sensor":
        if device_class in CONTACT_CLASSES:
            return [ev("contact", "open" if state == "on" else "closed")]
        if device_class in MOTION_CLASSES:
            return [ev("motion", "detected" if state == "on" else "clear")]
        return []
    if domain == "sensor":
        if device_class != "temperature":
            return []
        try:
            value = float(state)
        except ValueError:
            return []
        if attrs.get("unit_of_measurement") == "°F":
            value = round((value - 32) * 5 / 9, 2)
        return [ev("temperature", value)]
    if domain in ("light", "switch"):
        events = [ev("power", "on" if state == "on" else "off")]
        brightness = _number(attrs.get("brightness"))
        if domain == "light" and state == "on" and brightness is not None:
            events.append(ev("brightness", round(brightness / 255 * 100)))
        return events
    if domain == "climate":
        events = []
        current, target = _number(attrs.get("current_temperature")), _number(attrs.get("temperature"))
        if current is not None:
            events.append(ev("temperature", current))
        if target is not None:
            events.append(ev("setpoint", target))
        return events
    if domain == "siren":
        return [ev("alarm", "active" if state == "on" else "idle")]
    if domain == "camera":
        return [ev("status", state)] if state in ("idle", "recording", "streaming") else []
    return []


def command_to_service(
    entity_id: str, capability: str, action: str, value: Any
) -> tuple[str, str, dict[str, Any]] | None:
    """Map a HausPilot command to (domain, service, data); None if unsupported."""
    domain = entity_id.split(".", 1)[0]
    data: dict[str, Any] = {"entity_id": entity_id}
    if capability == "power" and action in ("turn_on", "turn_off") and domain in ("light", "switch"):
        return domain, action, data
    if capability == "brightness" and action == "set" and domain == "light":
        number = _number(value)
        return None if number is None else ("light", "turn_on", {**data, "brightness_pct": round(number)})
    if capability == "setpoint" and action == "set" and domain == "climate":
        number = _number(value)
        return None if number is None else ("climate", "set_temperature", {**data, "temperature": number})
    if capability == "alarm" and domain == "siren" and action in ("activate", "deactivate"):
        return "siren", "turn_on" if action == "activate" else "turn_off", data
    return None
