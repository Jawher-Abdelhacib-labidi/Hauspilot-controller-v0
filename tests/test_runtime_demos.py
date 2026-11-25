"""Acceptance demos from the Handoff (§13) through the real Runtime, plus restart (T02)."""
from __future__ import annotations

import unittest

from hauspilot_controller.cloud.sync import SyncSettings
from hauspilot_controller.domain.automations.models import AutomationRule
from hauspilot_controller.domain.security.models import SecurityMode
from hauspilot_controller.persistence.memory import InMemoryStore
from hauspilot_controller.runtime import Runtime, RuntimeConfig
from tests.support import OWNER, FakeCloud, wait_until

SIM = RuntimeConfig(enable_simulator=True, command_confirm_timeout=0.3)


async def started(store=None, config=SIM, **kw) -> Runtime:
    rt = Runtime(store or InMemoryStore(), config, **kw)
    await rt.start()
    return rt


class DemoTests(unittest.IsolatedAsyncioTestCase):
    async def test_demo1_door_opens_event_saved_state_survives_a_restart_T02(self):
        store = InMemoryStore()
        rt = await started(store)
        await rt.simulator.ensure_device("front-door", "door_sensor")
        result = await rt.simulator.act("front-door", "open")
        self.assertEqual(result.status, "persisted")
        await rt.stop()  # the process dies
        rt2 = await started(store)  # ... and comes back on the same database
        self.addAsyncCleanup(rt2.stop)
        door = rt2.devices.get("front-door")
        self.assertEqual((door.kind, door.state), ("door_sensor", "open"))
        async with rt2.store.read() as tx:
            events = await tx.events.recent(10)
        self.assertEqual([(e.id, e.event_type) for e in events], [(result.event_id, "door_open")])
        await rt2.simulator.act("front-door", "close")  # the restored virtual device still works
        self.assertEqual(rt2.devices.get("front-door").state, "closed")

    async def test_demo2_virtual_motion_turns_on_virtual_light_without_cloud(self):
        rt = await started()
        self.addAsyncCleanup(rt.stop)
        self.assertIsNone(rt.sync)  # no cloud configured at all
        await rt.simulator.ensure_device("hall_motion", "motion_sensor", announce=True)
        await rt.simulator.ensure_device("hall_light", "light", announce=True)
        await rt.automations.save_rule(AutomationRule.from_dict({
            "id": "motion-light", "trigger": {"device_id": "hall_motion", "capability": "motion",
                                              "value": "detected"},
            "actions": [{"device_id": "hall_light", "capability": "power", "action": "turn_on"}]}))
        await rt.simulator.act("hall_motion", "trigger")
        await wait_until(lambda: rt.devices.get("hall_light").states["power"].value == "on")

    async def test_demo3_intrusion_fires_siren_while_cloud_is_down_and_events_arrive_later(self):
        cloud = FakeCloud()
        cloud.timeouts = 10_000
        config = RuntimeConfig(
            enable_simulator=True, command_confirm_timeout=0.3,
            sync=SyncSettings(interval=0.03, backoff_base=0.03, backoff_max=0.06))
        rt = await started(config=config, cloud=cloud)
        self.addAsyncCleanup(rt.stop)
        for dev_id, kind in (("door", "door_sensor"), ("siren", "siren")):
            await rt.simulator.ensure_device(dev_id, kind, announce=True)
        await rt.security.arm(SecurityMode.AWAY, OWNER)
        await rt.simulator.act("door", "open")
        await wait_until(lambda: rt.devices.get("siren").states["alarm"].value == "active")
        self.assertEqual(rt.security.status().alarm_state, "triggered")  # decided locally
        self.assertEqual(cloud.events, {})  # ... while nothing reached the cloud
        cloud.timeouts = 0  # connectivity returns
        await wait_until(lambda: any(
            e["payload"].get("type") == "intrusion" for e in cloud.events.values()), timeout=5)
        async with rt.store.read() as tx:
            self.assertNotIn("pending", await tx.outbox.counts())

    async def test_runtime_reports_health_and_live_updates(self):
        rt = await started()
        self.addAsyncCleanup(rt.stop)
        queue = rt.live.subscribe()
        await rt.simulator.ensure_device("door", "door_sensor")
        await rt.simulator.act("door", "open")
        message = queue.get_nowait()
        self.assertEqual((message["type"], message["data"]["capability"]), ("event", "contact"))
        health = await rt.health()
        self.assertEqual((health["status"], health["store"]), ("ok", True))
        self.assertEqual(health["adapters"], {"simulator": True})

    async def test_adapter_that_fails_to_start_marks_its_source_down(self):
        class Broken:
            source = "broken"

            async def start(self, emit, on_connection_change=None):
                raise OSError("no radio")

            async def stop(self):
                pass

            async def send_command(self, cmd):
                raise AssertionError

            async def snapshot(self):
                return []

        rt = await started(config=RuntimeConfig(), adapters=[Broken()])
        self.addAsyncCleanup(rt.stop)
        self.assertFalse(rt.devices.source_connected("broken"))
        self.assertIn("adapter_unavailable:broken", rt.security.status().degraded_reasons)


if __name__ == "__main__":
    unittest.main()
