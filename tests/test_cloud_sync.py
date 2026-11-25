"""M5: Cloud Sync Engine against a mock cloud (tests T05, T06, T10; Demo 3)."""
from __future__ import annotations

import unittest
from datetime import timedelta

from hauspilot_controller.cloud.sync import CloudSyncEngine, SyncSettings
from hauspilot_controller.domain.contracts import CommandStatus, to_iso
from hauspilot_controller.domain.security.models import SecurityMode
from tests.support import OWNER, FakeCloud, FullHarness


class SyncBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.h = await FullHarness(outbox=True, confirm_timeout=0.1).start()
        self.addAsyncCleanup(self.h.stop)
        self.cloud = FakeCloud()
        self.sync = self.engine(self.h)
        for dev_id, kind in (("door", "door_sensor"), ("siren", "siren"), ("lamp", "light")):
            await self.h.sim.ensure_device(dev_id, kind, announce=True)
        await self.h.settle()

    def engine(self, h, **settings):
        return CloudSyncEngine(
            h.store, h.devices, self.cloud, h.outbox, controller_id="ctl-1",
            settings=SyncSettings(interval=0.05, backoff_base=2.0, backoff_max=60.0, **settings),
            clock=h.clock, rng=lambda: 0.5)  # rng 0.5 = no jitter

    async def counts(self):
        async with self.h.store.read() as tx:
            return await tx.outbox.counts()

    async def rows(self):
        async with self.h.store.read() as tx:
            return await tx.outbox.due(self.h.clock() + timedelta(days=1), 1000)


class DeliveryTests(SyncBase):
    async def test_T06_pending_events_are_delivered_and_marked(self):
        pending = (await self.counts())["pending"]
        report = await self.sync.sync_once()
        self.assertEqual((report.sent, report.delivered, report.failed), (pending, pending, 0))
        self.assertEqual(await self.counts(), {"delivered": pending})
        self.assertEqual(len(self.cloud.events), pending)
        batch = self.cloud.batches[0]
        self.assertEqual((batch["controller_id"], batch["schema_version"]), ("ctl-1", 1))
        self.assertEqual((await self.sync.sync_once()).sent, 0)  # nothing left to send

    async def test_T05_cloud_outage_does_not_stop_local_decisions(self):
        self.cloud.timeouts = 100
        await self.h.security.arm(SecurityMode.AWAY, OWNER)
        await self.h.sim.act("door", "open")
        await self.h.settle()
        report = await self.sync.sync_once()
        self.assertEqual(report.delivered, 0)
        self.assertIn("timeout", report.error)
        status = self.h.security.status()
        self.assertEqual(status.alarm_state, "triggered")  # decided locally
        self.assertEqual(self.h.devices.get("siren").states["alarm"].value, "active")
        self.assertEqual(self.cloud.events, {})
        self.assertGreater((await self.counts())["pending"], 0)  # queued, not lost

    async def test_demo3_events_arrive_after_the_cloud_comes_back(self):
        self.cloud.timeouts = 1
        await self.h.security.arm(SecurityMode.AWAY, OWNER)
        await self.h.sim.act("door", "open")
        await self.h.settle()
        await self.sync.sync_once()  # fails
        self.h.clock.advance(10)  # past the backoff
        report = await self.sync.sync_once()
        self.assertEqual(report.failed, 0)
        types = {e["payload"].get("type") for e in self.cloud.events.values()}
        self.assertIn("intrusion", types)
        capabilities = {e["payload"].get("capability") for e in self.cloud.events.values()}
        self.assertIn("contact", capabilities)

    async def test_backoff_grows_and_rows_wait_until_due(self):
        self.cloud.timeouts = 100
        await self.sync.sync_once()
        rows = await self.rows()
        self.assertTrue(all(r.attempts == 1 for r in rows))
        wait1 = rows[0].next_attempt_at - self.h.clock.now
        self.assertGreater(wait1, timedelta(seconds=1))
        self.assertEqual((await self.sync.sync_once()).sent, 0)  # still backing off
        self.h.clock.advance(5)
        await self.sync.sync_once()
        rows = await self.rows()
        self.assertTrue(all(r.attempts == 2 for r in rows))
        self.assertGreater(rows[0].next_attempt_at - self.h.clock.now, wait1)  # 2s, then 4s
        self.assertTrue(all(r.last_error == "timeout" for r in rows))

    async def test_http_error_is_retried(self):
        self.cloud.http_errors = 1
        report = await self.sync.sync_once()
        self.assertIn("503", report.error)
        self.h.clock.advance(10)
        self.assertEqual((await self.sync.sync_once()).failed, 0)

    async def test_lost_ack_means_resend_but_exactly_once_effect(self):
        self.cloud.lost_acks = 1  # the cloud stored the batch, but the ACK never arrived
        await self.sync.sync_once()
        stored = dict(self.cloud.events)
        self.assertTrue(stored)
        self.h.clock.advance(10)
        await self.sync.sync_once()  # same event_ids sent again
        self.assertEqual(self.cloud.events.keys(), stored.keys())  # idempotent by event_id
        self.assertGreater(self.cloud.calls, 1)
        self.assertNotIn("pending", await self.counts())

    async def test_partial_ack_keeps_the_rest_pending_and_checkpoint_is_contiguous(self):
        total = (await self.counts())["pending"]
        self.cloud.accept_limit = 2
        report = await self.sync.sync_once()
        self.assertEqual((report.delivered, report.failed), (2, total - 2))
        async with self.h.store.read() as tx:
            self.assertEqual(await tx.outbox.get_checkpoint("events"), 2)  # settled prefix
        self.cloud.accept_limit = None
        self.h.clock.advance(10)
        await self.sync.sync_once()
        self.assertEqual(await self.counts(), {"delivered": total})
        async with self.h.store.read() as tx:
            self.assertEqual(await tx.outbox.get_checkpoint("events"), total)

    async def test_rejected_events_are_not_retried(self):
        row = (await self.rows())[0]
        self.cloud.reject = {row.event_id: "schema violation"}
        report = await self.sync.sync_once()
        self.assertEqual(report.rejected, 1)
        self.h.clock.advance(1000)
        await self.sync.sync_once()
        counts = await self.counts()
        self.assertEqual(counts["rejected"], 1)
        self.assertNotIn("pending", counts)

    async def test_batches_respect_batch_size_and_order(self):
        sync = self.engine(self.h, batch_size=3)
        await sync.sync_once()
        self.assertEqual(len(self.cloud.batches[0]["events"]), 3)
        first_ids = [e["event_id"] for e in self.cloud.batches[0]["events"]]
        rows = await self.rows()
        self.assertNotIn(rows[0].event_id, first_ids)  # the next batch continues after them

    async def test_delivered_rows_are_pruned_after_retention(self):
        await self.sync.sync_once()
        self.h.clock.advance(8 * 86400)
        await self.h.sim.act("door", "open")
        await self.sync.sync_once()  # prune runs after a delivery
        counts = await self.counts()
        self.assertEqual(counts, {"delivered": 1})

    async def test_T10_in_flight_rows_return_to_pending_after_a_crash(self):
        async with self.h.store.transaction() as tx:  # simulate: batch marked in flight, then crash
            rows = await tx.outbox.due(self.h.clock(), 100)
            for r in rows:
                r.status = "in_flight"
            await tx.outbox.update(rows)
        self.assertNotIn("pending", await self.counts())
        fresh = self.engine(self.h)  # a restarted process
        self.assertEqual(await fresh.recover(), len(rows))
        self.assertEqual((await self.counts())["pending"], len(rows))
        self.assertEqual((await fresh.sync_once()).delivered, len(rows))

    async def test_worker_loop_delivers_new_events_promptly(self):
        await self.sync.start()
        self.addAsyncCleanup(self.sync.stop)
        await self.h.sim.act("door", "open")  # wakes the worker through the outbox policy
        from tests.support import wait_until

        await wait_until(lambda: any(
            e["payload"].get("value") == "open" for e in self.cloud.events.values()))
        self.assertNotIn("pending", await self.counts())


class CloudCommandTests(SyncBase):
    def command(self, command_id="c1", seconds=60, **kw):
        base = {"command_id": command_id, "device_id": "lamp", "capability": "power",
                "action": "turn_on", "expires_at": to_iso(self.h.clock.now + timedelta(seconds=seconds))}
        return {**base, **kw}

    async def test_valid_command_runs_through_the_normal_path_and_reports_back(self):
        self.cloud.commands = [self.command()]
        self.assertEqual(await self.sync.poll_commands(), 1)
        await self.h.settle()
        self.assertEqual(self.h.devices.get("lamp").states["power"].value, "on")
        rec = await self.h.devices.get_command("c1")
        self.assertEqual((rec.requested_by, rec.status), ("cloud", CommandStatus.CONFIRMED))
        self.assertEqual(self.cloud.results[0][0], "c1")

    async def test_expired_command_is_not_executed(self):
        self.cloud.commands = [self.command(seconds=-5)]
        await self.sync.poll_commands()
        await self.h.settle()
        self.assertEqual((await self.h.devices.get_command("c1")).status, CommandStatus.EXPIRED)
        self.assertEqual(self.h.devices.get("lamp").states["power"].value, "off")

    async def test_replayed_command_is_a_no_op(self):
        self.cloud.commands = [self.command()]
        await self.sync.poll_commands()
        await self.h.settle()
        self.cloud.commands = [self.command()]  # the cloud redelivers the same command_id
        await self.sync.poll_commands()
        await self.h.settle()
        async with self.h.store.read() as tx:
            mine = [c for c in await tx.commands.recent(50) if c.requested_by == "cloud"]
        self.assertEqual(len(mine), 1)

    async def test_commands_without_expiry_or_malformed_are_ignored(self):
        self.cloud.commands = [self.command("c2", expires_at=None), {"command_id": "c3"}]
        self.assertEqual(await self.sync.poll_commands(), 0)
        self.assertIsNone(await self.h.devices.get_command("c2"))

    async def test_poll_survives_a_transport_error(self):
        async def boom():
            from hauspilot_controller.cloud.transport import TransportError

            raise TransportError("down")

        self.cloud.pending_commands = boom
        self.assertEqual(await self.sync.poll_commands(), 0)


if __name__ == "__main__":
    unittest.main()
