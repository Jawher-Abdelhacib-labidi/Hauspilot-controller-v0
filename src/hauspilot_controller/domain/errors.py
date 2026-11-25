"""Domain errors. The API layer maps these to HTTP status codes."""
from __future__ import annotations


class DomainError(Exception):
    """Base class for expected, handled domain failures."""


class UnknownKind(DomainError):
    """Device kind is not in the capability catalogue."""


class InvalidDevice(DomainError):
    """Device specification is inconsistent (bad capability, missing external id, ...)."""


class DeviceNotFound(DomainError):
    """No device with this HausPilot id."""


class DeviceKindConflict(DomainError):
    """The id already belongs to a device of another kind (starter behaviour: HTTP 409)."""


class ExternalIdConflict(DomainError):
    """The (integration_source, external_id) pair is already mapped to another device."""


class PermissionDenied(DomainError):
    """The principal lacks the permission for this operation (test T12)."""


class SecurityStateError(DomainError):
    """The requested security transition is not allowed in the current state."""


class RuleValidationError(DomainError):
    """An automation rule definition is invalid."""
