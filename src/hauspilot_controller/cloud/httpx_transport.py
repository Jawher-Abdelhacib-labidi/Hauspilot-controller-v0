"""HTTPX implementation of the cloud transport (IF-5, outbound HTTPS only).

The endpoint paths and JSON shapes are PROPOSED (decision D5); see
``docs/CLOUD-CONTRACT-PROPOSAL.md``. The credential is sent as a bearer token and never logged.
"""
from __future__ import annotations

from typing import Any

import httpx

from .transport import BatchResponse, TransportError


class HttpxCloudTransport:
    def __init__(
        self,
        base_url: str,
        credential: str | None,
        *,
        controller_id: str,
        timeout: float = 10.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        headers = {"X-Controller-Id": controller_id}
        if credential:
            headers["Authorization"] = f"Bearer {credential}"
        self._client = client or httpx.AsyncClient(
            base_url=base_url, timeout=timeout, headers=headers
        )

    async def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        try:
            return await self._client.request(method, url, **kwargs)
        except httpx.HTTPError as exc:  # timeouts, connection errors, protocol errors
            raise TransportError(f"{type(exc).__name__}: {exc}") from exc

    async def post_events(self, body: dict[str, Any]) -> BatchResponse:
        response = await self._request("POST", "/v1/events/batch", json=body)
        if response.status_code != 200:
            return BatchResponse(response.status_code)
        try:
            data = response.json()
            accepted = tuple(str(i) for i in data.get("accepted", []))
            rejected = tuple(
                (str(item["event_id"]), str(item.get("reason", "")))
                for item in data.get("rejected", [])
            )
        except (ValueError, AttributeError, KeyError, TypeError) as exc:
            raise TransportError("the cloud answered 200 with an unusable body") from exc
        return BatchResponse(200, accepted, rejected)

    async def pending_commands(self) -> list[dict[str, Any]]:
        response = await self._request("GET", "/v1/commands/pending")
        if response.status_code != 200:
            raise TransportError(f"command poll answered HTTP {response.status_code}")
        try:
            commands = response.json().get("commands", [])
        except (ValueError, AttributeError) as exc:
            raise TransportError("unusable command poll body") from exc
        return [c for c in commands if isinstance(c, dict)]

    async def post_command_result(self, command_id: str, status: str, detail: str | None) -> None:
        response = await self._request(
            "POST", f"/v1/commands/{command_id}/result", json={"status": status, "detail": detail}
        )
        if response.status_code >= 400:
            raise TransportError(f"result report answered HTTP {response.status_code}")

    async def aclose(self) -> None:
        await self._client.aclose()
