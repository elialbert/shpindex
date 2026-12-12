# Reading stats API

Read-only endpoints for building your own stats client. The contract is
[spec §24](specs/sync-protocol.md#24-reading-sessions-reading-status-and-stats).
Everything is per user: you only ever see your own sessions and stats.

The examples use an `api` token (scope `read`). `device` and `agent` tokens can
read these endpoints too. Writing sessions needs a `write` token, normally a
reader app's device token (see [the spec](specs/sync-protocol.md)).

```sh
export BOOKSYNC=https://books.example.com   # your server
export TOKEN=bks_...                        # an api token
```

## Raw sessions: `GET /v1/sessions`

```sh
curl -s -H "Authorization: Bearer $TOKEN" \
  "$BOOKSYNC/v1/sessions?from=2026-12-01T00:00:00Z&limit=100"
```

Parameters: `from` (inclusive) and `to` (exclusive) as RFC 3339 instants,
`book_id`, `limit` (1–500, default 100) and `page_token`. Sessions come oldest
first. While `next_page_token` is not `null`, pass it back unchanged:

```sh
curl -s -H "Authorization: Bearer $TOKEN" \
  "$BOOKSYNC/v1/sessions?limit=100&page_token=$NEXT"
```

Each session has `id`, `book_id`, `device_id`, `client_started_at`,
`duration_s`, `start_progression`, `end_progression`, `pages` (`null` if
unknown) and `created_at`.

## Aggregates: `GET /v1/stats`

```sh
curl -s -H "Authorization: Bearer $TOKEN" \
  "$BOOKSYNC/v1/stats?from=2026-11-01&to=2026-11-30&group=week&tz=America/Los_Angeles"
```

- `from` and `to` are required calendar dates, both inclusive, read in `tz`
  (an IANA name, default `UTC`; offsets like `+02:00` are refused). At most
  1827 days, otherwise `422` with code `range_too_large`.
- `group` is `day` (default), `week` (ISO, Monday first), `month` or `year`.
- A session belongs to the local date its `client_started_at` falls on in `tz`.

The response has `buckets` (one per period, empty ones included, each with
`seconds`, `sessions`, `pages`, `books_started`, `books_finished`), `totals`
(the same plus `active_days` and `books_read`), `streaks` (`current` and
`longest`, measured at `as_of`, the date today in `tz`, over all your
sessions whatever the range), `top_authors`, `top_tags` (up to 10 each) and
`goals.books_per_year`.

Yearly books finished against your goal:

```sh
curl -s -H "Authorization: Bearer $TOKEN" \
  "$BOOKSYNC/v1/stats?from=2026-01-01&to=2026-12-31&group=year" \
  | jq '{finished: .totals.books_finished, goal: .goals.books_per_year}'
```

## Reading status of a book

`GET /v1/books/{id}` includes `status` (`want`, `reading`, `finished`, `dnf` or
`null`), `started_at` and `finished_at` (`YYYY-MM-DD` or `null`) and `rating`
(0.5–5 in half steps, or `null`). A `write` token sets them with
`PATCH /v1/books/{id}`; `null` clears a field.

```sh
curl -s -X PATCH -H "Authorization: Bearer $WRITE_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"status":"finished","finished_at":"2026-12-10","rating":4.5}' \
  "$BOOKSYNC/v1/books/$BOOK_ID"
```

Errors are `422 validation_failed`, with `errors[].path` naming the field.
