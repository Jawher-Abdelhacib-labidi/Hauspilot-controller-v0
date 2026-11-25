"""Authorisation seam (decision D6 is OPEN).

The scheme (tokens, users, roles, local HTTPS) is not decided. This module only fixes the
*seam*: a Principal with permissions, checked by the Security Engine and the API. The
role->permission table below is a PLACEHOLDER so that test T12 (unauthorised arm/disarm is
denied and recorded) can run. Replace it when D6 is decided.
"""
from __future__ import annotations

import enum
from dataclasses import dataclass


class Permission(enum.StrEnum):
    READ = "read"
    COMMAND = "devices:command"
    MANAGE_DEVICES = "devices:manage"
    ARM = "security:arm"
    DISARM = "security:disarm"
    MANAGE_AUTOMATIONS = "automations:manage"


ROLE_PERMISSIONS: dict[str, frozenset[Permission]] = {
    "owner": frozenset(Permission),
    "member": frozenset({Permission.READ, Permission.COMMAND}),
    "viewer": frozenset({Permission.READ}),
}


@dataclass(frozen=True, slots=True)
class Principal:
    subject: str
    roles: frozenset[str]

    def can(self, permission: Permission) -> bool:
        return any(permission in ROLE_PERMISSIONS.get(role, frozenset()) for role in self.roles)


# Used when AUTH_MODE=disabled (development only; refused in production).
DEV_PRINCIPAL = Principal("dev", frozenset({"owner"}))
