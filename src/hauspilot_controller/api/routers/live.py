"""Live updates over WebSocket (PROPOSED, decision D10: path and message schema not agreed).

Messages are ``{"v": 1, "type": "hello|event|command|security", "data": {...}}``. Browsers
cannot set headers on a WebSocket, so the token may be passed as ``?token=``.
"""
from __future__ import annotations

import asyncio
import contextlib

from fastapi import APIRouter, WebSocket

from ..deps import AuthError

router = APIRouter(tags=["live"])


@router.websocket("/api/v1/ws")
async def live(websocket: WebSocket):
    runtime = websocket.app.state.runtime
    authenticator = websocket.app.state.authenticator
    token = websocket.query_params.get("token")
    try:
        if token is not None:
            authenticator.authenticate_token(token)
        else:
            authenticator.authenticate(websocket.headers.get("authorization"))
    except AuthError:
        await websocket.close(code=1008)  # policy violation
        return
    await websocket.accept()
    queue = runtime.live.subscribe()

    async def pump() -> None:
        while True:
            await websocket.send_json(await queue.get())

    async def drain() -> None:  # detects the client going away
        while True:
            await websocket.receive_text()

    tasks: list[asyncio.Task] = []
    try:
        await websocket.send_json(
            {"v": 1, "type": "hello", "data": {"controller_id": runtime.config.controller_id}})
        tasks = [asyncio.create_task(pump()), asyncio.create_task(drain())]
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        with contextlib.suppress(Exception):
            await asyncio.gather(*tasks, return_exceptions=True)
        runtime.live.unsubscribe(queue)
