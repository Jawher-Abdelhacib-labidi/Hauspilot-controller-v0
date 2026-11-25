"""HTTP-level adapters: cloud transport and Home Assistant client (httpx.MockTransport and a
local websockets server). Skipped without the real stack."""
from __future__ import annotations

import json
import unittest
from importlib.util import find_spec

HAVE_HTTPX = bool(find_spec("httpx"))
HAVE_WS = bool(find_spec("websockets")) and HAVE_HTTPX


@unittest.skipUnless(HAVE_HTTPX, "needs httpx (uv sync)")
class CloudTransportTests(unittest.IsolatedAsyncioTestCase):
    def make(self, handler):
        import httpx

        from hauspilot_controller.cloud.httpx_transport import HttpxCloudTransport

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://cloud.test",
                                   headers={"Authorization": "Bearer secret", "X-Controller-Id": "c1"})
        transport = HttpxCloudTransport("https://cloud.test", "secret", controller_id="c1", client=client)
        self.addAsyncCleanup(transport.aclose)
        return transport

    async def test_post_events_partial_ack_and_rejections(self):
        import httpx

        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["path"], seen["auth"] = request.url.path, request.headers["authorization"]
            seen["body"] = json.loads(request.content)
            return httpx.Response(200, json={"accepted": ["e1"], "rejected": [{"event_id": "e2", "reason": "bad"}]})

        response = await self.make(handler).post_events({"events": [{"event_id": "e1"}]})
        self.assertEqual((response.status_code, response.accepted, response.rejected), (200, ("e1",), (("e2", "bad"),)))
        self.assertEqual((seen["path"], seen["auth"]), ("/v1/events/batch", "Bearer secret"))

    async def test_http_errors_and_network_errors(self):
        import httpx

        from hauspilot_controller.cloud.transport import TransportError

        self.assertEqual((await self.make(lambda r: httpx.Response(503)).post_events({})).status_code, 503)

        def boom(request):
            raise httpx.ConnectTimeout("slow", request=request)

        with self.assertRaises(TransportError):
            await self.make(boom).post_events({})
        with self.assertRaises(TransportError):  # 200 with a body we cannot use
            await self.make(lambda r: httpx.Response(200, text="not json")).post_events({})

    async def test_commands_poll_and_result(self):
        import httpx

        posted = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET":
                return httpx.Response(200, json={"commands": [{"command_id": "c1"}, "junk"]})
            posted.append((request.url.path, json.loads(request.content)))
            return httpx.Response(204)

        transport = self.make(handler)
        self.assertEqual(await transport.pending_commands(), [{"command_id": "c1"}])
        await transport.post_command_result("c1", "confirmed", None)
        self.assertEqual(posted, [("/v1/commands/c1/result", {"status": "confirmed", "detail": None})])


@unittest.skipUnless(HAVE_HTTPX, "needs httpx (uv sync)")
class HomeAssistantRestTests(unittest.IsolatedAsyncioTestCase):
    def make(self, handler):
        import httpx

        from hauspilot_controller.integrations.home_assistant.client import HomeAssistantClient

        http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://ha.test:8123",
                                 headers={"Authorization": "Bearer tok"})
        client = HomeAssistantClient("http://ha.test:8123", "tok", http=http)
        self.addAsyncCleanup(client.aclose)
        return client

    async def test_states_and_service_calls(self):
        import httpx

        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append((request.method, request.url.path, request.headers["authorization"]))
            if request.url.path == "/api/states":
                return httpx.Response(200, json=[{"entity_id": "light.a", "state": "on"}, "junk"])
            return httpx.Response(200, json=[])

        client = self.make(handler)
        self.assertEqual(await client.get_states(), [{"entity_id": "light.a", "state": "on"}])
        await client.call_service("light", "turn_on", {"entity_id": "light.a"})
        self.assertEqual(calls, [("GET", "/api/states", "Bearer tok"),
                                 ("POST", "/api/services/light/turn_on", "Bearer tok")])

    async def test_errors_become_ha_errors_with_status(self):
        import httpx

        from hauspilot_controller.integrations.home_assistant.adapter import HAError

        with self.assertRaises(HAError) as unauthorised:
            await self.make(lambda r: httpx.Response(401)).get_states()
        self.assertEqual(unauthorised.exception.status_code, 401)

        def down(request):
            raise httpx.ConnectError("refused", request=request)

        with self.assertRaises(HAError) as unreachable:
            await self.make(down).call_service("light", "turn_on", {})
        self.assertIsNone(unreachable.exception.status_code)


@unittest.skipUnless(HAVE_WS, "needs websockets >= 13 (uv sync)")
class HomeAssistantWebSocketTests(unittest.IsolatedAsyncioTestCase):
    async def serve(self, token="good"):
        from websockets.asyncio.server import serve

        self.received = []

        async def handler(ws):
            await ws.send(json.dumps({"type": "auth_required"}))
            auth = json.loads(await ws.recv())
            self.received.append(auth)
            if auth.get("access_token") != token:
                await ws.send(json.dumps({"type": "auth_invalid"}))
                return
            await ws.send(json.dumps({"type": "auth_ok"}))
            sub = json.loads(await ws.recv())
            self.received.append(sub)
            await ws.send(json.dumps({"id": sub["id"], "type": "result", "success": True}))
            await ws.send(json.dumps({"id": 99, "type": "event", "event": {"ignored": True}}))
            await ws.send(json.dumps({"id": sub["id"], "type": "event", "event": {
                "event_type": "state_changed",
                "data": {"entity_id": "light.a", "new_state": {"state": "on", "attributes": {}}}}}))
            await ws.close()

        server = await serve(handler, "127.0.0.1", 0)
        self.addAsyncCleanup(self._close, server)
        return server.sockets[0].getsockname()[1]

    async def _close(self, server):
        server.close()
        await server.wait_closed()

    async def test_handshake_subscription_and_event_stream(self):
        from hauspilot_controller.integrations.home_assistant.client import HomeAssistantClient

        port = await self.serve()
        client = HomeAssistantClient(f"http://127.0.0.1:{port}", "good")
        self.addAsyncCleanup(client.aclose)
        events = []
        async with client.subscribe() as stream:
            async for event in stream:
                events.append(event)
        self.assertEqual([e["data"]["entity_id"] for e in events], ["light.a"])  # id 99 filtered out
        self.assertEqual(self.received[0], {"type": "auth", "access_token": "good"})
        self.assertEqual((self.received[1]["type"], self.received[1]["event_type"]),
                         ("subscribe_events", "state_changed"))

    async def test_wrong_token_is_an_error(self):
        from hauspilot_controller.integrations.home_assistant.adapter import HAError
        from hauspilot_controller.integrations.home_assistant.client import HomeAssistantClient

        port = await self.serve()
        client = HomeAssistantClient(f"http://127.0.0.1:{port}", "wrong")
        self.addAsyncCleanup(client.aclose)
        with self.assertRaises(HAError) as raised:
            async with client.subscribe():
                pass
        self.assertEqual(raised.exception.status_code, 401)


if __name__ == "__main__":
    unittest.main()
