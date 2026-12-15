---
id: 0048
title: Record who added each book and expose it in the sync feed
owner: claude (coordinator t1d)
depends-on: none
branch: task/0048-book-added-by
---

# 0048 Book "added by" in the feed

## Why (Eli, 2026-12-14: "yeah file it")
The new shpindle update center (vreader 0219) wants entries like "Eli added *The Witch*". Today
the own-feed book records carry no adder, so the app can only say "New book in the shared
library".

## Work
1. Record the adding user on a book when it is created (upload/import path; `uploads.user_id`
   already exists, so check whether it can be linked to the book it produced). Nullable column
   (e.g. `books.added_by_user_id`) with an Alembic migration; backfill from uploads where the link
   is unambiguous, else leave null.
2. Include it in book records in `/v1/sync/changes` (and anywhere else book records are
   serialized, e.g. the library list) as `added_by: {user_id, username}` or null. It's additive and
   optional, so old clients ignore it. Update `docs/specs/sync-protocol.md`.
3. Tenant isolation: only expose usernames of users in the same tenant (they already are, via the
   team roster); test it.

## Done when
- Migration plus backfill tested; feed/serialization tests; spec updated; existing tests green.
- After merge the coordinator updates prod (CLAUDE.md prod step).
