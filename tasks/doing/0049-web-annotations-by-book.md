---
id: 0049
title: Web annotations/positions pages organised by book, cleaner and easier to browse
owner: claude-sonnet (coordinator t1d)
depends-on: none
branch: task/0049-web-annotations-by-book
---

# 0049 Web annotations (and similar pages) separated by book

Eli (2026-12-15): "the /web/annotations page (and other similar) should
separate by book and be cleaner / easier to sort thru."

## Today

- `/web/annotations` (`src/booksync/web/routes.py` `annotations_page`,
  `templates/annotations.html`) fetches 100 annotations flat, across all books,
  then groups each page by book. One book's annotations get split across pages,
  the same book heading can repeat on page 2, and there's no overview of
  which books have annotations. Every annotation renders in full, so a long
  book makes a very long wall.
- `/web/positions` (`templates/positions.html`) lists every book with a
  position as an h2 + table, with no summary or sorting.

## Deliverables

1. **`/web/annotations` becomes a per-book index by default.** No `book`
   param: a compact table/list of books that have (non-deleted, visible)
   annotations: title (links to the book's annotations), author, per-kind
   counts (highlight/note/bookmark/ink), total, last annotated (relative
   time). Sortable with plain links (`sort=recent` default = last annotated
   desc, `title`, `count`), `aria-current` on the active one, `kind` filter
   still works (only books with that kind, counts narrowed). One aggregate
   query (GROUP BY book), not N+1. Respect tenant/team visibility exactly as
   now.
2. **`/web/annotations?book=<id>`**: that book's annotations only, in reading
   order (total progression, then locator) grouped by chapter, reusing the
   book page's rendering/macros, with kind filter + counts and a "← all
   books" link. Pagination (if kept) must never split a book confusingly;
   a book with a few hundred annotations may render in one page.
3. **`/web/positions`**: same treatment: one compact table, one row per
   book (title, current progress %, current device, last update, number of
   devices), sortable (recent default, title, progress), with per-device
   detail behind a `<details>` per row or on the book page. No N+1 if cheap.
4. **Cleaner look**: tighter spacing, muted metadata, collapsible
   (`<details>`) per-chapter or per-book sections where it helps. Plain
   HTML/CSS, no JS, works at phone width, matches existing CSS.
5. Check other list-style web pages (e.g. `/web/u/{id}`) for the same
   flat-wall problem; apply the same pattern only if it's cheap and in
   files already touched, otherwise note it in the report.

## Tests

- Index: one row per book, correct per-kind counts, deleted annotations
  excluded, teammate visibility unchanged, each sort order, bad sort falls
  back safely, `kind` filter narrows books and counts.
- Per-book view: only that book, reading order, kind filter, unknown /
  invisible book id → 404 (or empty), not another tenant's data.
- Positions: one row per book, sort orders, empty state.
- Existing delete-annotation flow still redirects sensibly (back to the
  book's view if it came from there).
