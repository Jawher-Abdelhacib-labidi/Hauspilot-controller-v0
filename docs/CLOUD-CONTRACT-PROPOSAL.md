# Cloud contract: PROPOSED, not agreed (decision D5)

This is the contract `cloud/sync.py` and `cloud/httpx_transport.py` assume. Nothing here has
been agreed with the cloud team; change the code, not the team, if they decide differently.
All calls are controller-initiated HTTPS (IF-5). The cloud never connects in.

Headers: `Authorization: Bearer <controller credential>` (mechanism open, D5/D6),
`X-Controller-Id: <controller_id>`.

## `POST /v1/events/batch`

```json
{ "schema_version": 1, "controller_id": "c-123", "batch_id": "uuid", "sent_at": "2026-11-23T12:00:00Z",
  "events": [ { "event_id": "uuid", "stream": "device_events | security_events", "payload": { } } ] }
```

`device_events` payloads are the normalised event: `event_id, schema_version, device_id,
capability, value, source, timestamp (UTC, ISO 8601 "Z"), availability`. `security_events`
payloads: `event_id, schema_version, type, mode, device_id, source_event_id, actor, detail,
timestamp`.

Answer `200`:

```json
{ "accepted": ["event_id", "..."], "rejected": [ { "event_id": "...", "reason": "..." } ] }
```

* The cloud must store each `event_id` once (idempotent): the controller delivers at least
  once, so retries produce exactly-once *effects*.
* A **partial ACK** is allowed: ids in neither list stay pending and are retried with backoff.
* `rejected` ids are permanent failures and are never retried.
* Any other status (or a network error) retries the whole batch with exponential backoff.

## `GET /v1/commands/pending`

```json
{ "commands": [ { "command_id": "uuid", "device_id": "front_door_light", "capability": "power",
                   "action": "turn_on", "value": null, "expires_at": "2026-11-23T12:01:00Z" } ] }
```

`expires_at` is **required**; commands without it are ignored. Expired commands are recorded as
`expired` and not executed. A repeated `command_id` is a no-op (replay protection).

## `POST /v1/commands/{command_id}/result`

`{ "status": "accepted | confirmed | rejected | failed | unconfirmed | expired", "detail": "..." }`
(best effort; the command lifecycle is `received, validated, dispatched, accepted, confirmed`
plus `rejected, failed, unconfirmed, expired`).

## Still to agree

Controller / property / device id formats, activation and credential provisioning, replay
protection beyond `command_id`, schema versioning policy, which events the cloud needs (today:
every device event and every security event).
