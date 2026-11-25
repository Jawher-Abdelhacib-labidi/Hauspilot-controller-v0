# HausPilot Controller

The local brain of one HausPilot home: stable device identity, event processing, automation and
security logic, local API, SQLite storage and cloud sync. **Local-first**: security and
automation decisions are made here and never depend on the internet. Home Assistant integrates
devices; the controller decides.

This code was built from *HausPilot IoT Architecture & Controller Development Reference*
(23 Nov 2026), following its milestone order. Read **`docs/BUILD-NOTES.md`** first: it states
exactly what was verified, what was not, and which decisions this code takes by default.

## Status

| Milestone | Scope | State |
|---|---|---|
| M1 Foundation | starter flow, restart (T02), FK pragma, UTC timestamps, CI | built |
| M2 Device framework | contracts, adapter interface, simulator catalogue, Device and Event Managers | built, core tested |
| M3 Automation | rules (trigger / condition / action), history, offline | built, core tested |
| M4 Security | modes, sensor policies, siren, authorisation seam, restart recovery | built, core tested |
| M5 Cloud sync | outbox, retries, partial ACK, command expiry/replay, mock cloud | built, core tested; cloud contract still open (D5) |
| M6 Home Assistant | adapter, mapping, REST + WebSocket client | built; adapter logic tested against a fake HA; **never run against a real HA** |
| M7 Raspberry Pi | ARM64 image, healthcheck, restart policy | **not validated**: no hardware, Docker or ARM build was run |

Not built on purpose (open or "do not build first" in the PDF): MQTT adapter (D4), provisioning
and the real authentication scheme (D5, D6), local HTTPS (D6), OTA updates (D13), blinds (D9).

## Quick start

```bash
uv sync                                   # installs the locked dependencies
uv run alembic upgrade head               # creates ./data/controller.db
uv run uvicorn hauspilot_controller.main:app --port 8001 --reload
```

Swagger UI: <http://localhost:8001/docs>. The simulator routes exist only when
`ENVIRONMENT` is `development` (default) or `test`, and are **unauthenticated: never on a
customer network**.

```bash
# Demo 1 - a virtual door opens, the event is stored (and survives a restart)
curl -X POST localhost:8001/api/v1/simulator/doors/front-door -H 'content-type: application/json' -d '{"state":"open"}'
curl localhost:8001/api/v1/devices ; curl localhost:8001/api/v1/events

# Demo 2 - virtual motion turns on a virtual light (no cloud involved)
J='content-type: application/json'
curl -X POST localhost:8001/api/v1/simulator/devices -H "$J" -d '{"id":"hall_motion","kind":"motion_sensor"}'
curl -X POST localhost:8001/api/v1/simulator/devices -H "$J" -d '{"id":"hall_light","kind":"light"}'
curl -X PUT  localhost:8001/api/v1/automations/motion-light -H "$J" -d '{
  "trigger": {"device_id":"hall_motion","capability":"motion","value":"detected"},
  "actions": [{"device_id":"hall_light","capability":"power","action":"turn_on"}]}'
curl -X POST localhost:8001/api/v1/simulator/devices/hall_motion/actions -H "$J" -d '{"action":"trigger"}'
curl localhost:8001/api/v1/devices/hall_light            # power: on

# Demo 3 - armed intrusion sounds the virtual siren, locally
curl -X POST localhost:8001/api/v1/simulator/devices -H "$J" -d '{"id":"siren","kind":"siren"}'
curl -X POST localhost:8001/api/v1/security/arm -H "$J" -d '{"mode":"away"}'
curl -X POST localhost:8001/api/v1/simulator/doors/front-door -H "$J" -d '{"state":"open"}'
curl localhost:8001/api/v1/security/status ; curl localhost:8001/api/v1/devices/siren
```

Docker (Compose >= 2.24): `docker compose up --build`, then `curl localhost:8001/health/live`.
For the Pi: `docker buildx build --platform linux/arm64 .` (not yet tried, see BUILD-NOTES).

## Tests

```bash
uv run pytest -q          # everything; or: PYTHONPATH=src python -m unittest discover -s tests -t .
```

All tests are `unittest` classes, so they run under pytest *and* the standard library. Without
the web stack installed the framework tests skip themselves; with `uv sync` they all run:

| File | Level | Needs |
|---|---|---|
| `test_devices_events`, `test_security`, `test_automation`, `test_cloud_sync`, `test_home_assistant`, `test_runtime_demos` | unit / simulator / mock cloud / fake HA | standard library |
| `test_store` (in-memory class) | store contract | standard library |
| `test_store` (SqlAlchemy + Migration classes) | SQLite, ORM, Alembic | sqlalchemy, aiosqlite, alembic |
| `test_api` | Local API, auth, WebSocket | fastapi, httpx, pydantic-settings |
| `test_http_adapters` | cloud transport, HA client | httpx, websockets |

## Layout

```
src/hauspilot_controller/
  main.py, config.py, bootstrap.py   app wiring, typed settings, production wiring
  runtime.py                          composition root (no web framework, no ORM)
  domain/                             HausPilot logic; knows no vendor API and no framework
    devices/ events/ automations/ security/   Device Manager, Event Manager, engines
    contracts.py capabilities.py auth.py bus.py outbox.py errors.py
  integrations/                       adapters behind one interface (IF-8)
    simulator/  home_assistant/       (mqtt/ is not built: decision D4)
  persistence/                        ports.py (Store), memory.py, orm.py, sqlalchemy_store.py
  cloud/                              sync.py (engine), transport.py (port), httpx_transport.py
  api/                                FastAPI app, schemas, auth deps, routers
migrations/                           Alembic: 0001 initial ... 0005 cloud sync
docs/                                 BUILD-NOTES.md, CLOUD-CONTRACT-PROPOSAL.md
```

## API

| Method | Path | State |
|---|---|---|
| GET | `/health/live` | starter |
| GET | `/api/v1/devices`, `/api/v1/events` | starter, response extended (extra fields) |
| GET | `/api/v1/devices/{id}` | target (Handoff) |
| POST | `/api/v1/devices/{id}/commands` | target; `202` = accepted, **not** confirmed |
| GET | `/api/v1/security/status` | target |
| POST | `/api/v1/security/arm` `/disarm` | target; `403` is recorded as a security event (T12) |
| POST | `/api/v1/simulator/doors/{id}` | starter, dev only |
| PUT | `/api/v1/devices/{id}` | **added** (register / map a device, e.g. an HA entity) |
| GET/PUT/DELETE | `/api/v1/automations[/{id}]`, `/{id}/runs` | **added** |
| GET | `/api/v1/security/events` | **added** |
| POST | `/api/v1/simulator/devices`, `/{id}/actions`, `/{id}/faults` | **added**, dev only |
| WS | `/api/v1/ws` | **proposed** (D10): events, command updates, security changes |

## Configuration

`DATABASE_URL` and `CONTROLLER_ID` come from the starter; the rest are proposed names (see
`.env.example`): `ENVIRONMENT`, `AUTH_MODE`, `AUTH_STATIC_TOKENS`, `HA_BASE_URL`, `HA_TOKEN`,
`CLOUD_BASE_URL`, `CLOUD_CREDENTIAL`, `SQLITE_WAL`, timeouts and sync tuning. With no
`CLOUD_BASE_URL` the controller runs fully local and writes no outbox rows.

`ENVIRONMENT=production` refuses `AUTH_MODE=disabled` and does not mount the simulator.
`AUTH_MODE=static_tokens` is a **placeholder** for decision D6, not a finished scheme.
