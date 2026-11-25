"""M2: Device Manager + Event Manager (tests T07, T08, T09) and the M1 persistence rules."""
from __future__ import annotations

import unittest
from datetime import timedelta

from hauspilot_controller.domain.contracts import (
    Availability,
    Command,
    CommandStatus,
    NormalizedEvent,
    new_id,
)
from hauspilot_controller.domain.devices.models import DeviceSpec
from hauspilot_controller.domain.errors import (
    DeviceKindConflict,
    ExternalIdConflict,
    InvalidDevice,
    UnknownKind,
)
from tests.support import CoreHarness


def cmd(device_id, capability, action, value=None, **kw):
    return Command(new_id(), device_id, capability, action, kw.pop("by", "test"), value, **kw)


class EventPipelineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.h = await CoreHarness().start()
        self.addAsyncCleanup(self.h.stop)

    async def test_door_event_persists_with_starter_shape(self):
        await self.h.sim.ensure_device("front-door", "door_sensor")
        result = await self.h.sim.act("front-door", "open")
        self.assertEqual(result.status, "persisted")
        device = self.h.devices.get("front-door")
        self.assertEqual((device.kind, device.state), ("door_sensor", "open"))
        self.assertEqual(device.availability, Availability.ONLINE)
        async with self.h.store.read() as tx:
            events = await tx.events.recent(100)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].id, result.event_id)
        self.assertEqual(events[0].event_type, "door_open")
        self.assertEqual((events[0].capability, events[0].value), ("contact", "open"))
        self.assertEqual(events[0].source, "simulator")
        self.assertIsNotNone(events[0].occurred_at.tzinfo)  # explicit UTC

    async def test_state_survives_reload_from_store(self):
        await self.h.sim.ensure_device("front-door", "door_sensor")
        await self.h.sim.act("front-door", "open")
        h2 = CoreHarness()
        h2.store = self.h.store  # same durable data, fresh process state
        h2.devices._store = self.h.store
        await h2.devices.load()
        door = h2.devices.get("front-door")
        self.assertEqual(door.state, "open")
        self.assertEqual(door.states["contact"].value, "open")

    async def test_duplicate_event_is_ignored_no_second_dispatch(T07):
        self = T07
        seen = []

        async def spy(event):
            seen.append(event.event_id)

        self.h.bus.subscribe("spy", spy)
        await self.h.sim.ensure_device("door", "door_sensor")
        first = await self.h.sim.act("door", "open")
        replay = await self.h.sim.act("door", "replay")
        self.assertEqual(replay.status, "duplicate")
        self.assertEqual(replay.event_id, first.event_id)
        self.assertEqual(seen, [first.event_id])
        async with self.h.store.read() as tx:
            self.assertEqual(len(await tx.events.recent(100)), 1)

    async def test_out_of_order_event_is_stored_but_does_not_overwrite_state(self):
        await self.h.sim.ensure_device("door", "door_sensor")
        newer = self.h.clock()
        older = newer - timedelta(seconds=30)

        def ev(ts, value):
            return NormalizedEvent(new_id(), "door", "contact", value, "simulator", ts)

        self.assertEqual((await self.h.events.ingest(ev(newer, "closed"))).status, "persisted")
        late = await self.h.events.ingest(ev(older, "open"))
        self.assertEqual(late.status, "stale")
        self.assertEqual(self.h.devices.get("door").state, "closed")
        async with self.h.store.read() as tx:
            self.assertEqual(len(await tx.events.recent(100)), 2)  # history is kept

    async def test_snapshot_unchanged_is_not_stored_and_changed_is_authoritative(self):
        await self.h.sim.ensure_device("door", "door_sensor")
        now = self.h.clock()
        live = NormalizedEvent(new_id(), "door", "contact", "closed", "simulator", now)
        await self.h.events.ingest(live)
        same = NormalizedEvent(new_id(), "door", "contact", "closed", "simulator",
                               now - timedelta(hours=1))
        self.assertEqual((await self.h.events.ingest(same, initial=True)).status, "unchanged")
        older_but_different = NormalizedEvent(new_id(), "door", "contact", "open", "simulator",
                                              now - timedelta(hours=2))
        result = await self.h.events.ingest(older_but_different, initial=True)
        self.assertEqual(result.status, "persisted")  # the snapshot says what is true now
        self.assertEqual(self.h.devices.get("door").state, "open")
        async with self.h.store.read() as tx:
            self.assertEqual(len(await tx.events.recent(10)), 2)

    async def test_availability_report_always_applies(self):
        await self.h.sim.ensure_device("door", "door_sensor", announce=True)
        now = self.h.clock()
        stale_looking = NormalizedEvent(new_id(), "door", "availability", "offline", "simulator",
                                        now - timedelta(days=1), Availability.OFFLINE)
        self.assertEqual((await self.h.events.ingest(stale_looking)).status, "persisted")
        self.assertEqual(self.h.devices.get("door").availability, Availability.OFFLINE)

    async def test_invalid_events_are_rejected_and_not_stored(self):
        await self.h.sim.ensure_device("door", "door_sensor")
        base = dict(device_id="door", capability="contact", value="open", source="simulator")
        ts = self.h.clock()
        cases = {
            "unknown device": dict(base, device_id="nope"),
            "bad value": dict(base, value="ajar"),
            "capability not on device": dict(base, capability="power", value="on"),
            "source mismatch": dict(base, source="home_assistant"),
        }
        for label, fields in cases.items():
            with self.subTest(label):
                result = await self.h.events.ingest(
                    NormalizedEvent(event_id=new_id(), timestamp=ts, **fields)
                )
                self.assertEqual(result.status, "rejected", result.reason)
        async with self.h.store.read() as tx:
            self.assertEqual(await tx.events.recent(100), [])

    async def test_handler_failure_never_loses_the_persisted_event(self):
        async def boom(event):
            raise RuntimeError("engine bug")

        self.h.bus.subscribe("boom", boom)
        await self.h.sim.ensure_device("door", "door_sensor")
        result = await self.h.sim.act("door", "open")
        self.assertEqual(result.status, "persisted")
        async with self.h.store.read() as tx:
            self.assertTrue(await tx.events.exists(result.event_id))

    async def test_persisted_before_dispatch(self):
        seen_in_db = []

        async def check(event):
            async with self.h.store.read() as tx:
                seen_in_db.append(await tx.events.exists(event.event_id))

        self.h.bus.subscribe("check", check)
        await self.h.sim.ensure_device("door", "door_sensor")
        await self.h.sim.act("door", "open")
        self.assertEqual(seen_in_db, [True])

    async def test_unknown_external_id_is_rejected(self):
        from hauspilot_controller.domain.contracts import AdapterEvent

        result = await self.h.events.ingest_adapter_event(
            AdapterEvent("simulator", "ghost", "contact", "open", self.h.clock())
        )
        self.assertEqual(result.status, "rejected")


class AvailabilityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.h = await CoreHarness().start()
        self.addAsyncCleanup(self.h.stop)
        await self.h.sim.ensure_device("lamp", "light", announce=True)

    async def test_disconnect_marks_unavailable_and_reconnect_restores(T08):
        self = T08
        self.assertEqual(self.h.devices.get("lamp").availability, Availability.ONLINE)
        await self.h.sim.act("lamp", "disconnect")
        self.assertEqual(self.h.devices.get("lamp").availability, Availability.OFFLINE)
        await self.h.sim.act("lamp", "reconnect")
        lamp = self.h.devices.get("lamp")
        self.assertEqual(lamp.availability, Availability.ONLINE)
        self.assertEqual(lamp.states["power"].value, "off")  # state re-reported on rejoin


class RegistryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.h = await CoreHarness().start()
        self.addAsyncCleanup(self.h.stop)

    async def test_register_validates(self):
        with self.assertRaises(UnknownKind):
            await self.h.devices.register(DeviceSpec("x", "toaster"))
        with self.assertRaises(InvalidDevice):
            await self.h.devices.register(DeviceSpec("x", "light", capabilities=("contact",)))
        with self.assertRaises(InvalidDevice):  # non-simulator sources need an external id
            await self.h.devices.register(DeviceSpec("x", "light", integration_source="home_assistant"))

    async def test_kind_conflict_and_external_id_conflict(self):
        await self.h.devices.register(DeviceSpec("a", "door_sensor"))
        with self.assertRaises(DeviceKindConflict):
            await self.h.devices.register(DeviceSpec("a", "light"))
        await self.h.devices.register(
            DeviceSpec("l1", "light", integration_source="home_assistant", external_id="light.k")
        )
        with self.assertRaises(ExternalIdConflict):
            await self.h.devices.register(
                DeviceSpec("l2", "light", integration_source="home_assistant", external_id="light.k")
            )

    async def test_remap_keeps_logical_role_when_hardware_is_replaced(self):
        await self.h.devices.register(
            DeviceSpec("hall", "light", integration_source="home_assistant", external_id="light.old")
        )
        await self.h.devices.register(
            DeviceSpec("hall", "light", integration_source="home_assistant", external_id="light.new")
        )
        self.assertIsNone(self.h.devices.resolve("home_assistant", "light.old"))
        self.assertEqual(self.h.devices.resolve("home_assistant", "light.new"), "hall")


class CommandLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.h = await CoreHarness(confirm_timeout=0.1).start()
        self.addAsyncCleanup(self.h.stop)
        await self.h.sim.ensure_device("lamp", "light", announce=True)

    async def status_of(self, command_id):
        return (await self.h.devices.get_command(command_id)).status

    async def test_accepted_then_confirmed_by_state_event(self):
        c = cmd("lamp", "power", "turn_on")
        rec = await self.h.devices.submit_command(c)
        self.assertIn(rec.status, (CommandStatus.ACCEPTED, CommandStatus.CONFIRMED))
        await self.h.settle()
        self.assertEqual(await self.status_of(c.command_id), CommandStatus.CONFIRMED)
        self.assertEqual(self.h.devices.get("lamp").states["power"].value, "on")

    async def test_set_brightness_confirms_with_value(self):
        c = cmd("lamp", "brightness", "set", 40)
        await self.h.devices.submit_command(c)
        await self.h.settle()
        self.assertEqual(await self.status_of(c.command_id), CommandStatus.CONFIRMED)

    async def test_rejections_are_recorded_T09(self):
        cases = {
            "unknown_device": cmd("ghost", "power", "turn_on"),
            "unsupported_capability": cmd("lamp", "contact", "turn_on"),
            "unsupported_action": cmd("lamp", "power", "explode"),
            "invalid_value": cmd("lamp", "brightness", "set", 500),
        }
        for code, c in cases.items():
            with self.subTest(code):
                rec = await self.h.devices.submit_command(c)
                self.assertEqual((rec.status, rec.code), (CommandStatus.REJECTED, code))
                async with self.h.store.read() as tx:
                    self.assertEqual((await tx.commands.get(c.command_id)).code, code)

    async def test_unavailable_device_rejects(self):
        await self.h.sim.act("lamp", "disconnect")
        rec = await self.h.devices.submit_command(cmd("lamp", "power", "turn_on"))
        self.assertEqual((rec.status, rec.code), (CommandStatus.REJECTED, "device_unavailable"))

    async def test_expired_command_is_not_dispatched(self):
        c = cmd("lamp", "power", "turn_on", expires_at=self.h.clock() - timedelta(seconds=1))
        rec = await self.h.devices.submit_command(c)
        self.assertEqual(rec.status, CommandStatus.EXPIRED)
        self.assertEqual(self.h.devices.get("lamp").states["power"].value, "off")

    async def test_adapter_failure_is_recorded_T11(self):
        self.h.sim.set_fault("lamp", "fail_commands")
        rec = await self.h.devices.submit_command(cmd("lamp", "power", "turn_on"))
        self.assertEqual(rec.status, CommandStatus.FAILED)
        self.assertEqual(rec.detail, "injected failure")

    async def test_ignored_command_ends_unconfirmed(self):
        self.h.sim.set_fault("lamp", "ignore_commands")
        c = cmd("lamp", "power", "turn_on")
        rec = await self.h.devices.submit_command(c)
        self.assertEqual(rec.status, CommandStatus.ACCEPTED)  # accepted is not confirmed
        await self.h.settle()
        self.assertEqual(await self.status_of(c.command_id), CommandStatus.UNCONFIRMED)

    async def test_command_id_makes_submission_idempotent(self):
        c = cmd("lamp", "power", "turn_on")
        first = await self.h.devices.submit_command(c)
        await self.h.settle()
        again = await self.h.devices.submit_command(c)
        self.assertEqual(again.command_id, first.command_id)
        self.assertEqual(again.status, CommandStatus.CONFIRMED)
        async with self.h.store.read() as tx:
            self.assertEqual(len(await tx.commands.recent(10)), 1)

    async def test_already_in_requested_state_is_confirmed_not_unconfirmed(self):
        c1 = cmd("lamp", "power", "turn_on")
        await self.h.devices.submit_command(c1)
        await self.h.settle()
        c2 = cmd("lamp", "power", "turn_on")
        rec = await self.h.devices.submit_command(c2)
        await self.h.settle()
        self.assertEqual(await self.status_of(c2.command_id), CommandStatus.CONFIRMED)
        self.assertEqual(rec.status, CommandStatus.CONFIRMED)

    async def test_adapter_down_rejects(self):
        self.h.devices.set_source_connected("simulator", False)
        rec = await self.h.devices.submit_command(cmd("lamp", "power", "turn_on"))
        self.assertEqual(rec.code, "adapter_unavailable")


class OutboxAtomicityTests(unittest.IsolatedAsyncioTestCase):
    async def test_event_state_and_outbox_row_share_one_transaction(self):
        h = await CoreHarness(outbox=True).start()
        self.addAsyncCleanup(h.stop)
        woken = []
        h.outbox.set_waker(lambda: woken.append(1))
        await h.sim.ensure_device("door", "door_sensor")
        result = await h.sim.act("door", "open")
        async with h.store.read() as tx:
            rows = await tx.outbox.due(h.clock(), 10)
            self.assertEqual([r.event_id for r in rows], [result.event_id])
            self.assertEqual(rows[0].payload["capability"], "contact")
        self.assertEqual(woken, [1])

    async def test_failure_inside_the_transaction_rolls_everything_back(self):
        h = await CoreHarness(outbox=True).start()
        self.addAsyncCleanup(h.stop)
        await h.sim.ensure_device("door", "door_sensor")
        original = h.store._lock  # make the outbox write fail after the event row was added
        from hauspilot_controller.persistence import memory

        async def failing_add(self, row):
            raise RuntimeError("disk full")

        memory._Outbox.add, saved = failing_add, memory._Outbox.add
        try:
            with self.assertRaises(RuntimeError):
                await h.sim.act("door", "open")
        finally:
            memory._Outbox.add = saved
        async with h.store.read() as tx:
            self.assertEqual(await tx.events.recent(10), [])  # event row rolled back too
        self.assertEqual(h.devices.get("door").state, "unknown")  # memory untouched
        self.assertFalse(original.locked())  # lock released after the failure


if __name__ == "__main__":
    unittest.main()
