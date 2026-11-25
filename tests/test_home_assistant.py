"""M6: Home Assistant adapter. Mapping is pure; the integration tests run against FakeHA
(a stand-in for HA's REST + WebSocket APIs) through the real Runtime."""
from __future__ import annotations

import asyncio
import unittest
from datetime import UTC, datetime

from hauspilot_controller.domain.contracts import Command, CommandStatus, new_id
from hauspilot_controller.domain.devices.models import DeviceSpec
from hauspilot_controller.domain.security.models import SecurityMode
from hauspilot_controller.integrations.home_assistant.adapter import HAError, HomeAssistantAdapter
from hauspilot_controller.integrations.home_assistant.mapping import (
    command_to_service,
    normalise_state,
)
from hauspilot_controller.persistence.memory import InMemoryStore
from hauspilot_controller.runtime import Runtime, RuntimeConfig
from tests.support import OWNER, FakeHA, wait_until

TS = datetime(2026, 11, 23, 12, 0, tzinfo=UTC)


def norm(entity, state, attrs=None):
    return [(e.capability, e.value, e.availability.value) for e in
            normalise_state(entity, state, attrs, TS)]


class MappingTests(unittest.TestCase):
    def test_contact_and_motion(self):
        for dc in ("door", "window", "garage_door", "opening"):
            self.assertEqual(norm("binary_sensor.x", "on", {"device_class": dc}),
                             [("contact", "open", "online")])
        self.assertEqual(norm("binary_sensor.x", "off", {"device_class": "door"}),
                         [("contact", "closed", "online")])
        self.assertEqual(norm("binary_sensor.m", "on", {"device_class": "motion"}),
                         [("motion", "detected", "online")])
        self.assertEqual(norm("binary_sensor.m", "off", {"device_class": "occupancy"}),
                         [("motion", "clear", "online")])
        self.assertEqual(norm("binary_sensor.battery", "on", {"device_class": "battery"}), [])

    def test_temperature_units_and_garbage(self):
        t = {"device_class": "temperature", "unit_of_measurement": "°C"}
        self.assertEqual(norm("sensor.t", "21.5", t), [("temperature", 21.5, "online")])
        f = {"device_class": "temperature", "unit_of_measurement": "°F"}
        self.assertEqual(norm("sensor.t", "68", f), [("temperature", 20.0, "online")])
        self.assertEqual(norm("sensor.t", "warm", t), [])
        self.assertEqual(norm("sensor.humidity", "40", {"device_class": "humidity"}), [])

    def test_light_switch_climate_siren_camera(self):
        self.assertEqual(norm("light.a", "on", {"brightness": 255}),
                         [("power", "on", "online"), ("brightness", 100, "online")])
        self.assertEqual(norm("light.a", "on", {"brightness": 128})[1], ("brightness", 50, "online"))
        self.assertEqual(norm("light.a", "off", {"brightness": None}), [("power", "off", "online")])
        self.assertEqual(norm("switch.p", "on"), [("power", "on", "online")])
        self.assertEqual(norm("climate.h", "heat", {"current_temperature": 19.5, "temperature": 21}),
                         [("temperature", 19.5, "online"), ("setpoint", 21.0, "online")])
        self.assertEqual(norm("siren.s", "on"), [("alarm", "active", "online")])
        self.assertEqual(norm("siren.s", "off"), [("alarm", "idle", "online")])
        self.assertEqual(norm("camera.c", "recording"), [("status", "recording", "online")])
        self.assertEqual(norm("camera.c", "weird"), [])
        self.assertEqual(norm("vacuum.v", "docked"), [])

    def test_unavailable_and_unknown_are_availability_events(self):
        self.assertEqual(norm("light.a", "unavailable"), [("availability", "offline", "offline")])
        self.assertEqual(norm("light.a", "unknown"), [("availability", "unknown", "unknown")])

    def test_commands_map_to_services(self):
        cases = [
            (("light.a", "power", "turn_on", None), ("light", "turn_on", {"entity_id": "light.a"})),
            (("switch.p", "power", "turn_off", None), ("switch", "turn_off", {"entity_id": "switch.p"})),
            (("light.a", "brightness", "set", 40.4),
             ("light", "turn_on", {"entity_id": "light.a", "brightness_pct": 40})),
            (("climate.h", "setpoint", "set", 21),
             ("climate", "set_temperature", {"entity_id": "climate.h", "temperature": 21.0})),
            (("siren.s", "alarm", "activate", None), ("siren", "turn_on", {"entity_id": "siren.s"})),
            (("siren.s", "alarm", "deactivate", None), ("siren", "turn_off", {"entity_id": "siren.s"})),
        ]
        for args, expected in cases:
            self.assertEqual(command_to_service(*args), expected)
        self.assertIsNone(command_to_service("light.a", "power", "explode", None))
        self.assertIsNone(command_to_service("light.a", "brightness", "set", None))
        self.assertIsNone(command_to_service("sensor.t", "power", "turn_on", None))


STATES = [
    {"entity_id": "binary_sensor.front_door", "state": "off",
     "attributes": {"device_class": "door"}, "last_updated": "2026-11-23T10:00:00+00:00"},
    {"entity_id": "light.hall", "state": "off", "attributes": {},
     "last_updated": "2026-11-23T10:00:00+00:00"},
    {"entity_id": "siren.main", "state": "off", "attributes": {},
     "last_updated": "2026-11-23T10:00:00+00:00"},
]


class HAIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.ha = FakeHA([dict(s) for s in STATES])

        async def quick_sleep(_):
            await asyncio.sleep(0.002)

        adapter = HomeAssistantAdapter(self.ha, backoff_initial=0.001, backoff_max=0.004,
                                       sleep=quick_sleep)
        self.rt = Runtime(InMemoryStore(), RuntimeConfig(command_confirm_timeout=0.3),
                          adapters=[adapter])
        for spec in (
            DeviceSpec("front_door", "door_sensor", "home_assistant", "binary_sensor.front_door"),
            DeviceSpec("hall_light", "light", "home_assistant", "light.hall"),
            DeviceSpec("siren", "siren", "home_assistant", "siren.main"),
        ):
            await self.rt.devices.register(spec)
        await self.rt.start()
        self.addAsyncCleanup(self.rt.stop)
        await wait_until(lambda: self.rt.devices.get("siren").availability.value == "online")
        await wait_until(lambda: self.rt.devices.get("front_door").state == "closed")

    def d(self, device_id):
        return self.rt.devices.get(device_id)

    async def command(self, device_id, capability, action, value=None):
        return await self.rt.devices.submit_command(
            Command(new_id(), device_id, capability, action, "test", value))

    async def test_initial_state_is_imported_and_link_reported_up(self):
        self.assertTrue(self.rt.devices.source_connected("home_assistant"))
        self.assertEqual(self.d("hall_light").states["power"].value, "off")
        self.assertEqual(self.d("front_door").availability.value, "online")
        async with self.rt.store.read() as tx:
            events = await tx.events.recent(100)
        self.assertEqual({e.source for e in events}, {"home_assistant"})

    async def test_live_state_change_reaches_the_event_pipeline(self):
        self.ha.push("binary_sensor.front_door", "on", {"device_class": "door"})
        await wait_until(lambda: self.d("front_door").state == "open")
        async with self.rt.store.read() as tx:
            newest = (await tx.events.recent(1))[0]
        self.assertEqual((newest.device_id, newest.event_type), ("front_door", "door_open"))

    async def test_unknown_entities_are_ignored(self):
        self.ha.push("light.not_mapped", "on")
        self.ha.push("binary_sensor.front_door", "on", {"device_class": "door"})
        await wait_until(lambda: self.d("front_door").state == "open")  # the loop kept going

    async def test_command_is_accepted_then_confirmed_by_the_state_event(self):
        rec = await self.command("hall_light", "power", "turn_on")
        self.assertEqual(rec.status, CommandStatus.ACCEPTED)  # HA took it; the lamp not yet seen
        self.assertEqual(self.ha.calls, [("light", "turn_on", {"entity_id": "light.hall"})])
        self.ha.push("light.hall", "on")
        await wait_until(
            lambda: self.rt.devices.get_command(rec.command_id), timeout=1)
        await wait_until(lambda: self.d("hall_light").states["power"].value == "on")
        final = await self.rt.devices.get_command(rec.command_id)
        self.assertEqual(final.status, CommandStatus.CONFIRMED)

    async def test_command_without_a_state_change_ends_unconfirmed(self):
        rec = await self.command("hall_light", "power", "turn_on")
        await self.rt.devices.settle()
        self.assertEqual((await self.rt.devices.get_command(rec.command_id)).status,
                         CommandStatus.UNCONFIRMED)

    async def test_ha_errors_map_to_failed_or_rejected(self):
        self.ha.service_error = HAError("boom", 500)
        self.assertEqual((await self.command("hall_light", "power", "turn_on")).status,
                         CommandStatus.FAILED)
        self.ha.service_error = HAError("bad entity", 400)
        self.assertEqual((await self.command("hall_light", "power", "turn_on")).status,
                         CommandStatus.REJECTED)
        self.ha.service_error = HAError("unauthorized", 401)
        self.assertEqual((await self.command("hall_light", "power", "turn_on")).status,
                         CommandStatus.FAILED)

    async def test_link_loss_makes_devices_unavailable_and_reconnect_restores_them(self):
        self.ha.push("light.hall", "on")
        await wait_until(lambda: self.d("hall_light").states["power"].value == "on")
        self.ha.refuse_connections = 10_000
        self.ha.drop()
        await wait_until(lambda: self.d("hall_light").availability.value == "offline")
        self.assertEqual(self.d("front_door").availability.value, "offline")
        self.assertFalse(self.rt.devices.source_connected("home_assistant"))
        status = self.rt.security.status()
        self.assertTrue(status.degraded)
        self.assertIn("adapter_unavailable:home_assistant", status.degraded_reasons)
        rec = await self.command("hall_light", "power", "turn_off")
        self.assertEqual(rec.status, CommandStatus.REJECTED)  # a stale state is not a current state
        # HA comes back; its state carries an OLD last_updated, yet the devices must recover
        self.ha.refuse_connections = 0
        await wait_until(lambda: self.d("hall_light").availability.value == "online")
        self.assertEqual(self.d("hall_light").states["power"].value, "off")  # re-imported truth
        self.assertTrue(self.rt.devices.source_connected("home_assistant"))
        self.assertGreaterEqual(self.ha.subscriptions, 2)

    async def test_door_opened_during_the_outage_is_seen_after_reconnect(self):
        await self.rt.security.arm(SecurityMode.AWAY, OWNER)
        self.ha.refuse_connections = 10_000
        self.ha.drop()
        await wait_until(lambda: self.d("front_door").availability.value == "offline")
        self.ha.states[0] = {**STATES[0], "state": "on", "last_updated": "2026-11-23T10:05:00+00:00"}
        self.ha.refuse_connections = 0
        await wait_until(lambda: self.rt.security.status().alarm_state == "triggered")
        self.assertEqual(self.d("front_door").state, "open")

    async def test_intrusion_sounds_the_ha_siren(self):
        await self.rt.security.arm(SecurityMode.AWAY, OWNER)
        self.ha.push("binary_sensor.front_door", "on", {"device_class": "door"})
        await wait_until(lambda: ("siren", "turn_on", {"entity_id": "siren.main"}) in self.ha.calls)
        self.assertEqual(self.rt.security.status().alarm_state, "triggered")
        self.ha.push("siren.main", "on")
        await wait_until(lambda: self.d("siren").states["alarm"].value == "active")

    async def test_snapshot_method_and_clean_shutdown(self):
        events = await self.rt.adapters[0].snapshot()
        self.assertEqual(len(events), 3)
        self.assertTrue(all(e.initial for e in events))
        await self.rt.stop()
        self.assertTrue(self.ha.closed)


if __name__ == "__main__":
    unittest.main()
