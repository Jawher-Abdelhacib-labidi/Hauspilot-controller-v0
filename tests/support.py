"""Shared test helpers: a deterministic clock and a ready-wired core (no web framework)."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from hauspilot_controller.domain.auth import Principal
from hauspilot_controller.domain.automations.engine import AutomationEngine
from hauspilot_controller.domain.bus import EventBus
from hauspilot_controller.domain.devices.manager import CommandSettings, DeviceManager
from hauspilot_controller.domain.events.manager import EventManager
from hauspilot_controller.domain.outbox import OutboxPolicy
from hauspilot_controller.domain.security.engine import SecurityEngine
from hauspilot_controller.integrations.simulator.adapter import SimulatorAdapter
from hauspilot_controller.persistence.memory import InMemoryStore

OWNER = Principal("alice", frozenset({"owner"}))
MEMBER = Principal("carol", frozenset({"member"}))
VIEWER = Principal("bob", frozenset({"viewer"}))


class FakeClock:
    """Monotonic fake clock: every call advances 1 ms so events never share a timestamp."""

    def __init__(self, start: datetime | None = None) -> None:
        self.now = start or datetime(2026, 11, 23, 12, 0, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        value = self.now
        self.now += timedelta(milliseconds=1)
        return value

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


class CoreHarness:
    """Device Manager + Event Manager + Simulator over an in-memory store."""

    def __init__(self, *, outbox: bool = False, confirm_timeout: float = 0.2, store=None,
                 clock: FakeClock | None = None) -> None:
        self.clock = clock or FakeClock()
        self.store = store or InMemoryStore()
        self.bus = EventBus()
        self.outbox = OutboxPolicy(enabled=outbox)
        self.devices = DeviceManager(
            self.store,
            settings=CommandSettings(dispatch_timeout=1.0, confirm_timeout=confirm_timeout),
            clock=self.clock,
        )
        self.events = EventManager(self.store, self.devices, self.bus, self.outbox, clock=self.clock)
        self.sim = SimulatorAdapter(self.devices.register, clock=self.clock)
        self.devices.register_adapter(self.sim)
        self.bus.subscribe("devices", self.devices.on_event)

    async def start(self):
        await self.devices.load()
        for device in self.devices.by_source("simulator"):
            self.sim.restore(device)
        await self.sim.start(self.events.ingest_adapter_event, self._connected)
        return self

    async def _connected(self, source: str, connected: bool) -> None:
        self.devices.set_source_connected(source, connected)

    async def stop(self) -> None:
        await self.devices.stop()
        await self.sim.stop()

    async def settle(self) -> None:
        await self.sim.settle()
        await self.devices.settle()
        await self.sim.settle()


class FullHarness(CoreHarness):
    """Core + Security Engine + Automation Engine, wired the way the Runtime wires them."""

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.security = SecurityEngine(self.store, self.devices, self.outbox, clock=self.clock,
                                       siren_max_attempts=2)
        self.automations = AutomationEngine(self.store, self.devices,
                                            mode_provider=lambda: self.security.mode,
                                            clock=self.clock)
        self.bus.subscribe("security", self.security.on_event)
        self.bus.subscribe("automations", self.automations.on_event)
        self.devices.add_command_listener(self.security.on_command_update)

    async def start(self):
        await self.devices.load()
        for device in self.devices.by_source("simulator"):
            self.sim.restore(device)
        await self.security.start()
        await self.automations.start()
        await self.sim.start(self.events.ingest_adapter_event, self._connected)
        await self.security.resume()
        return self


# ---------------------------------------------------------------------------- fakes
import asyncio  # noqa: E402
from contextlib import asynccontextmanager  # noqa: E402

from hauspilot_controller.cloud.transport import BatchResponse, TransportError  # noqa: E402
from hauspilot_controller.integrations.home_assistant.adapter import HAError  # noqa: E402


class FakeCloud:
    """In-process mock cloud (Handoff §6): timeouts, HTTP errors, partial ACKs, rejections,
    duplicates, and an idempotent store keyed by event_id."""

    def __init__(self) -> None:
        self.events: dict[str, dict] = {}
        self.calls = 0
        self.timeouts = 0  # next N calls raise a timeout before storing anything
        self.lost_acks = 0  # next N calls store the events, then time out (ACK lost)
        self.http_errors = 0  # next N calls answer HTTP 503
        self.accept_limit: int | None = None  # partial ACK: accept only the first N of a batch
        self.reject: dict[str, str] = {}
        self.commands: list[dict] = []
        self.results: list[tuple[str, str]] = []
        self.batches: list[dict] = []
        self.closed = False

    async def post_events(self, body):
        self.calls += 1
        self.batches.append(body)
        if self.timeouts:
            self.timeouts -= 1
            raise TransportError("timeout")
        if self.http_errors:
            self.http_errors -= 1
            return BatchResponse(503)
        accepted, rejected = [], []
        for item in body["events"]:
            if item["event_id"] in self.reject:
                rejected.append((item["event_id"], self.reject[item["event_id"]]))
            elif self.accept_limit is None or len(accepted) < self.accept_limit:
                self.events.setdefault(item["event_id"], item)  # idempotent by event_id
                accepted.append(item["event_id"])
        if self.lost_acks:
            self.lost_acks -= 1
            raise TransportError("connection reset before the ACK")
        return BatchResponse(200, tuple(accepted), tuple(rejected))

    async def pending_commands(self):
        return list(self.commands)

    async def post_command_result(self, command_id, status, detail):
        self.results.append((command_id, status))
        self.commands = [c for c in self.commands if c["command_id"] != command_id]

    async def aclose(self):
        self.closed = True


class FakeHA:
    """Stands in for Home Assistant's REST + WebSocket APIs."""

    def __init__(self, states=None) -> None:
        self.states = states or []
        self.calls: list[tuple[str, str, dict]] = []
        self.queue: asyncio.Queue = asyncio.Queue()
        self.refuse_connections = 0
        self.service_error: HAError | None = None
        self.subscriptions = 0
        self.closed = False

    async def get_states(self):
        return list(self.states)

    async def call_service(self, domain, service, data):
        if self.service_error is not None:
            raise self.service_error
        self.calls.append((domain, service, data))

    @asynccontextmanager
    async def subscribe(self):
        if self.refuse_connections:
            raise HAError("connection refused")
        self.subscriptions += 1

        async def stream():
            while True:
                item = await self.queue.get()
                if item is None:  # the connection drops
                    return
                yield item

        yield stream()

    def push(self, entity_id, state, attributes=None, when="2026-11-23T12:00:00+00:00"):
        self.queue.put_nowait({"event_type": "state_changed", "time_fired": when, "data": {
            "entity_id": entity_id,
            "new_state": {"entity_id": entity_id, "state": state, "attributes": attributes or {},
                          "last_updated": when}}})

    def drop(self):
        self.queue.put_nowait(None)

    async def aclose(self):
        self.closed = True


async def wait_until(predicate, timeout: float = 3.0, step: float = 0.01):
    """Poll until ``predicate()`` is truthy (sync or async); fail loudly on timeout."""
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        value = predicate()
        if asyncio.iscoroutine(value):
            value = await value
        if value:
            return value
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not reached before the timeout")
        await asyncio.sleep(step)
