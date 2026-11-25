"""Store contract: the SAME assertions run against every Store implementation.

``InMemoryStore`` runs everywhere. ``SqlAlchemyStore`` (the real SQLite store, created through
Alembic migrations) runs when SQLAlchemy, aiosqlite and Alembic are installed, so a green run
there proves the ORM models, the repositories and the migrations agree with the contract.
"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from hauspilot_controller.domain.contracts import Availability, CommandRecord, CommandStatus
from hauspilot_controller.domain.devices.models import DeviceRecord, DeviceUpdate, StateValue
from hauspilot_controller.persistence.records import (
    AutomationRuleRecord,
    AutomationRunRecord,
    OutboxRow,
    SecurityConfiguration,
    SecurityEventRecord,
    StoredEvent,
)

T0 = datetime(2026, 11, 23, 12, 0, tzinfo=UTC)


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def door(device_id: str = "front-door") -> DeviceRecord:
    return DeviceRecord(id=device_id, kind="door_sensor", integration_source="simulator",
                        external_id=device_id, name=device_id, capabilities=["contact"])


def ev(event_id: str, device_id: str = "front-door", t: float = 1, value="open") -> StoredEvent:
    return StoredEvent(event_id, device_id, f"door_{value}", at(t), "contact", value, "simulator",
                       "online", 1)


class StoreContract:
    """Mixin: combine with unittest.IsolatedAsyncioTestCase and implement make_store()."""

    async def make_store(self):  # pragma: no cover - implemented by subclasses
        raise NotImplementedError

    async def asyncSetUp(self):
        self.store = await self.make_store()
        self.addAsyncCleanup(self.store.close)

    async def put_device(self, device: DeviceRecord | None = None) -> None:
        async with self.store.transaction() as tx:
            await tx.devices.save(device or door())

    # ------------------------------------------------------------------ devices
    async def test_device_roundtrip_with_utc_timestamps(self):
        d = door()
        d.manufacturer, d.model, d.room_id = "Acme", "X1", "hall"
        d.availability, d.last_seen, d.state = Availability.ONLINE, at(5), "open"
        await self.put_device(d)
        async with self.store.read() as tx:
            got = await tx.devices.get("front-door")
            everything = await tx.devices.all()
            missing = await tx.devices.get("nope")
        self.assertIsNone(missing)
        self.assertEqual([x.id for x in everything], ["front-door"])
        self.assertEqual((got.kind, got.state, got.manufacturer, got.model, got.room_id),
                         ("door_sensor", "open", "Acme", "X1", "hall"))
        self.assertEqual(got.capabilities, ["contact"])
        self.assertEqual((got.integration_source, got.external_id), ("simulator", "front-door"))
        self.assertEqual(got.availability, Availability.ONLINE)
        self.assertEqual(got.last_seen, at(5))
        self.assertIsNotNone(got.last_seen.tzinfo)  # explicit UTC (starter observation 6)

    async def test_apply_update_writes_state_rows_and_summary(self):
        await self.put_device()
        first = DeviceUpdate("front-door", Availability.ONLINE, at(1), "open", "contact",
                             StateValue("open", Availability.ONLINE, at(1)))
        second = DeviceUpdate("front-door", Availability.ONLINE, at(2), "closed", "contact",
                              StateValue("closed", Availability.ONLINE, at(2)))
        async with self.store.transaction() as tx:
            await tx.devices.apply_update(first)
        async with self.store.transaction() as tx:
            await tx.devices.apply_update(second)
        async with self.store.read() as tx:
            got = await tx.devices.get("front-door")
        self.assertEqual(got.state, "closed")
        self.assertEqual(got.states["contact"].value, "closed")
        self.assertEqual(got.states["contact"].updated_at, at(2))
        self.assertEqual(got.last_seen, at(2))
        offline = DeviceUpdate("front-door", Availability.OFFLINE, at(3), None, None, None)
        async with self.store.transaction() as tx:
            await tx.devices.apply_update(offline)
            got = await tx.devices.get("front-door")
        self.assertEqual((got.availability, got.state), (Availability.OFFLINE, "closed"))
        self.assertEqual(got.states["contact"].value, "closed")  # availability-only: state kept

    async def test_numeric_and_null_values_survive(self):
        t = DeviceRecord(id="t1", kind="temperature_sensor", integration_source="simulator",
                         external_id="t1", capabilities=["temperature"])
        await self.put_device(t)
        for value in (21.5, 40, None):
            upd = DeviceUpdate("t1", Availability.ONLINE, at(1), "x", "temperature",
                               StateValue(value, Availability.ONLINE, at(1)))
            async with self.store.transaction() as tx:
                await tx.devices.apply_update(upd)
            async with self.store.read() as tx:
                got = (await tx.devices.get("t1")).states["temperature"].value
            self.assertEqual(got, value)

    async def test_registry_save_keeps_per_capability_states(self):
        await self.put_device()
        upd = DeviceUpdate("front-door", Availability.ONLINE, at(1), "open", "contact",
                           StateValue("open", Availability.ONLINE, at(1)))
        async with self.store.transaction() as tx:
            await tx.devices.apply_update(upd)
        async with self.store.transaction() as tx:
            rec = await tx.devices.get("front-door")
            rec.name = "Front door"
            await tx.devices.save(rec)
        async with self.store.read() as tx:
            got = await tx.devices.get("front-door")
        self.assertEqual((got.name, got.state, got.states["contact"].value),
                         ("Front door", "open", "open"))

    async def test_reads_return_copies(self):
        await self.put_device()
        async with self.store.read() as tx:
            got = await tx.devices.get("front-door")
        got.name = "changed"
        got.capabilities.append("power")
        async with self.store.read() as tx:
            again = await tx.devices.get("front-door")
        self.assertEqual((again.name, again.capabilities), ("front-door", ["contact"]))

    # ------------------------------------------------------------------ events
    async def test_events_exists_recent_order_limit_and_filter(self):
        await self.put_device()
        await self.put_device(door("back-door"))
        async with self.store.transaction() as tx:
            await tx.events.add(ev("e1", "front-door", 1))
            await tx.events.add(ev("e2", "back-door", 3, "closed"))
            await tx.events.add(ev("e3", "front-door", 2))
        async with self.store.read() as tx:
            ids = lambda events: [e.id for e in events]  # noqa: E731
            self.assertEqual(ids(await tx.events.recent(10)), ["e2", "e3", "e1"])
            self.assertEqual(ids(await tx.events.recent(2)), ["e2", "e3"])
            self.assertEqual(ids(await tx.events.recent(10, "front-door")), ["e3", "e1"])
            self.assertTrue(await tx.events.exists("e1"))
            self.assertFalse(await tx.events.exists("zz"))
            top = (await tx.events.recent(1))[0]
        self.assertEqual((top.event_type, top.capability, top.value, top.source),
                         ("door_closed", "contact", "closed", "simulator"))
        self.assertEqual((top.availability, top.schema_version, top.occurred_at), ("online", 1, at(3)))

    async def test_events_with_equal_timestamps_list_the_latest_insert_first(self):
        await self.put_device()
        async with self.store.transaction() as tx:
            await tx.events.add(ev("first", t=1))
            await tx.events.add(ev("second", t=1))
        async with self.store.read() as tx:
            self.assertEqual([e.id for e in await tx.events.recent(10)], ["second", "first"])

    async def test_duplicate_event_id_is_an_error_and_rolls_back(self):
        await self.put_device()
        async with self.store.transaction() as tx:
            await tx.events.add(ev("e1"))
        with self.assertRaises(Exception):  # noqa: B017 - ValueError or IntegrityError
            async with self.store.transaction() as tx:
                await tx.events.add(ev("e1"))
        async with self.store.read() as tx:
            self.assertEqual(len(await tx.events.recent(10)), 1)

    # ------------------------------------------------------------------ commands
    async def test_commands_upsert_get_and_recent(self):
        rec = CommandRecord("c1", "ghost-device", "brightness", "set", "tablet",
                            CommandStatus.VALIDATED, at(1), at(1), value=40.5, expires_at=at(60))
        async with self.store.transaction() as tx:
            await tx.commands.save(rec)
        rec.status, rec.detail, rec.code, rec.updated_at = CommandStatus.ACCEPTED, "ok", "x", at(2)
        later = CommandRecord("c2", "lamp", "power", "turn_on", "cloud", CommandStatus.REJECTED,
                              at(5), at(5), code="device_unavailable", detail="offline")
        async with self.store.transaction() as tx:
            await tx.commands.save(rec)
            await tx.commands.save(later)
        async with self.store.read() as tx:
            got = await tx.commands.get("c1")
            recent = await tx.commands.recent(10)
            nothing = await tx.commands.get("nope")
        self.assertIsNone(nothing)
        self.assertEqual((got.status, got.detail, got.code, got.value), (CommandStatus.ACCEPTED, "ok", "x", 40.5))
        self.assertEqual((got.expires_at, got.created_at, got.updated_at), (at(60), at(1), at(2)))
        self.assertEqual([c.command_id for c in recent], ["c2", "c1"])  # newest first

    # ------------------------------------------------------------------ security
    async def test_security_configuration_and_events(self):
        async with self.store.read() as tx:
            self.assertIsNone(await tx.security.load_configuration())
        policies = {"away": [{"kind": "door_sensor", "capability": "contact", "value": "open"}]}
        async with self.store.transaction() as tx:
            await tx.security.save_configuration(SecurityConfiguration("away", "idle", policies, at(1)))
        async with self.store.transaction() as tx:
            await tx.security.save_configuration(
                SecurityConfiguration("away", "triggered", policies, at(2)))
            await tx.security.add_event(SecurityEventRecord(
                "s1", "intrusion", "away", at(2), "front-door", "e1", None, {"value": "open"}))
            await tx.security.add_event(SecurityEventRecord(
                "s0", "mode_changed", "away", at(1), actor="alice", detail={"to": "away"}))
        async with self.store.read() as tx:
            config = await tx.security.load_configuration()
            events = await tx.security.recent_events(10)
        self.assertEqual((config.mode, config.alarm_state, config.updated_at),
                         ("away", "triggered", at(2)))
        self.assertEqual(config.sensor_policies, policies)
        self.assertEqual([e.id for e in events], ["s1", "s0"])
        self.assertEqual((events[0].device_id, events[0].source_event_id, events[0].detail),
                         ("front-door", "e1", {"value": "open"}))
        self.assertEqual((events[1].actor, events[1].detail), ("alice", {"to": "away"}))

    # ------------------------------------------------------------------ automations
    async def test_rules_runs_and_cascade_delete(self):
        definition = {"trigger": {"device_id": "m", "capability": "motion"}, "actions": [{"x": 1}]}
        async with self.store.transaction() as tx:
            await tx.automations.save_rule(AutomationRuleRecord("b", "B", True, definition, at(1), at(1)))
            await tx.automations.save_rule(AutomationRuleRecord("a", "A", False, definition, at(1), at(1)))
            await tx.automations.save_rule(AutomationRuleRecord("a", "A2", False, definition, at(1), at(9)))
            await tx.automations.add_run(AutomationRunRecord("r1", "a", "executed", at(1), "e1", {"n": 1}))
            await tx.automations.add_run(AutomationRunRecord("r2", "a", "skipped", at(2)))
            await tx.automations.add_run(AutomationRunRecord("r3", "b", "failed", at(3)))
        async with self.store.read() as tx:
            rules = await tx.automations.rules()
            self.assertEqual([r.id for r in rules], ["a", "b"])
            self.assertEqual((rules[0].name, rules[0].enabled, rules[0].definition,
                              rules[0].created_at, rules[0].updated_at),
                             ("A2", False, definition, at(1), at(9)))
            self.assertEqual([r.id for r in await tx.automations.recent_runs("a")], ["r2", "r1"])
            self.assertEqual([r.id for r in await tx.automations.recent_runs()], ["r3", "r2", "r1"])
            self.assertEqual((await tx.automations.recent_runs("a", 10))[1].detail, {"n": 1})
        async with self.store.transaction() as tx:
            self.assertTrue(await tx.automations.delete_rule("a"))
            self.assertFalse(await tx.automations.delete_rule("a"))
            self.assertEqual([r.id for r in await tx.automations.recent_runs()], ["r3"])

    # ------------------------------------------------------------------ outbox
    async def test_outbox_lifecycle(self):
        rows = [OutboxRow(f"o{i}", "device_events", {"n": i}, at(0), at(t))
                for i, t in ((1, 0), (2, 0), (3, 100))]
        async with self.store.transaction() as tx:
            for row in rows:
                await tx.outbox.add(row)
        self.assertEqual([r.id for r in rows], [1, 2, 3])  # monotonic ids assigned by the store
        async with self.store.transaction() as tx:
            due = await tx.outbox.due(at(10), 10)
            self.assertEqual([(r.event_id, r.payload) for r in due], [("o1", {"n": 1}), ("o2", {"n": 2})])
            self.assertEqual([r.event_id for r in await tx.outbox.due(at(10), 1)], ["o1"])
            self.assertEqual(await tx.outbox.next_due_at(), at(0))
            due[0].status, due[0].attempts, due[0].delivered_at = "delivered", 1, at(11)
            due[1].status, due[1].attempts, due[1].last_error = "in_flight", 1, "boom"
            await tx.outbox.update(due)
        async with self.store.read() as tx:
            self.assertEqual(await tx.outbox.counts(), {"delivered": 1, "in_flight": 1, "pending": 1})
            self.assertEqual((await tx.outbox.min_open_id(), await tx.outbox.max_id()), (2, 3))
            self.assertEqual(await tx.outbox.next_due_at(), at(100))
        async with self.store.transaction() as tx:
            self.assertEqual(await tx.outbox.reset_in_flight(), 1)
            self.assertEqual(await tx.outbox.counts(), {"delivered": 1, "pending": 2})
            self.assertIsNone(await tx.outbox.get_checkpoint("events"))
            await tx.outbox.save_checkpoint("events", 1, at(12))
            await tx.outbox.save_checkpoint("events", 2, at(13))
            self.assertEqual(await tx.outbox.get_checkpoint("events"), 2)
            self.assertEqual(await tx.outbox.prune_delivered(at(5)), 0)
            self.assertEqual(await tx.outbox.prune_delivered(at(20)), 1)
            self.assertEqual(await tx.outbox.counts(), {"pending": 2})
        with self.assertRaises(Exception):  # noqa: B017 - event_id is unique
            async with self.store.transaction() as tx:
                await tx.outbox.add(OutboxRow("o2", "device_events", {}, at(0), at(0)))

    async def test_empty_outbox_queries(self):
        async with self.store.read() as tx:
            self.assertEqual(await tx.outbox.counts(), {})
            self.assertEqual((await tx.outbox.min_open_id(), await tx.outbox.max_id(),
                              await tx.outbox.next_due_at()), (None, None, None))
            self.assertEqual(await tx.outbox.due(at(1), 5), [])

    # ------------------------------------------------------------------ transactions
    async def test_transaction_is_all_or_nothing(self):
        await self.put_device()
        with self.assertRaises(RuntimeError):
            async with self.store.transaction() as tx:
                await tx.events.add(ev("e1"))
                await tx.outbox.add(OutboxRow("e1", "device_events", {}, at(1), at(1)))
                raise RuntimeError("boom")
        async with self.store.read() as tx:
            self.assertFalse(await tx.events.exists("e1"))
            self.assertEqual(await tx.outbox.counts(), {})

    async def test_concurrent_writers_are_serialised(self):
        await self.put_device()

        async def write(i: int) -> None:
            async with self.store.transaction() as tx:
                await tx.events.add(ev(f"e{i}", t=i))
                await asyncio.sleep(0)  # yield while holding the transaction

        await asyncio.gather(*(write(i) for i in range(25)))
        async with self.store.read() as tx:
            self.assertEqual(len(await tx.events.recent(100)), 25)

    async def test_ping(self):
        self.assertTrue(await self.store.ping())
