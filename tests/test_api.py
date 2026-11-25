"""Local API tests (FastAPI TestClient) over a Runtime with the in-memory store.

Skipped when FastAPI/httpx are missing. They cover the starter flow (T01), the target
endpoints, authorisation (T12 through HTTP), the simulator guard and the WebSocket.
"""
from __future__ import annotations

import time
import unittest
from importlib.util import find_spec

HAVE_API = all(find_spec(m) for m in ("fastapi", "httpx", "pydantic_settings"))


def poll(predicate, timeout=3.0, step=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(step)
    raise AssertionError("condition not reached before the timeout")


@unittest.skipUnless(HAVE_API, "needs the real stack (uv sync): fastapi, httpx, pydantic-settings")
class ApiBase(unittest.TestCase):
    environment = "test"
    auth: dict = {}

    def setUp(self):
        from fastapi.testclient import TestClient

        from hauspilot_controller.api.app import create_app
        from hauspilot_controller.config import Settings
        from hauspilot_controller.persistence.memory import InMemoryStore
        from hauspilot_controller.runtime import Runtime, RuntimeConfig

        self.settings = Settings(_env_file=None, environment=self.environment, **self.auth)
        config = RuntimeConfig(enable_simulator=self.settings.simulator_enabled,
                               command_confirm_timeout=0.3)
        self.runtime = Runtime(InMemoryStore(), config)
        self.client = TestClient(create_app(self.settings, runtime=self.runtime))
        self.client.__enter__()  # runs the lifespan: startup and shutdown
        self.addCleanup(self.client.__exit__, None, None, None)

    def device(self, device_id):
        return self.client.get(f"/api/v1/devices/{device_id}").json()

    def new_device(self, device_id, kind):
        response = self.client.post("/api/v1/simulator/devices", json={"id": device_id, "kind": kind})
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()


class StarterFlowTests(ApiBase):
    """The starter's README flow must keep working (test T01)."""

    def test_health(self):
        body = self.client.get("/health/live").json()
        self.assertEqual(body, {"status": "ok", "controller_id": self.settings.controller_id})

    def test_door_event_persists(self):
        r = self.client.post("/api/v1/simulator/doors/front-door", json={"state": "open"})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual((body["device_id"], body["state"]), ("front-door", "open"))
        devices = self.client.get("/api/v1/devices").json()
        self.assertEqual([(d["id"], d["kind"], d["state"]) for d in devices],
                         [("front-door", "door_sensor", "open")])
        events = self.client.get("/api/v1/events").json()
        self.assertEqual(events[0]["id"], body["event_id"])
        self.assertEqual((events[0]["device_id"], events[0]["event_type"]), ("front-door", "door_open"))
        self.assertTrue(events[0]["occurred_at"].endswith(("Z", "+00:00")))  # explicit UTC

    def test_invalid_state_is_422_and_other_kind_is_409(self):
        self.assertEqual(self.client.post("/api/v1/simulator/doors/d", json={"state": "ajar"}).status_code, 422)
        self.new_device("lamp", "light")
        self.assertEqual(self.client.post("/api/v1/simulator/doors/lamp", json={"state": "open"}).status_code, 409)

    def test_events_limit_and_filter(self):
        for state in ("open", "closed", "open"):
            self.client.post("/api/v1/simulator/doors/a", json={"state": state})
        self.client.post("/api/v1/simulator/doors/b", json={"state": "open"})
        self.assertEqual(len(self.client.get("/api/v1/events?limit=2").json()), 2)
        self.assertEqual({e["device_id"] for e in self.client.get("/api/v1/events?device_id=b").json()}, {"b"})
        self.assertEqual(self.client.get("/api/v1/events?limit=0").status_code, 422)


class DeviceAndCommandTests(ApiBase):
    def test_device_detail_shows_state_per_capability(self):
        self.new_device("lamp", "light")
        detail = self.device("lamp")
        caps = {c["name"]: c["actions"] for c in detail["capabilities"]}
        self.assertEqual(caps, {"power": ["turn_on", "turn_off"], "brightness": ["set"]})
        self.assertEqual({s["capability"]: s["value"] for s in detail["states"]},
                         {"power": "off", "brightness": 100})
        self.assertEqual(self.client.get("/api/v1/devices/nope").status_code, 404)

    def test_command_is_accepted_then_confirmed(self):
        self.new_device("lamp", "light")
        r = self.client.post("/api/v1/devices/lamp/commands",
                             json={"capability": "power", "action": "turn_on", "command_id": "c-1"})
        self.assertEqual(r.status_code, 202, r.text)
        self.assertEqual(r.json()["command_id"], "c-1")
        self.assertIn(r.json()["status"], ("accepted", "confirmed"))
        poll(lambda: self.device("lamp")["state"] == "on")
        again = self.client.post("/api/v1/devices/lamp/commands",
                                 json={"capability": "power", "action": "turn_on", "command_id": "c-1"})
        self.assertEqual((again.status_code, again.json()["status"]), (202, "confirmed"))  # idempotent

    def test_rejections_map_to_http_codes_T09(self):
        self.new_device("lamp", "light")
        post = lambda dev, **body: self.client.post(f"/api/v1/devices/{dev}/commands", json=body)  # noqa: E731
        self.assertEqual(post("ghost", capability="power", action="turn_on").status_code, 404)
        self.assertEqual(post("lamp", capability="power", action="explode").status_code, 422)
        self.assertEqual(post("lamp", capability="brightness", action="set", value=500).status_code, 422)
        self.client.post("/api/v1/simulator/devices/lamp/actions", json={"action": "disconnect"})
        unavailable = post("lamp", capability="power", action="turn_on")
        self.assertEqual((unavailable.status_code, unavailable.json()["code"]), (409, "device_unavailable"))

    def test_failed_command_is_502(self):
        self.new_device("lamp", "light")
        self.client.post("/api/v1/simulator/devices/lamp/faults", json={"fault": "fail_commands"})
        r = self.client.post("/api/v1/devices/lamp/commands", json={"capability": "power", "action": "turn_on"})
        self.assertEqual((r.status_code, r.json()["status"]), (502, "failed"))

    def test_register_a_device_and_conflicts(self):
        body = {"kind": "light", "integration_source": "home_assistant", "external_id": "light.hall",
                "name": "Hall light", "room_id": "hall"}
        r = self.client.put("/api/v1/devices/hall", json=body)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual((r.json()["external_id"], r.json()["availability"]), ("light.hall", "unknown"))
        self.assertEqual(self.client.put("/api/v1/devices/hall2", json=body).status_code, 409)
        self.assertEqual(self.client.put("/api/v1/devices/hall", json={**body, "kind": "siren"}).status_code, 409)
        self.assertEqual(self.client.put("/api/v1/devices/x", json={"kind": "toaster"}).status_code, 422)


class SecurityAndAutomationTests(ApiBase):
    def test_arm_intrusion_siren_disarm(self):
        self.new_device("door", "door_sensor")
        self.new_device("siren", "siren")
        self.assertEqual(self.client.get("/api/v1/security/status").json()["mode"], "disarmed")
        armed = self.client.post("/api/v1/security/arm", json={"mode": "away"})
        self.assertEqual((armed.status_code, armed.json()["armed"]), (200, True))
        self.client.post("/api/v1/simulator/doors/door", json={"state": "open"})
        poll(lambda: self.client.get("/api/v1/security/status").json()["alarm_state"] == "triggered")
        poll(lambda: self.device("siren")["state"] == "active")
        self.assertEqual(self.client.post("/api/v1/security/arm", json={"mode": "home"}).status_code, 409)
        disarmed = self.client.post("/api/v1/security/disarm").json()
        self.assertEqual((disarmed["mode"], disarmed["alarm_state"]), ("disarmed", "idle"))
        types = [e["type"] for e in self.client.get("/api/v1/security/events").json()]
        self.assertIn("intrusion", types)
        self.assertEqual(self.client.post("/api/v1/security/arm", json={"mode": "party"}).status_code, 422)

    def test_automation_rules_crud_and_validation(self):
        rule = {"name": "Hall light", "trigger": {"device_id": "m", "capability": "motion", "value": "detected"},
                "actions": [{"device_id": "l", "capability": "power", "action": "turn_on"}]}
        r = self.client.put("/api/v1/automations/hall-light", json=rule)
        self.assertEqual((r.status_code, r.json()["id"]), (200, "hall-light"))
        self.assertEqual([x["id"] for x in self.client.get("/api/v1/automations").json()], ["hall-light"])
        self.assertEqual(self.client.put("/api/v1/automations/Bad Id", json=rule).status_code, 422)
        self.assertEqual(self.client.put("/api/v1/automations/x", json={**rule, "actions": []}).status_code, 422)
        self.assertEqual(self.client.get("/api/v1/automations/hall-light/runs").json(), [])
        self.assertEqual(self.client.delete("/api/v1/automations/hall-light").status_code, 204)
        self.assertEqual(self.client.delete("/api/v1/automations/hall-light").status_code, 404)

    def test_motion_rule_turns_the_light_on(self):
        self.new_device("m", "motion_sensor")
        self.new_device("l", "light")
        rule = {"trigger": {"device_id": "m", "capability": "motion", "value": "detected"},
                "actions": [{"device_id": "l", "capability": "power", "action": "turn_on"}]}
        self.client.put("/api/v1/automations/motion-light", json=rule)
        self.client.post("/api/v1/simulator/devices/m/actions", json={"action": "trigger"})
        poll(lambda: self.device("l")["state"] == "on")
        runs = self.client.get("/api/v1/automations/motion-light/runs").json()
        self.assertEqual(runs[0]["status"], "executed")


class SimulatorEndpointTests(ApiBase):
    def test_actions_faults_and_errors(self):
        self.new_device("t", "temperature_sensor")
        ok = self.client.post("/api/v1/simulator/devices/t/actions", json={"action": "set_temperature", "value": 22.5})
        self.assertEqual((ok.status_code, ok.json()["status"]), (200, "persisted"))
        self.assertEqual(self.client.post("/api/v1/simulator/devices/t/actions", json={"action": "set_temperature", "value": 999}).status_code, 422)
        self.assertEqual(self.client.post("/api/v1/simulator/devices/t/actions", json={"action": "open"}).status_code, 422)
        self.assertEqual(self.client.post("/api/v1/simulator/devices/t/faults", json={"fault": "melt"}).status_code, 422)
        replay = self.client.post("/api/v1/simulator/devices/t/actions", json={"action": "replay"})
        self.assertEqual(replay.json()["status"], "duplicate")  # T07 through HTTP
        self.assertEqual(self.client.post("/api/v1/simulator/devices", json={"id": "x", "kind": "toaster"}).status_code, 422)


class LiveUpdateTests(ApiBase):
    def test_websocket_pushes_events(self):
        with self.client.websocket_connect("/api/v1/ws") as ws:
            self.assertEqual(ws.receive_json()["type"], "hello")
            self.client.post("/api/v1/simulator/doors/front-door", json={"state": "open"})
            event = ws.receive_json()  # exactly one message: a disarmed system pushes no security change
        self.assertEqual((event["v"], event["type"]), (1, "event"))
        self.assertEqual((event["data"]["capability"], event["data"]["value"]), ("contact", "open"))


class ProductionGuardTests(unittest.TestCase):
    @unittest.skipUnless(HAVE_API, "needs the real stack")
    def test_simulator_routes_are_absent_in_production(self):
        from fastapi.testclient import TestClient

        from hauspilot_controller.api.app import create_app
        from hauspilot_controller.config import Settings
        from hauspilot_controller.persistence.memory import InMemoryStore
        from hauspilot_controller.runtime import Runtime, RuntimeConfig

        tokens = {"tok": {"subject": "alice", "roles": ["owner"]}}
        settings = Settings(_env_file=None, environment="production", auth_mode="static_tokens",
                            auth_static_tokens=tokens)
        self.assertFalse(settings.simulator_enabled)
        runtime = Runtime(InMemoryStore(), RuntimeConfig(enable_simulator=False))
        with TestClient(create_app(settings, runtime=runtime)) as client:
            r = client.post("/api/v1/simulator/doors/x", json={"state": "open"})
            self.assertEqual(r.status_code, 404)
            self.assertEqual(client.get("/health/live").status_code, 200)

    @unittest.skipUnless(HAVE_API, "needs the real stack")
    def test_settings_refuse_unsafe_combinations(self):
        from hauspilot_controller.config import Settings

        with self.assertRaises(ValueError):
            Settings(_env_file=None, environment="production")  # AUTH_MODE=disabled
        with self.assertRaises(ValueError):
            Settings(_env_file=None, auth_mode="static_tokens")  # no tokens


class StaticTokenTests(ApiBase):
    auth = {"auth_mode": "static_tokens", "auth_static_tokens": {
        "owner-token": {"subject": "alice", "roles": ["owner"]},
        "viewer-token": {"subject": "bob", "roles": ["viewer"]}}}

    def headers(self, token):
        return {"Authorization": f"Bearer {token}"}

    def test_missing_or_wrong_token_is_401(self):
        self.assertEqual(self.client.get("/api/v1/devices").status_code, 401)
        self.assertEqual(self.client.get("/api/v1/devices", headers=self.headers("nope")).status_code, 401)
        self.assertEqual(self.client.get("/health/live").status_code, 200)  # liveness stays open

    def test_T12_unauthorised_arm_is_403_and_recorded(self):
        denied = self.client.post("/api/v1/security/arm", json={"mode": "away"}, headers=self.headers("viewer-token"))
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(self.client.get("/api/v1/security/status", headers=self.headers("viewer-token")).json()["mode"], "disarmed")
        events = self.client.get("/api/v1/security/events", headers=self.headers("owner-token")).json()
        self.assertEqual([(e["type"], e["actor"]) for e in events], [("unauthorized_arm", "bob")])
        ok = self.client.post("/api/v1/security/arm", json={"mode": "away"}, headers=self.headers("owner-token"))
        self.assertEqual(ok.status_code, 200)

    def test_viewer_cannot_command_or_manage(self):
        h = self.headers("viewer-token")
        self.assertEqual(self.client.post("/api/v1/devices/x/commands", json={"capability": "power", "action": "turn_on"}, headers=h).status_code, 403)
        self.assertEqual(self.client.put("/api/v1/devices/x", json={"kind": "light"}, headers=h).status_code, 403)
        self.assertEqual(self.client.put("/api/v1/automations/x", json={}, headers=h).status_code, 403)

    def test_websocket_needs_a_token(self):
        from starlette.websockets import WebSocketDisconnect

        with self.assertRaises(WebSocketDisconnect):
            with self.client.websocket_connect("/api/v1/ws"):
                pass
        with self.client.websocket_connect("/api/v1/ws?token=viewer-token") as ws:
            self.assertEqual(ws.receive_json()["type"], "hello")


if __name__ == "__main__":
    unittest.main()
