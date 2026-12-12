---
id: 42
title: Implement reading sessions, reading status and stats API (§24)
owner: unassigned (coordinator plans)
depends-on: 41 (spec merged)
spec: docs/specs/sync-protocol.md §24
branch: task/42-reading-stats
---

# 42 — reading sessions, status and stats (server)

Implement §24 as specified by task 41: `reading_sessions` table + `session`
push op, the new `book_states` fields (`status`, `started_at`,
`finished_at`, `rating`) through push, pull and REST, `GET /v1/sessions` and
`GET /v1/stats`.

Context: API-only consumer is Sara's own stats client (Eli, 2026-12-12). No UI.

## Acceptance

- Alembic migration (additive; downgrade drops the new table/columns).
- Tests: session idempotency (replay, same id different payload), validation
  limits, purge removes sessions, teammates can never read another user's
  sessions or stats, tenant isolation, status field merge/conflict rules,
  stats bucketing across a timezone boundary and DST, streak calculation
  (current and longest), top authors/tags, empty ranges.
- Docs: a short `docs/stats-api.md` with curl examples using an `api` token,
  aimed at someone building their own client.
- `./factory.sh verify-booksync` green.
