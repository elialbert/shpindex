---
id: 43
title: Per-user reading page (current, finished, approximate stats) in the web UI
owner: claude (coordinator t1b)
depends-on: 42
branch: task/43-user-reading-page
---

# 43 — Per-user reading page

## Why
Eli (2026-12-12): "a per-user page that shows those stats, approximately. what that user is currently reading, what they have read. link from the little initial circles as well as from the team page."

## Do
1. A web page per user (e.g. `/u/<user>` or whatever fits the existing web routes) showing:
   - **Currently reading:** books with reading status "reading" (§24), most recent session first, with cover/title/author and approximate progress.
   - **Read:** finished books, newest finish date first, with finish date and rating if set.
   - **Approximate stats:** time read and pages this week / month / year, current streak, books finished this year vs the yearly goal if set. Round for display ("about 4 h", "~120 pages"); no raw session list.
2. Link to it from the initial circles (user avatars) wherever they appear in the web UI, and from each member on the team page.
3. Reuse task 42's stats code; no new stats logic in templates.
4. Match the existing web UI style; works on a phone-width screen.

## Access (default, owner-may-flip)
- A user can view their own page and the pages of people they share a team with. Anyone else gets 404 (not 403), and no data from outside shared teams.
- Teammates see only books visible to them under the existing team rules plus the aggregate numbers; titles of books not shared with the viewer are not shown (count them as "N other books").
- Add a short §24 note to docs/specs/sync-protocol.md describing this visibility rule.

## Acceptance
- Tests: own page, teammate page, non-teammate gets 404, unshared titles hidden, empty state (no sessions yet), avatar and team-page links present.
- ruff + full pytest green.
- Screenshot check (desktop and phone width) described in the report.
