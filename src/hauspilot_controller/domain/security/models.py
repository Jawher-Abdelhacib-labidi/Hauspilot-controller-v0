"""Security domain types. Modes come from Handoff §3; transitions, delays and policies are
still to be designed at M4, so everything below marked PROPOSED is a conservative default."""
from __future__ import annotations

import enum
from dataclasses import dataclass
from datetime import datetime


class SecurityMode(enum.StrEnum):
    DISARMED = "disarmed"
    HOME = "home"
    AWAY = "away"
    NIGHT = "night"
    SIMPLE = "simple"


class AlarmState(enum.StrEnum):
    IDLE = "idle"
    TRIGGERED = "triggered"


# PROPOSED sensor policies: which readings count as an intrusion in each armed mode.
# A trigger names a device ``kind`` (all devices of that kind) or one ``device_id``.
DEFAULT_POLICIES: dict[str, list[dict[str, str]]] = {
    "home": [{"kind": "door_sensor", "capability": "contact", "value": "open"}],
    "night": [{"kind": "door_sensor", "capability": "contact", "value": "open"}],
    "away": [
        {"kind": "door_sensor", "capability": "contact", "value": "open"},
        {"kind": "motion_sensor", "capability": "motion", "value": "detected"},
    ],
    "simple": [
        {"kind": "door_sensor", "capability": "contact", "value": "open"},
        {"kind": "motion_sensor", "capability": "motion", "value": "detected"},
    ],
}


@dataclass(frozen=True, slots=True)
class SecurityStatus:
    mode: str
    armed: bool
    alarm_state: str
    degraded: bool
    degraded_reasons: tuple[str, ...]
    updated_at: datetime
