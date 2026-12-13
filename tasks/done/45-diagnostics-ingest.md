---
id: 45
title: Diagnostics ingest — perf + app logs from allow-listed accounts
owner: claude (coordinator t1b)
depends-on: []
branch: task/45-diagnostics-ingest
---

## Why
Eli (2026-12-12): "we control both sides of this app/backend. i'm not copy pasting
anything. just set up telemetry from only my account, to shpindex, with full
performance logging." Today he copies Settings → About → "Copy performance log"
/ "Copy Logs" and pastes them. The app should upload them instead. The coordinator
then reads them from prod.

## Scope (server)
- **Allow-list, off by default.** Add env `DIAGNOSTICS_USERS`, a comma-separated
  list of usernames. If it's empty or unset, the feature is off for everyone.
  Only listed users may upload. Expose a per-user boolean
  (`diagnostics_upload: true|false`) on an existing authenticated endpoint the
  app already calls at sign-in/sync (e.g. the me/capabilities response), so the
  app uploads only when the server says yes.
- **`POST /v1/diagnostics`** (authenticated; 403 if not allow-listed). JSON
  body: `{device_id, app_version, build, kind: "perf"|"log", batch_seq,
  lines: [{ts, text}]}`, gzip accepted.
  - Caps: ≤ 1 MiB decompressed (check the decompressed size, to block zip
    bombs), ≤ 5000 lines, ≤ 4 KiB per line (truncate).
  - Per-user rate limit (e.g. 60 requests/hour).
  - Idempotent on (user, device_id, kind, batch_seq).
- **Storage:** a new table + Alembic migration (user_id, device_id, kind,
  build, ts, text, received_at). Retention: prune rows older than 30 days on
  insert, or with a cheap periodic job. A per-user row cap is also fine.
- **Reading:** `GET /v1/diagnostics?kind=&since=&limit=` returns only the
  caller's own rows. Also add a script `scripts/diagnostics-dump.sh` that dumps
  recent rows for a username via `docker compose exec` + psql, so the
  coordinator can read prod with
  `COMPOSE_PROJECT_NAME=shpindex scripts/diagnostics-dump.sh eli --kind perf --since 1h`.
- Spec: add a short section to docs/specs/sync-protocol.md.

## Security-sensitive
This task handles uploads and tenant isolation. Tests must show:
- non-listed users get 403;
- no user can read another user's rows;
- the size, line and rate caps hold, including a gzip bomb;
- the idempotent replay works.

## Gates
`./factory.sh verify-booksync` green. The migration runs both up and down on dev.
