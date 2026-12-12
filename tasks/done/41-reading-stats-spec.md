---
id: 41
title: Spec addendum — reading sessions, reading status and stats API
owner: claude:sonnet (coordinator t1b)
depends-on: —
spec: docs/specs/sync-protocol.md (new §24; supersedes the §13 "Reading history and stats" sketch)
branch: task/41-reading-stats-spec
---

# 41 — spec: reading sessions, status and stats

Eli, 2026-12-12: Sara wants good stats on her own reading (in the spirit of the
Fable app's stats: time read, books per year vs goal, streaks, top authors,
monthly/yearly wraps). "sara would just want the stats available via shpindex
api, she can take it from there." **API only**: no web UI or app stats screen.
No social features (clubs, comments, sharing) — out of scope.

## Defaults (coordinator; owner may flip)

1. **Reading sessions** (per user, like book states; never visible to
   teammates, never in `/v1/team/*`). Table `reading_sessions`: client UUID
   `id`, `user_id`, `book_id`, `device_id`, `client_started_at`,
   `duration_s`, `start_progression`, `end_progression`, `pages` (estimated
   page-equivalents turned, see 4), `created_at`. Insert-only push op
   `type: "session"`, idempotent by `id` (same id + different payload →
   rejected), no conflicts. Client times are fine: they are facts about the
   session, not ordering. Sessions on a purged book are deleted with it.
   Decide whether sessions appear in `/v1/sync/changes` (default: no — the
   client never needs them back; they are write-only from the app).
2. **Reading status** on `book_states`: `status` (`want` | `reading` |
   `finished` | `dnf` | null), `started_at`, `finished_at` (dates, client
   may backfill), `rating` (0.5–5 in 0.5 steps, nullable). Per-field merge via
   `field_meta` like `favorite`. Re-reads: default is a single current
   started/finished pair plus a `finished_count`-free design; note re-read
   history as future work unless cheap.
3. **Read API for Sara's own client** (scope `read`; `device`, `api`,
   `agent` tokens):
   - `GET /v1/sessions?from=&to=&book_id=&cursor=&limit=` — raw sessions,
     paged, so she can compute anything herself.
   - `GET /v1/stats?from=&to=&group=day|week|month|year&tz=` — per bucket:
     seconds read, sessions, pages, books started, books finished; plus
     totals, current and longest streak (a day with ≥ 1 session of ≥ 60 s,
     in `tz`), top authors and top tags by time read.
   - Book states with the new fields come through the existing endpoints.
4. **Pages:** EPUBs have no fixed pages. A page-equivalent is derived from
   book length × progression delta (define the length measure, e.g. Readium
   positions ≈ 1024 chars, or `book_text` char count). PDFs use real pages.
   Document that it won't match print editions.
5. **Goal** (e.g. books per year) lives in §23 preferences
   (`goals.books_per_year`); no server change. Stats may echo it if present.
6. **History** starts when clients send sessions; nothing is backfilled.
   `finished_at` can be set by hand or by an import (Goodreads CSV import is
   future work).
7. **Limits:** session `duration_s` 1..86400; progressions in [0,1];
   reject sessions more than 7 days in the future; stats range ≤ 5 years.

## Deliverables

- New §24 in sync-protocol.md: data model and migration sketch, push op,
  REST routes with request/response JSON, errors (rows in §15), limits,
  security (per-user only, tenant isolation, teammate invisibility), and a
  worked example of a month's `GET /v1/stats` response.
- Replace the §13 "Reading history and stats" row with a pointer to §24.
- Spec only, no code. The report lists the defaults and the split: server
  implementation (task 42), then shpindle recorder (shpindle task 0180).
