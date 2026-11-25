"""Transport port for IF-5 (controller -> HausPilot Cloud, outbound only).

The cloud contract is OPEN (decision D5). ``docs/CLOUD-CONTRACT-PROPOSAL.md`` describes the
shape this code assumes; it must be agreed with the cloud team before the real service.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol


class TransportError(Exception):
    """Network failure, timeout or an unusable response: the batch will be retried."""


@dataclass(frozen=True, slots=True)
class BatchResponse:
    status_code: int
    accepted: tuple[str, ...] = ()  # event_ids stored (a partial ACK lists only some)
    rejected: tuple[tuple[str, str], ...] = ()  # (event_id, reason): will never be accepted


class CloudTransport(Protocol):
    async def post_events(self, body: dict[str, Any]) -> BatchResponse: ...

    async def pending_commands(self) -> list[dict[str, Any]]: ...

    async def post_command_result(
        self, command_id: str, status: str, detail: str | None
    ) -> None: ...

    async def aclose(self) -> None: ...
