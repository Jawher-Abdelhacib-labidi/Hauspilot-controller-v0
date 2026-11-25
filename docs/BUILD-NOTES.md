# Build notes: read this first

How this code relates to *HausPilot IoT Architecture & Controller Development Reference*
(23 Nov 2026): what exists, what was verified, what is a default I chose, what is missing.
The PDF's rule applies here too: nothing planned is presented as implemented.

## 1. What this is

The controller from the PDF's section 5, built in the Handoff's milestone order (simulation
first). Source of truth for behaviour: PDF sections 3 to 7. The starter repository archive was
**not available**; only its description in the PDF. The starter's behaviour (four routes, the
door simulator, tables `devices` and `device_events`, migration `0001_initial`, settings,
Dockerfile, compose, one test flow) was recreated from that description. See section 6 to merge.

## 2. Verification status

The build sandbox had Python 3.12 and **no network and no third-party packages**: FastAPI,
SQLAlchemy, pydantic, Alembic, httpx, websockets, pytest, ruff, mypy and Docker were all
unavailable. The code is therefore split by what could be executed:

**Executed here: 108 tests pass** (standard library only, `unittest`):
Device Manager, Event Manager, simulator, Automation and Security Engines, Cloud Sync Engine
(against an in-process mock cloud), Home Assistant adapter and mapping (against a fake HA),
the Runtime with the three Handoff demos and restart (T02), and the in-memory store.
Scenarios covered: T02, T03, T04, T05, T06, T07, T08, T09, T10, T11, T12.

**Written but never executed here** (53 tests exist for them and skip until the stack is
installed): `persistence/orm.py`, `persistence/sqlalchemy_store.py`, `migrations/`, `config.py`,
`bootstrap.py`, `api/`, `cloud/httpx_transport.py`, `integrations/home_assistant/client.py`,
Dockerfile, compose.yaml, CI workflow. They received only syntax checks, a static check for
undefined names / unresolved imports / unused imports (clean), and manual review. That is
**not** evidence they run. Expect to fix small things on first contact.

**Never exercised at all**: a real Home Assistant, a real Zigbee radio, the Raspberry Pi,
an ARM64 build, `docker compose up`, the GitHub workflow, Alembic downgrades.

How the unexecuted layer is made cheap to verify: `tests/store_contract.py` is one set of
assertions run against both stores. It passes on the in-memory store here; running it on the
SQLAlchemy store (on a schema made by `alembic upgrade head`) checks the ORM, the repositories
and the migrations together. `test_store.py::MigrationTests` also checks that the models and
the migrations do not drift and that rows written by the starter are backfilled.

## 3. First run on your machine

1. `uv sync` (creates `uv.lock`; commit it).
2. `uv run pytest -q`. Expect **161 passed, 0 skipped**. If something fails, the file tells you
   where to look: `test_store.py` SqlAlchemy/Migration classes mean `persistence/` or
   `migrations/`; `test_api.py` means `api/` or `config.py`; `test_http_adapters.py` means
   `cloud/httpx_transport.py` or the HA client. The domain core already passes.
3. `uv run ruff check .` (only E4/E7/E9/F are selected; formatting is not enforced yet).
4. Run the README demo flows, then `docker compose up --build`, then
   `docker buildx build --platform linux/arm64 .`.
5. Before M6: point it at a real HA (`HA_BASE_URL`, `HA_TOKEN`), register one entity with
   `PUT /api/v1/devices/{id}` and watch `/api/v1/events`.

## 4. Choices the PDF left open (defaults chosen here; change freely)

* **A11, state ownership**: the Event Manager persists event + state + outbox row in one
  transaction; the Device Manager is the in-memory authority and supplies `evaluate()` and
  `apply_update()`. Evaluation happens under the store's write lock so ordering is safe.
* **Out-of-order events**: always stored, but only applied (and dispatched) if not older than
  the current state of that capability. **Snapshots** (`initial=True`, re-imported after a
  reconnect) are authoritative for "now" and applied if they change anything; unchanged
  snapshot values are not stored. **Availability reports always apply**. Without these two
  rules a device made unavailable by a link loss stayed offline when HA's old `last_updated`
  came back (found while writing the HA tests).
* **Command lifecycle (A7)**: states `received, validated, dispatched, accepted, confirmed`
  plus `rejected, failed, unconfirmed, expired`, stored in a new `commands` table (no foreign
  key, so rejected commands for unknown devices are recorded, test T09). `accepted` is never
  `confirmed` until a matching state event arrives. Deviation: if the cached state already
  equals the requested state when the adapter accepts, the command is confirmed immediately,
  because HA emits `state_changed` only on change and would otherwise report `unconfirmed`.
  A repeated `command_id` returns the existing record (idempotency).
* **Outbox**: rows are written only when a cloud is configured, for every device event and
  every security event. Which events the cloud really needs is open (D5).
* **Security (PDF 5.7 open questions)**: direct changes between armed modes are allowed;
  arming while triggered is refused (409); no entry/exit delays; a triggered alarm is restored
  and the siren re-sounded after a restart; the siren gets 2 attempts then a `siren_failed`
  event and degraded protection; default policies: `home`/`night` trigger on door open,
  `away`/`simple` also on motion. Policies are stored and validated but there is no API to edit
  them yet (`SecurityEngine.set_policies`).
* **Authorisation (D6)**: a seam only. `Principal` + permissions are checked by the Security
  Engine (so denials are recorded) and by the API. `AUTH_MODE=static_tokens` and the
  owner/member/viewer table are placeholders; `ENVIRONMENT=production` refuses `disabled`.
* **Devices**: the starter's `state` field stays as a summary of the primary capability; real
  state lives per capability in `device_states`. `GET /api/v1/devices` and `/events` gained
  fields. New devices start `unknown` until their first event. The legacy door route does not
  announce an initial state (so one POST still produces exactly one event).
* **Home Assistant mapping**: by entity domain and `device_class` (door/window/opening to
  `contact`; motion/occupancy to `motion`; temperature in C or F; light power + brightness %;
  switch; climate current/target; siren; camera). `unavailable` is `offline`, `unknown` is
  `unknown`, a removed entity is `offline`. Entities are mapped to devices explicitly
  (`PUT /api/v1/devices/{id}`); unmapped entities are ignored.
* **D14**: SQLite WAL is opt-in (`SQLITE_WAL`); delivered outbox rows are pruned after
  7 days; nothing else has retention (see section 7).
* **API additions beyond the Handoff table**: `PUT /devices/{id}`, automation CRUD and
  `/runs`, `/security/events`, generic simulator routes, WebSocket. All marked PROPOSED.

## 5. Structure differences from the PDF's tree

* `persistence/` holds **ports** (`ports.py`: Store and repositories) and two implementations
  (`memory.py`, `orm.py` + `sqlalchemy_store.py`). `database.py` and `models.py` are replaced
  by them. The domain, simulator, HA adapter logic, sync engine and `runtime.py` import neither
  FastAPI nor SQLAlchemy nor httpx. Same idea for `CloudTransport` and `HAClient`.
* `runtime.py` is the composition root (startup order from PDF 4.3). `main.py` is wiring only.
* Migrations are split per milestone (0001 to 0005) and `env.py` uses a synchronous SQLite
  connection, so `alembic upgrade head` also works from tests.
* Tests are `unittest` classes: they run under pytest (with your pytest-asyncio auto mode) and
  under `python -m unittest`, which is how the core was verified without pytest.
* `docs/02-TECHNOLOGY-STACK.md` from the starter is not included (it was not available).

## 6. Merging with your real starter

* `main.py`, `config.py`: replace (settings gained fields; `DATABASE_URL` and `CONTROLLER_ID`
  are unchanged). `database.py` and `models.py`: removed in favour of `persistence/`.
* `migrations/versions/0001_initial.py` is a recreation. If yours differs, keep yours with the
  same revision id `0001_initial`, and make sure it matches the schema in PDF 5.8; the
  backfill test in `test_store.py` will tell you if it does not.
* `tests/test_api.py`: yours (`test_door_event_persists`) may assert the exact legacy JSON of
  `/devices` or `/events`; both responses now carry extra fields (`name`, `capabilities`,
  `availability`, `capability`, `value`, ...). The legacy fields and the door route contract
  are unchanged.
* Compose and Dockerfile follow the starter's description (port 8001 to 8000, volume
  `controller_data`, migrations before Uvicorn) and add a healthcheck and a restart policy.

## 7. Known gaps and limits

Not built: MQTT adapter (D4), provisioning, real authentication, local HTTPS (D6), OTA (D13),
the `controllers` table (D0), blinds and estimated positions (D9), a readiness endpoint,
backup/restore, entry/exit delays, a policy-editing API, per-zone sensors, M7 hardware
validation, a real cloud (the contract is a proposal: `docs/CLOUD-CONTRACT-PROPOSAL.md`).

Limits you should know:

* Events are dispatched inline, in order. A slow adapter call (bounded by the dispatch timeout,
  5 s) delays the next event; with HA the WebSocket is not read meanwhile.
* Automation loops across several rules are not detected (only a rule commanding its own
  trigger is refused, plus per-rule cooldown).
* Nothing is pruned except delivered outbox rows: `device_events`, `commands`,
  `security_events`, `automation_runs` and a long-pending outbox grow without bound (D14).
* One process, one SQLite writer (an in-process lock). Do not run two controller processes on
  one database file.
* Controller and HA clocks are compared for ordering; large skew can drop the first events
  after a reconnect.
* The simulator keeps virtual device state in memory and rebuilds it from the registry after a
  restart; it is for development and tests only.
* The container runs as root; harden before a customer deployment.

## 8. Open decisions D1 to D14 as treated by this code

| ID | Treatment |
|---|---|
| D1 HA install method | independent: only `HA_BASE_URL` and `HA_TOKEN` |
| D2, D3 devices, radios | generic kinds only; nothing radio-specific |
| D4 MQTT | not built; Mosquitto only sketched (commented) in compose |
| D5 cloud contract | proposal doc + mock cloud; outbound only |
| D6 auth, HTTPS, secrets | seam + placeholder; no HTTPS; secrets via env only |
| D7 offline functions | baseline from PDF 3.6 is tested (security, siren, automation, persistence) |
| D8 hardware | nothing assumed beyond ARM64-capable images |
| D9 measured vs estimated | not modelled |
| D10 live updates | WebSocket proposed and implemented, schema `v: 1` |
| D11 sync worker | in-process task |
| D12 contracts | implemented as proposals (`domain/contracts.py`) |
| D13 OTA | not built |
| D14 SQLite ops | WAL opt-in, partial retention |
