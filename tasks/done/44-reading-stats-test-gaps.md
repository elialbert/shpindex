---
id: 44
title: Test-gap follow-up for reading sessions/stats (PR #49 triage)
owner: claude (coordinator t1b)
depends-on: 42 (merged)
spec: docs/specs/sync-protocol.md §24
branch: task/44-reading-stats-test-gaps
---

# 44 — reading sessions/stats test gaps

Follow-up from Codex's review of PR #49 (finding 8, left after the review-round cap).
Add tests (fix any real bug a test reveals) for:
- Purge deleting former members' retained sessions; clearing all four state fields on team leave; post-lock auth revocation on leave erasure.
- Replay after `applied_ops` pruning; canonical numeric hash vectors; preserving the first `book_id` when the same hash resolves to another book.
- Stored page estimate never recomputed after reindexing; stored null pages after the index becomes ready.
- Status independence from sessions/progression; rereads replacing dates; reversed date pairs; atomic rollback of mixed metadata/state PATCH; conflicts and clearing across all four fields.
- Overlapping sessions; NFKC/casefold ranking and duplicate normalized names within a book; multi-author full credit; invalid/deleted goal preferences.
