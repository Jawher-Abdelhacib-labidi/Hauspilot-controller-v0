"""HTTPX + websockets client for Home Assistant's REST and WebSocket APIs (IF-2).

Only the documented public APIs are used (never HA's database): ``GET /api/states``,
``POST /api/services/<domain>/<service>`` and the ``/api/websocket`` ``state_changed``
subscription. Authentication is a long-lived access token dedicated to HausPilot.
"""
from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx

from .adapter import HAError


class HomeAssistantClient:
    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        timeout: float = 10.0,
        http: httpx.AsyncClient | None = None,
    ) -> None:
        self._base = base_url.rstrip("/")
        self._token = token
        self._http = http or httpx.AsyncClient(
            base_url=self._base, timeout=timeout, headers={"Authorization": f"Bearer {token}"}
        )

    async def _call(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        try:
            response = await self._http.request(method, url, **kwargs)
        except httpx.HTTPError as exc:
            raise HAError(f"{type(exc).__name__}: {exc}") from exc
        if response.status_code >= 400:
            raise HAError(f"Home Assistant answered HTTP {response.status_code}", response.status_code)
        return response

    async def get_states(self) -> list[dict[str, Any]]:
        data = (await self._call("GET", "/api/states")).json()
        return [s for s in data if isinstance(s, dict)]

    async def call_service(self, domain: str, service: str, data: dict[str, Any]) -> None:
        await self._call("POST", f"/api/services/{domain}/{service}", json=data)

    @asynccontextmanager
    async def subscribe(self) -> AsyncIterator[AsyncIterator[dict[str, Any]]]:
        try:
            from websockets.asyncio.client import connect  # websockets >= 13
        except ImportError:  # pragma: no cover - older websockets
            from websockets import connect  # type: ignore[no-redef]

        url = self._base.replace("http://", "ws://", 1).replace("https://", "wss://", 1)
        async with connect(f"{url}/api/websocket", max_size=8 * 1024 * 1024) as ws:
            hello = json.loads(await ws.recv())
            if hello.get("type") != "auth_required":
                raise HAError(f"unexpected greeting from Home Assistant: {hello.get('type')}")
            await ws.send(json.dumps({"type": "auth", "access_token": self._token}))
            reply = json.loads(await ws.recv())
            if reply.get("type") != "auth_ok":
                raise HAError("Home Assistant rejected the access token", 401)
            await ws.send(json.dumps({"id": 1, "type": "subscribe_events",
                                      "event_type": "state_changed"}))
            result = json.loads(await ws.recv())
            if not result.get("success"):
                raise HAError(f"could not subscribe to state_changed: {result.get('error')}")

            async def events() -> AsyncIterator[dict[str, Any]]:
                async for raw in ws:
                    message = json.loads(raw)
                    if message.get("type") == "event" and message.get("id") == 1:
                        yield message["event"]

            yield events()

    async def aclose(self) -> None:
        await self._http.aclose()
