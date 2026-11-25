"""SQLite store on SQLAlchemy 2 (async) + aiosqlite: the V1 persistence baseline.

Single process, single writer: ``transaction()`` holds an asyncio lock, so concurrent writers
queue instead of hitting "database is locked". Foreign keys are enforced on every connection
(fixes the starter's observation 5). WAL is opt-in (decision D14: to evaluate).
Schema creation is Alembic's job (``alembic upgrade head``); this module never creates tables.
"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import delete, event, func, literal_column, select, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from ..domain.contracts import Availability, CommandRecord, CommandStatus
from ..domain.devices.models import DeviceRecord, DeviceUpdate, StateValue
from .orm import (
    AutomationRuleRow,
    AutomationRunRow,
    CommandRow,
    DeviceEventRow,
    DeviceRow,
    DeviceStateRow,
    SecurityConfigurationRow,
    SecurityEventRow,
    SyncCheckpointRow,
    SyncOutboxRow,
)
from .ports import Transaction
from .records import (
    OUTBOX_DELIVERED,
    OUTBOX_IN_FLIGHT,
    OUTBOX_PENDING,
    AutomationRuleRecord,
    AutomationRunRecord,
    OutboxRow,
    SecurityConfiguration,
    SecurityEventRecord,
    StoredEvent,
)

SECURITY_ROW_ID = "default"
_NEWEST_FIRST_TIE = literal_column("rowid").desc()


def _device(row: DeviceRow, states: dict[str, StateValue]) -> DeviceRecord:
    return DeviceRecord(
        id=row.id,
        kind=row.kind,
        integration_source=row.integration_source,
        external_id=row.external_id,
        name=row.name,
        room_id=row.room_id,
        manufacturer=row.manufacturer,
        model=row.model,
        capabilities=list(row.capabilities or []),
        availability=Availability(row.availability),
        last_seen=row.last_seen,
        state=row.state,
        states=states,
    )


def _state(row: DeviceStateRow) -> StateValue:
    return StateValue(row.value, Availability(row.availability), row.updated_at)


class _Devices:
    def __init__(self, s: AsyncSession) -> None:
        self._s = s

    async def all(self) -> list[DeviceRecord]:
        rows = (await self._s.execute(select(DeviceRow).order_by(DeviceRow.id))).scalars().all()
        states: dict[str, dict[str, StateValue]] = {}
        for st in (await self._s.execute(select(DeviceStateRow))).scalars().all():
            states.setdefault(st.device_id, {})[st.capability] = _state(st)
        return [_device(r, states.get(r.id, {})) for r in rows]

    async def get(self, device_id: str) -> DeviceRecord | None:
        row = await self._s.get(DeviceRow, device_id)
        if row is None:
            return None
        found = (
            await self._s.execute(select(DeviceStateRow).where(DeviceStateRow.device_id == device_id))
        ).scalars().all()
        return _device(row, {st.capability: _state(st) for st in found})

    async def save(self, device: DeviceRecord) -> None:
        row = await self._s.get(DeviceRow, device.id)
        if row is None:
            row = DeviceRow(id=device.id)
            self._s.add(row)
        row.kind = device.kind
        row.state = device.state
        row.name = device.name
        row.room_id = device.room_id
        row.manufacturer = device.manufacturer
        row.model = device.model
        row.integration_source = device.integration_source
        row.external_id = device.external_id
        row.capabilities = list(device.capabilities)
        row.availability = device.availability.value
        row.last_seen = device.last_seen
        await self._s.flush()

    async def apply_update(self, upd: DeviceUpdate) -> None:
        row = await self._s.get(DeviceRow, upd.device_id)
        if row is None:
            raise KeyError(f"unknown device {upd.device_id}")
        row.availability = upd.availability.value
        row.last_seen = upd.last_seen
        if upd.summary_state is not None:
            row.state = upd.summary_state
        if upd.capability is not None and upd.state is not None:
            st = await self._s.get(DeviceStateRow, (upd.device_id, upd.capability))
            if st is None:
                st = DeviceStateRow(device_id=upd.device_id, capability=upd.capability)
                self._s.add(st)
            st.value = upd.state.value
            st.availability = upd.state.availability.value
            st.updated_at = upd.state.updated_at
        await self._s.flush()


class _Events:
    def __init__(self, s: AsyncSession) -> None:
        self._s = s

    async def exists(self, event_id: str) -> bool:
        found = await self._s.execute(select(DeviceEventRow.id).where(DeviceEventRow.id == event_id))
        return found.first() is not None

    async def add(self, e: StoredEvent) -> None:
        self._s.add(
            DeviceEventRow(
                id=e.id,
                device_id=e.device_id,
                event_type=e.event_type,
                occurred_at=e.occurred_at,
                capability=e.capability,
                value=e.value,
                source=e.source,
                availability=e.availability,
                schema_version=e.schema_version,
            )
        )
        await self._s.flush()

    async def recent(self, limit: int = 100, device_id: str | None = None) -> list[StoredEvent]:
        query = select(DeviceEventRow)
        if device_id is not None:
            query = query.where(DeviceEventRow.device_id == device_id)
        query = query.order_by(DeviceEventRow.occurred_at.desc(), _NEWEST_FIRST_TIE).limit(limit)
        return [
            StoredEvent(r.id, r.device_id, r.event_type, r.occurred_at, r.capability, r.value,
                        r.source, r.availability, r.schema_version)
            for r in (await self._s.execute(query)).scalars().all()
        ]


def _command(r: CommandRow) -> CommandRecord:
    return CommandRecord(
        command_id=r.command_id, device_id=r.device_id, capability=r.capability, action=r.action,
        requested_by=r.requested_by, status=CommandStatus(r.status), created_at=r.created_at,
        updated_at=r.updated_at, value=r.value, detail=r.detail, code=r.code,
        expires_at=r.expires_at,
    )


class _Commands:
    def __init__(self, s: AsyncSession) -> None:
        self._s = s

    async def get(self, command_id: str) -> CommandRecord | None:
        row = await self._s.get(CommandRow, command_id)
        return None if row is None else _command(row)

    async def save(self, rec: CommandRecord) -> None:
        row = await self._s.get(CommandRow, rec.command_id)
        if row is None:
            row = CommandRow(command_id=rec.command_id)
            self._s.add(row)
        row.device_id = rec.device_id
        row.capability = rec.capability
        row.action = rec.action
        row.value = rec.value
        row.requested_by = rec.requested_by
        row.status = rec.status.value
        row.detail = rec.detail
        row.code = rec.code
        row.expires_at = rec.expires_at
        row.created_at = rec.created_at
        row.updated_at = rec.updated_at
        await self._s.flush()

    async def recent(self, limit: int = 100) -> list[CommandRecord]:
        query = select(CommandRow).order_by(CommandRow.created_at.desc(), _NEWEST_FIRST_TIE)
        return [_command(r) for r in (await self._s.execute(query.limit(limit))).scalars().all()]


class _Security:
    def __init__(self, s: AsyncSession) -> None:
        self._s = s

    async def load_configuration(self) -> SecurityConfiguration | None:
        row = await self._s.get(SecurityConfigurationRow, SECURITY_ROW_ID)
        if row is None:
            return None
        return SecurityConfiguration(row.mode, row.alarm_state, dict(row.sensor_policies or {}),
                                     row.updated_at)

    async def save_configuration(self, config: SecurityConfiguration) -> None:
        row = await self._s.get(SecurityConfigurationRow, SECURITY_ROW_ID)
        if row is None:
            row = SecurityConfigurationRow(id=SECURITY_ROW_ID)
            self._s.add(row)
        row.mode = config.mode
        row.alarm_state = config.alarm_state
        row.sensor_policies = config.sensor_policies
        row.updated_at = config.updated_at
        await self._s.flush()

    async def add_event(self, e: SecurityEventRecord) -> None:
        self._s.add(SecurityEventRow(
            id=e.id, type=e.type, mode=e.mode, device_id=e.device_id,
            source_event_id=e.source_event_id, actor=e.actor, detail=e.detail,
            occurred_at=e.occurred_at))
        await self._s.flush()

    async def recent_events(self, limit: int = 100) -> list[SecurityEventRecord]:
        query = (select(SecurityEventRow)
                 .order_by(SecurityEventRow.occurred_at.desc(), _NEWEST_FIRST_TIE).limit(limit))
        return [
            SecurityEventRecord(r.id, r.type, r.mode, r.occurred_at, r.device_id,
                                r.source_event_id, r.actor, dict(r.detail or {}))
            for r in (await self._s.execute(query)).scalars().all()
        ]


class _Automations:
    def __init__(self, s: AsyncSession) -> None:
        self._s = s

    async def rules(self) -> list[AutomationRuleRecord]:
        rows = (await self._s.execute(select(AutomationRuleRow).order_by(AutomationRuleRow.id))
                ).scalars().all()
        return [AutomationRuleRecord(r.id, r.name, r.enabled, dict(r.definition or {}),
                                     r.created_at, r.updated_at) for r in rows]

    async def save_rule(self, rule: AutomationRuleRecord) -> None:
        row = await self._s.get(AutomationRuleRow, rule.id)
        if row is None:
            row = AutomationRuleRow(id=rule.id)
            self._s.add(row)
        row.name = rule.name
        row.enabled = rule.enabled
        row.definition = rule.definition
        row.created_at = rule.created_at
        row.updated_at = rule.updated_at
        await self._s.flush()

    async def delete_rule(self, rule_id: str) -> bool:
        await self._s.execute(delete(AutomationRunRow).where(AutomationRunRow.rule_id == rule_id))
        result = await self._s.execute(delete(AutomationRuleRow).where(AutomationRuleRow.id == rule_id))
        return bool(result.rowcount)

    async def add_run(self, run: AutomationRunRecord) -> None:
        self._s.add(AutomationRunRow(id=run.id, rule_id=run.rule_id, event_id=run.event_id,
                                     status=run.status, detail=run.detail, started_at=run.started_at))
        await self._s.flush()

    async def recent_runs(self, rule_id: str | None = None, limit: int = 100
                          ) -> list[AutomationRunRecord]:
        query = select(AutomationRunRow)
        if rule_id is not None:
            query = query.where(AutomationRunRow.rule_id == rule_id)
        query = query.order_by(AutomationRunRow.started_at.desc(), _NEWEST_FIRST_TIE).limit(limit)
        return [
            AutomationRunRecord(r.id, r.rule_id, r.status, r.started_at, r.event_id,
                                dict(r.detail or {}))
            for r in (await self._s.execute(query)).scalars().all()
        ]


def _outbox(r: SyncOutboxRow) -> OutboxRow:
    return OutboxRow(
        event_id=r.event_id, stream=r.stream, payload=dict(r.payload or {}), created_at=r.created_at,
        next_attempt_at=r.next_attempt_at, status=r.status, attempts=r.attempts, id=r.id,
        delivered_at=r.delivered_at, last_error=r.last_error,
    )


class _Outbox:
    def __init__(self, s: AsyncSession) -> None:
        self._s = s

    async def add(self, row: OutboxRow) -> None:
        obj = SyncOutboxRow(
            event_id=row.event_id, stream=row.stream, payload=row.payload, status=row.status,
            attempts=row.attempts, next_attempt_at=row.next_attempt_at, created_at=row.created_at,
            delivered_at=row.delivered_at, last_error=row.last_error)
        self._s.add(obj)
        await self._s.flush()
        row.id = obj.id

    async def due(self, now: datetime, limit: int) -> list[OutboxRow]:
        query = (select(SyncOutboxRow)
                 .where(SyncOutboxRow.status == OUTBOX_PENDING, SyncOutboxRow.next_attempt_at <= now)
                 .order_by(SyncOutboxRow.id).limit(limit))
        return [_outbox(r) for r in (await self._s.execute(query)).scalars().all()]

    async def update(self, rows: list[OutboxRow]) -> None:
        for row in rows:
            obj = await self._s.get(SyncOutboxRow, row.id)
            if obj is None:
                raise KeyError(f"unknown outbox row {row.id}")
            obj.status = row.status
            obj.attempts = row.attempts
            obj.next_attempt_at = row.next_attempt_at
            obj.delivered_at = row.delivered_at
            obj.last_error = row.last_error
        await self._s.flush()

    async def reset_in_flight(self) -> int:
        result = await self._s.execute(
            update(SyncOutboxRow).where(SyncOutboxRow.status == OUTBOX_IN_FLIGHT)
            .values(status=OUTBOX_PENDING))
        return int(result.rowcount or 0)

    async def next_due_at(self) -> datetime | None:
        query = select(func.min(SyncOutboxRow.next_attempt_at)).where(
            SyncOutboxRow.status == OUTBOX_PENDING)
        return (await self._s.execute(query)).scalar_one_or_none()

    async def min_open_id(self) -> int | None:
        query = select(func.min(SyncOutboxRow.id)).where(
            SyncOutboxRow.status.in_((OUTBOX_PENDING, OUTBOX_IN_FLIGHT)))
        return (await self._s.execute(query)).scalar_one_or_none()

    async def max_id(self) -> int | None:
        return (await self._s.execute(select(func.max(SyncOutboxRow.id)))).scalar_one_or_none()

    async def get_checkpoint(self, stream: str) -> int | None:
        row = await self._s.get(SyncCheckpointRow, stream)
        return None if row is None else row.last_outbox_id

    async def save_checkpoint(self, stream: str, last_outbox_id: int, now: datetime) -> None:
        row = await self._s.get(SyncCheckpointRow, stream)
        if row is None:
            row = SyncCheckpointRow(stream=stream)
            self._s.add(row)
        row.last_outbox_id = last_outbox_id
        row.updated_at = now
        await self._s.flush()

    async def prune_delivered(self, before: datetime) -> int:
        result = await self._s.execute(
            delete(SyncOutboxRow).where(SyncOutboxRow.status == OUTBOX_DELIVERED,
                                        SyncOutboxRow.delivered_at < before))
        return int(result.rowcount or 0)

    async def counts(self) -> dict[str, int]:
        query = select(SyncOutboxRow.status, func.count()).group_by(SyncOutboxRow.status)
        return {status: int(n) for status, n in (await self._s.execute(query)).all()}


class _Tx:
    def __init__(self, session: AsyncSession) -> None:
        self.devices = _Devices(session)
        self.events = _Events(session)
        self.commands = _Commands(session)
        self.security = _Security(session)
        self.automations = _Automations(session)
        self.outbox = _Outbox(session)


class SqlAlchemyStore:
    def __init__(self, url: str, *, wal: bool = False, echo: bool = False) -> None:
        parsed = make_url(url)
        options: dict[str, Any] = {}
        if parsed.database in (None, "", ":memory:"):
            options["poolclass"] = StaticPool  # one shared connection for an in-memory database
        else:
            Path(parsed.database).parent.mkdir(parents=True, exist_ok=True)
        self.engine = create_async_engine(url, echo=echo, **options)

        @event.listens_for(self.engine.sync_engine, "connect")
        def _configure(dbapi_connection: Any, _record: Any) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=30000")
            if wal:
                cursor.execute("PRAGMA journal_mode=WAL")
            cursor.close()

        self._sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self._write_lock = asyncio.Lock()

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[Transaction]:
        async with self._write_lock:
            async with self._sessions() as session:
                async with session.begin():  # commit on success, rollback on any exception
                    yield _Tx(session)  # type: ignore[misc]

    @asynccontextmanager
    async def read(self) -> AsyncIterator[Transaction]:
        async with self._sessions() as session:
            yield _Tx(session)  # type: ignore[misc]

    async def ping(self) -> bool:
        try:
            async with self._sessions() as session:
                await session.execute(select(1))
            return True
        except Exception:
            return False

    async def close(self) -> None:
        await self.engine.dispose()
