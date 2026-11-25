"""M4: Security Engine (tests T03, T04, T07, T11, T12, restart recovery, degraded protection)."""
from __future__ import annotations

import unittest

from hauspilot_controller.domain.contracts import CommandStatus
from hauspilot_controller.domain.errors import PermissionDenied, SecurityStateError
from hauspilot_controller.domain.security.models import SecurityMode
from tests.support import MEMBER, OWNER, VIEWER, FullHarness


class SecurityBase(unittest.IsolatedAsyncioTestCase):
    outbox = False

    async def asyncSetUp(self):
        self.h = await FullHarness(outbox=self.outbox, confirm_timeout=0.1).start()
        self.addAsyncCleanup(self.h.stop)
        for dev_id, kind in (("front_door", "door_sensor"), ("hall_motion", "motion_sensor"),
                             ("siren", "siren")):
            await self.h.sim.ensure_device(dev_id, kind, announce=True)
        await self.h.settle()

    async def types(self):
        return [e.type for e in reversed(await self.h.security.recent_events(100))]

    async def siren_commands(self):
        async with self.h.store.read() as tx:
            return [c for c in await tx.commands.recent(100) if c.requested_by == "security_engine"]

    def siren_state(self):
        return self.h.devices.get("siren").states["alarm"].value


class IntrusionTests(SecurityBase):
    async def test_T04_disarmed_door_open_raises_no_alarm(self):
        await self.h.sim.act("front_door", "open")
        await self.h.settle()
        self.assertEqual(self.h.security.status().alarm_state, "idle")
        self.assertEqual(self.siren_state(), "idle")

    async def test_T03_armed_away_intrusion_sounds_the_siren_locally(self):
        await self.h.security.arm(SecurityMode.AWAY, OWNER)
        await self.h.sim.act("front_door", "open")
        await self.h.settle()
        status = self.h.security.status()
        self.assertEqual((status.mode, status.alarm_state), ("away", "triggered"))
        self.assertEqual(self.siren_state(), "active")
        self.assertEqual(await self.types(), ["mode_changed", "intrusion"])
        commands = await self.siren_commands()
        self.assertEqual([c.status for c in commands], [CommandStatus.CONFIRMED])

    async def test_home_mode_ignores_motion_but_not_doors(self):
        await self.h.security.arm(SecurityMode.HOME, OWNER)
        await self.h.sim.act("hall_motion", "trigger")
        await self.h.settle()
        self.assertEqual(self.h.security.status().alarm_state, "idle")
        await self.h.sim.act("front_door", "open")
        await self.h.settle()
        self.assertEqual(self.h.security.status().alarm_state, "triggered")

    async def test_away_mode_motion_triggers(self):
        await self.h.security.arm(SecurityMode.AWAY, OWNER)
        await self.h.sim.act("hall_motion", "trigger")
        await self.h.settle()
        self.assertEqual(self.h.security.status().alarm_state, "triggered")

    async def test_T07_replayed_event_does_not_retrigger(self):
        await self.h.security.arm(SecurityMode.AWAY, OWNER)
        first = await self.h.sim.act("front_door", "open")
        await self.h.settle()
        await self.h.security.disarm(OWNER)
        await self.h.settle()
        await self.h.security.arm(SecurityMode.AWAY, OWNER)
        replay = await self.h.sim.act("front_door", "replay")
        self.assertEqual((replay.status, replay.event_id), ("duplicate", first.event_id))
        self.assertEqual(self.h.security.status().alarm_state, "idle")

    async def test_offline_availability_event_does_not_trigger(self):
        await self.h.security.arm(SecurityMode.AWAY, OWNER)
        await self.h.sim.act("front_door", "disconnect")
        self.assertEqual(self.h.security.status().alarm_state, "idle")

    async def test_disarm_clears_alarm_and_silences_siren(self):
        await self.h.security.arm(SecurityMode.AWAY, OWNER)
        await self.h.sim.act("front_door", "open")
        await self.h.settle()
        status = await self.h.security.disarm(OWNER)
        await self.h.settle()
        self.assertEqual((status.mode, status.alarm_state), ("disarmed", "idle"))
        self.assertEqual(self.siren_state(), "idle")
        self.assertIn("alarm_cleared", await self.types())

    async def test_arming_while_triggered_is_refused(self):
        await self.h.security.arm(SecurityMode.AWAY, OWNER)
        await self.h.sim.act("front_door", "open")
        with self.assertRaises(SecurityStateError):
            await self.h.security.arm(SecurityMode.HOME, OWNER)

    async def test_custom_policy_by_device_id(self):
        await self.h.security.set_policies(
            {"home": [{"device_id": "hall_motion", "capability": "motion", "value": "detected"}]})
        await self.h.security.arm(SecurityMode.HOME, OWNER)
        await self.h.sim.act("front_door", "open")
        self.assertEqual(self.h.security.status().alarm_state, "idle")
        await self.h.sim.act("hall_motion", "trigger")
        self.assertEqual(self.h.security.status().alarm_state, "triggered")
        with self.assertRaises(ValueError):
            await self.h.security.set_policies({"home": [{"capability": "x", "value": "y"}]})


class AuthorisationTests(SecurityBase):
    async def test_T12_unauthorised_arm_and_disarm_are_denied_and_recorded(self):
        with self.assertRaises(PermissionDenied):
            await self.h.security.arm(SecurityMode.HOME, VIEWER)
        with self.assertRaises(PermissionDenied):
            await self.h.security.arm(SecurityMode.HOME, MEMBER)
        self.assertEqual(self.h.security.status().mode, "disarmed")
        await self.h.security.arm(SecurityMode.HOME, OWNER)
        with self.assertRaises(PermissionDenied):
            await self.h.security.disarm(VIEWER)
        self.assertEqual(self.h.security.status().mode, "home")
        events = await self.h.security.recent_events(100)
        denied = [(e.type, e.actor) for e in events if e.type.startswith("unauthorized")]
        self.assertEqual(sorted(denied), [("unauthorized_arm", "bob"), ("unauthorized_arm", "carol"),
                                           ("unauthorized_disarm", "bob")])


class SirenFailureTests(SecurityBase):
    async def test_T11_siren_failure_is_recorded_reported_and_alarm_stays_triggered(self):
        self.h.sim.set_fault("siren", "fail_commands")
        await self.h.security.arm(SecurityMode.AWAY, OWNER)
        await self.h.sim.act("front_door", "open")
        await self.h.settle()
        status = self.h.security.status()
        self.assertEqual(status.alarm_state, "triggered")
        self.assertTrue(status.degraded)
        self.assertIn("siren_command_failed", status.degraded_reasons)
        self.assertIn("siren_failed", await self.types())
        commands = await self.siren_commands()
        self.assertEqual(len(commands), 2)  # limited retries: 2 attempts
        self.assertTrue(all(c.status is CommandStatus.FAILED for c in commands))

    async def test_unconfirmed_siren_is_reported_as_degraded(self):
        self.h.sim.set_fault("siren", "ignore_commands")
        await self.h.security.arm(SecurityMode.AWAY, OWNER)
        await self.h.sim.act("front_door", "open")
        await self.h.settle()
        self.assertIn("siren_unconfirmed", await self.types())
        self.assertIn("siren_command_failed", self.h.security.status().degraded_reasons)

    async def test_no_siren_registered_is_reported(self):
        h = await FullHarness().start()
        self.addAsyncCleanup(h.stop)
        await h.sim.ensure_device("door", "door_sensor", announce=True)
        await h.security.arm(SecurityMode.AWAY, OWNER)
        await h.sim.act("door", "open")
        types = [e.type for e in await h.security.recent_events(10)]
        self.assertIn("siren_failed", types)
        self.assertIn("siren_unavailable", h.security.status().degraded_reasons)


class DegradedProtectionTests(SecurityBase):
    async def test_unavailable_sensor_siren_and_adapter_are_visible(self):
        await self.h.security.arm(SecurityMode.AWAY, OWNER)
        self.assertFalse(self.h.security.status().degraded)
        await self.h.sim.act("front_door", "disconnect")
        self.assertIn("sensor_unavailable:front_door", self.h.security.status().degraded_reasons)
        await self.h.sim.act("siren", "disconnect")
        self.assertIn("siren_unavailable", self.h.security.status().degraded_reasons)
        self.h.devices.set_source_connected("simulator", False)
        self.assertIn("adapter_unavailable:simulator", self.h.security.status().degraded_reasons)

    async def test_status_changes_are_published(self):
        seen = []
        self.h.security._on_change = seen.append
        await self.h.sim.act("front_door", "disconnect")
        self.assertTrue(seen)


class RestartTests(SecurityBase):
    async def test_mode_and_triggered_alarm_survive_a_restart(self):
        await self.h.security.arm(SecurityMode.AWAY, OWNER)
        await self.h.sim.act("front_door", "open")
        await self.h.settle()
        await self.h.stop()
        h2 = await FullHarness(store=self.h.store, confirm_timeout=0.1, clock=self.h.clock).start()
        self.addAsyncCleanup(h2.stop)
        await h2.settle()
        status = h2.security.status()
        self.assertEqual((status.mode, status.alarm_state), ("away", "triggered"))
        self.assertEqual(h2.devices.get("siren").states["alarm"].value, "active")
        async with h2.store.read() as tx:  # the siren was re-asserted after the restart
            mine = [c for c in await tx.commands.recent(100) if c.requested_by == "security_engine"]
        self.assertEqual(len(mine), 2)

    async def test_disarmed_default_on_first_start(self):
        status = self.h.security.status()
        self.assertEqual((status.mode, status.armed, status.alarm_state),
                         ("disarmed", False, "idle"))


class OutboxTests(SecurityBase):
    outbox = True

    async def test_security_events_are_queued_for_the_cloud(self):
        await self.h.security.arm(SecurityMode.AWAY, OWNER)
        await self.h.sim.act("front_door", "open")
        await self.h.settle()
        async with self.h.store.read() as tx:
            rows = await tx.outbox.due(self.h.clock(), 1000)
        streams = {r.stream for r in rows}
        self.assertEqual(streams, {"device_events", "security_events"})
        intrusion = [r for r in rows if r.payload.get("type") == "intrusion"]
        self.assertEqual(len(intrusion), 1)


if __name__ == "__main__":
    unittest.main()
