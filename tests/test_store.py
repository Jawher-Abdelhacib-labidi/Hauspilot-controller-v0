"""Run the store contract against every implementation."""
from __future__ import annotations

import shutil
import sqlite3
import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path

from hauspilot_controller.persistence.memory import InMemoryStore
from tests.store_contract import StoreContract, ev, door, at

ROOT = Path(__file__).resolve().parents[1]
HAVE_SQL = all(find_spec(m) for m in ("sqlalchemy", "aiosqlite", "alembic"))
NEEDS_SQL = "needs the real stack (uv sync): sqlalchemy, aiosqlite, alembic"


class InMemoryStoreTests(StoreContract, unittest.IsolatedAsyncioTestCase):
    async def make_store(self):
        return InMemoryStore()


def migrate(url: str, revision: str = "head") -> None:
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, revision)


@unittest.skipUnless(HAVE_SQL, NEEDS_SQL)
class SqlAlchemyStoreTests(StoreContract, unittest.IsolatedAsyncioTestCase):
    """The real SQLite store on a schema created by ``alembic upgrade head``."""

    async def make_store(self):
        from hauspilot_controller.persistence.sqlalchemy_store import SqlAlchemyStore

        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.path = f"{self.tmp}/controller.db"
        migrate(f"sqlite:///{self.path}")
        self.url = f"sqlite+aiosqlite:///{self.path}"
        return SqlAlchemyStore(self.url)

    async def test_foreign_keys_are_enforced(self):  # starter observation 5
        with self.assertRaises(Exception):  # noqa: B017 - IntegrityError
            async with self.store.transaction() as tx:
                await tx.events.add(ev("e1", device_id="no-such-device"))

    async def test_data_survives_reopening_the_database_file(self):
        from hauspilot_controller.persistence.sqlalchemy_store import SqlAlchemyStore

        async with self.store.transaction() as tx:
            await tx.devices.save(door())
            await tx.events.add(ev("e1"))
        await self.store.close()
        reopened = SqlAlchemyStore(self.url)
        self.addAsyncCleanup(reopened.close)
        async with reopened.read() as tx:
            self.assertTrue(await tx.events.exists("e1"))
            self.assertEqual((await tx.events.recent(1))[0].occurred_at, at(1))

    async def test_naive_datetimes_are_refused(self):
        from datetime import datetime

        bad = ev("e9")
        bad.occurred_at = datetime(2026, 11, 23, 12, 0)  # no tzinfo
        await self.put_device()
        with self.assertRaises(Exception):  # noqa: B017 - ValueError / StatementError
            async with self.store.transaction() as tx:
                await tx.events.add(bad)

    async def test_wal_mode_can_be_enabled(self):
        from hauspilot_controller.persistence.sqlalchemy_store import SqlAlchemyStore

        wal = SqlAlchemyStore(self.url, wal=True)
        self.addAsyncCleanup(wal.close)
        self.assertTrue(await wal.ping())
        await wal.close()
        mode = sqlite3.connect(self.path).execute("PRAGMA journal_mode").fetchone()[0]
        self.assertEqual(mode.lower(), "wal")

    async def test_store_runs_the_whole_runtime(self):
        from hauspilot_controller.domain.security.models import SecurityMode
        from hauspilot_controller.runtime import Runtime, RuntimeConfig
        from tests.support import OWNER, wait_until

        cfg = RuntimeConfig(enable_simulator=True, command_confirm_timeout=0.3)
        rt = Runtime(self.store, cfg)
        await rt.start()
        await rt.simulator.ensure_device("door", "door_sensor", announce=True)
        await rt.simulator.ensure_device("siren", "siren", announce=True)
        await rt.security.arm(SecurityMode.AWAY, OWNER)
        await rt.simulator.act("door", "open")
        await wait_until(lambda: rt.devices.get("siren").states["alarm"].value == "active")
        await rt.stop()
        rt2 = Runtime(self.store, cfg)  # restart on the same database file (test T02)
        await rt2.start()
        self.addAsyncCleanup(rt2.stop)
        self.assertEqual((rt2.devices.get("door").state, rt2.security.status().alarm_state),
                         ("open", "triggered"))


@unittest.skipUnless(HAVE_SQL, NEEDS_SQL)
class MigrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.path = f"{self.tmp}/m.db"
        self.url = f"sqlite:///{self.path}"

    def tables(self):
        con = sqlite3.connect(self.path)
        try:
            return {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        finally:
            con.close()

    def test_upgrade_from_empty_creates_every_table(self):
        migrate(self.url)
        expected = {"devices", "device_events", "device_states", "commands", "automation_rules",
                    "automation_runs", "security_configurations", "security_events",
                    "sync_outbox", "sync_checkpoints", "alembic_version"}
        self.assertTrue(expected <= self.tables(), expected - self.tables())

    def test_models_and_migrations_do_not_drift(self):
        from alembic.autogenerate import compare_metadata
        from alembic.migration import MigrationContext
        from sqlalchemy import create_engine

        from hauspilot_controller.persistence.orm import Base

        migrate(self.url)
        engine = create_engine(self.url)
        with engine.connect() as connection:
            context = MigrationContext.configure(connection, opts={"compare_type": False})
            diff = compare_metadata(context, Base.metadata)
        engine.dispose()
        self.assertEqual(diff, [], "ORM models and Alembic migrations disagree")

    def test_rows_written_by_the_starter_are_backfilled(self):
        migrate(self.url, "0001_initial")
        con = sqlite3.connect(self.path)
        con.execute("INSERT INTO devices (id, kind, state) VALUES ('front-door','door_sensor','open')")
        con.execute("INSERT INTO device_events (id, device_id, event_type, occurred_at) VALUES "
                    "('e1','front-door','door_open','2026-11-20 10:00:00.000000'),"
                    "('e0','front-door','door_closed','2026-11-20 09:00:00.000000')")
        con.commit()
        con.close()
        migrate(self.url)
        con = sqlite3.connect(self.path)
        try:
            device = con.execute("SELECT integration_source, external_id, name, capabilities, "
                                 "availability, last_seen FROM devices").fetchone()
            events = con.execute("SELECT id, capability, value, source, availability, schema_version "
                                 "FROM device_events ORDER BY id").fetchall()
            state = con.execute("SELECT device_id, capability, value, availability, updated_at "
                                "FROM device_states").fetchone()
        finally:
            con.close()
        self.assertEqual(device, ("simulator", "front-door", "front-door", '["contact"]', "online",
                                  "2026-11-20 10:00:00.000000"))
        self.assertEqual(events, [("e0", "contact", '"closed"', "simulator", "online", 1),
                                  ("e1", "contact", '"open"', "simulator", "online", 1)])
        self.assertEqual(state, ("front-door", "contact", '"open"', "online",
                                 "2026-11-20 10:00:00.000000"))

    async def test_starter_data_is_readable_through_the_store(self):
        from hauspilot_controller.domain.devices.manager import DeviceManager
        from hauspilot_controller.persistence.sqlalchemy_store import SqlAlchemyStore

        migrate(self.url, "0001_initial")
        con = sqlite3.connect(self.path)
        con.execute("INSERT INTO devices (id, kind, state) VALUES ('front-door','door_sensor','open')")
        con.commit()
        con.close()
        migrate(self.url)
        store = SqlAlchemyStore(f"sqlite+aiosqlite:///{self.path}")
        self.addAsyncCleanup(store.close)
        manager = DeviceManager(store)
        await manager.load()
        door_ = manager.get("front-door")
        self.assertEqual((door_.state, door_.states["contact"].value), ("open", "open"))
        self.assertEqual(manager.resolve("simulator", "front-door"), "front-door")

    def test_downgrade_to_base_and_back(self):  # downgrades are not exercised anywhere else
        from alembic import command
        from alembic.config import Config

        migrate(self.url)
        cfg = Config(str(ROOT / "alembic.ini"))
        cfg.set_main_option("script_location", str(ROOT / "migrations"))
        cfg.set_main_option("sqlalchemy.url", self.url)
        command.downgrade(cfg, "base")
        self.assertEqual(self.tables(), {"alembic_version"})
        command.upgrade(cfg, "head")
        self.assertIn("sync_outbox", self.tables())


if __name__ == "__main__":
    unittest.main()
