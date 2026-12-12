"""Test gaps in reading sessions, status and stats (§24; task 44)."""

import hashlib
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Event
from uuid import UUID

import pytest
from sqlalchemy import delete, select, text, update
from sqlalchemy.orm import Session
from test_book_state_fields import detail, send, state_op
from test_reading_sessions import count, list_sessions, result_of, session_op
from test_reading_sessions import readers as sessions_readers
from test_stats import fixed_clock, seed, set_book, stats  # noqa: F401
from test_sync import pull, push, upload
from test_tenants import tenants as tenant_fixture

from booksync.models import (
    AppliedOp,
    BookFile,
    BookState,
    ReadingSession,
    Tenant,
    Token,
    User,
    UserPref,
)
from booksync.sync import sessions as sync_sessions
from booksync.sync.prune import prune
from booksync.sync.revisions import lock_sync_state, locked_tenant_id

readers = sessions_readers
tenants = tenant_fixture
FOUR = {
    "status": "finished",
    "started_at": "2026-11-01",
    "finished_at": "2026-12-01",
    "rating": 4.5,
}


def leave(db_engine, tenants, who):
    from booksync.tenants import remove_member

    with Session(db_engine) as s:
        remove_member(s, s.get(Tenant, tenants.alpha), who.user_id)
        s.commit()


def make_ready(db_engine, book, characters):
    """Mark the epub indexed with `characters` characters of text."""
    sha = book["file"]["sha256"]
    with Session(db_engine) as s:
        s.execute(
            text(
                "UPDATE book_files SET index_state = 'ready' "
                "WHERE blob_sha256 = :sha AND role = 'epub'"
            ),
            {"sha": sha},
        )
        s.execute(text("DELETE FROM book_text WHERE blob_sha256 = :sha"), {"sha": sha})
        s.execute(
            text(
                "INSERT INTO book_text "
                "(blob_sha256, seq, spine_index, href, char_start, text) "
                "VALUES (:sha, 0, 0, 'c.xhtml', 0, :text)"
            ),
            {"sha": sha, "text": "x" * characters},
        )
        s.commit()


# --- Purge and team leave -------------------------------------------------


def test_purge_deletes_former_members_retained_sessions(
    client, db_engine, tenants, epub_factory
):
    a0, a1 = tenants.a0, tenants.a1
    book = upload(client, a1, epub_factory)
    for user in (a0, a1):
        assert result_of(push(client, user, session_op(book)))["status"] == "applied"
    leave(db_engine, tenants, a0)
    # The former member keeps the session until the book is purged.
    assert len(list_sessions(client, a0, book_id=book["id"]).json()["sessions"]) == 1
    response = client.delete(f"/v1/books/{book['id']}?purge=true", headers=a1.headers)
    assert response.status_code == 204, response.text
    assert count(db_engine) == 0
    assert list_sessions(client, a0).json()["sessions"] == []
    assert stats(client, a0)["totals"]["sessions"] == 0


def test_team_leave_clears_all_four_state_fields(
    client, db_engine, tenants, epub_factory
):
    a0 = tenants.a0
    book = upload(client, a0, epub_factory)
    assert send(client, a0, book, {"favorite": True, **FOUR})["status"] == "applied"
    push(client, a0, session_op(book))
    leave(db_engine, tenants, a0)
    with Session(db_engine) as s:
        row = s.get(BookState, (a0.user_id, UUID(book["id"])))
        assert row.deleted_at is not None
        assert row.favorite is None
        assert row.status is None and row.rating is None
        assert row.started_at is None and row.finished_at is None
        assert row.field_meta == {}
    # The tombstone is what the feed carries, and the session stays.
    changes = [c for c in pull(client, a0)["changes"] if c["type"] == "book_state"]
    assert len(changes) == 1
    assert changes[0]["id"] == book["id"]
    assert changes[0]["deleted"] is True
    assert changes[0]["data"] == {"book_id": book["id"]}
    assert count(db_engine, a0.user_id) == 1


@pytest.mark.parametrize("kind", ["session", "state"])
@pytest.mark.parametrize("condition", ["token_revoked", "disabled"])
def test_push_rechecks_auth_after_lock(
    client, db_engine, readers, epub_factory, monkeypatch, kind, condition
):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    op = session_op(book) if kind == "session" else state_op(book, FOUR)
    waiting = Event()

    def observed_lock(session, user_id):
        waiting.set()
        return locked_tenant_id(session, user_id)

    monkeypatch.setattr("booksync.sync.push.locked_tenant_id", observed_lock)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with Session(db_engine) as blocker:
            lock_sync_state(blocker)
            future = pool.submit(push, client, reader, op)
            assert waiting.wait(5)
            with Session(db_engine) as revoker:
                if condition == "token_revoked":
                    revoker.get(Token, reader.token_id).revoked_at = datetime.now(UTC)
                else:
                    revoker.get(User, reader.user_id).disabled_at = datetime.now(UTC)
                revoker.commit()
            blocker.commit()
        response = future.result(timeout=5)
    assert response.status_code == 401, response.text
    assert count(db_engine) == 0
    with Session(db_engine) as s:
        assert s.get(BookState, (reader.user_id, UUID(book["id"]))) is None
        assert s.scalars(select(AppliedOp)).all() == []


# --- Idempotency ------------------------------------------------------------


def test_replay_after_applied_ops_pruning(client, db_engine, readers, epub_factory):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    op = session_op(book)
    assert result_of(push(client, reader, op))["status"] == "applied"
    with Session(db_engine) as s:
        prune(s, client.app.state.settings, now=datetime.now(UTC) + timedelta(days=31))
        s.commit()
        assert s.scalars(select(AppliedOp)).all() == []
    # The op_id is forgotten; the session row still guards the id.
    assert result_of(push(client, reader, op))["status"] == "applied"
    assert count(db_engine) == 1
    changed = session_op(book, sid=op["id"], duration_s=1261)
    result = result_of(push(client, reader, changed))
    assert result["status"] == "rejected"
    assert result["error"]["code"] == "session_id_reused"
    assert count(db_engine) == 1


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, "0"),
        (-0.0, "0"),
        (1, "1"),
        (1.0, "1"),
        (0.5, "0.5"),
        (0.42, "0.42"),
        (0.1 + 0.2, "0.30000000000000004"),
        (1e-6, "0.000001"),
        (1e-7, "1e-7"),
        (1.5e-7, "1.5e-7"),
        (123456789012345680000.0, "123456789012345680000"),
        (1e21, "1e+21"),
        (1.5e300, "1.5e+300"),
        (5e-324, "5e-324"),
        (10000, "10000"),
        (12.345, "12.345"),
    ],
)
def test_canonical_number_vectors(value, expected):
    assert sync_sessions.canonical_number(value) == expected


def test_session_hash_is_sha256_of_rfc8785_object():
    clean = {
        "client_started_at": datetime(2026, 12, 12, 15, 15, tzinfo=UTC),
        "duration_s": 1260,
        "start_progression": 1.0,
        "end_progression": 0.468,
    }
    sha = "ab" * 32
    expected = (
        '{"book_sha256":"' + sha + '","client_started_at":"2026-12-12T15:15:00Z",'
        '"duration_s":1260,"end_progression":0.468,"start_progression":1}'
    )
    assert (
        sync_sessions.session_hash(sha, clean)
        == hashlib.sha256(expected.encode()).digest()
    )
    # `pages` sorts between `end_progression` and `start_progression`.
    with_pages = {**clean, "pages": 3.0}
    ordered = (
        '{"book_sha256":"' + sha + '","client_started_at":"2026-12-12T15:15:00Z",'
        '"duration_s":1260,"end_progression":0.468,"pages":3,'
        '"start_progression":1}'
    )
    assert (
        sync_sessions.session_hash(sha, with_pages)
        == hashlib.sha256(ordered.encode()).digest()
    )


def test_numeric_spellings_hash_the_same_through_the_api(
    client, db_engine, readers, epub_factory
):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    op = session_op(book, start_progression=1, end_progression=1.0, pages=3)
    assert result_of(push(client, reader, op))["status"] == "applied"
    # 1 vs 1.0 and 3 vs 3.0 are one number in canonical JSON.
    again = session_op(
        book, sid=op["id"], start_progression=1.0, end_progression=1, pages=3.0
    )
    assert result_of(push(client, reader, again))["status"] == "applied"
    assert count(db_engine) == 1


def test_first_book_id_is_preserved_when_hash_resolves_elsewhere(
    client, db_engine, readers, epub_factory
):
    reader = readers[0]
    first = upload(client, reader, epub_factory, "First")
    second = upload(client, reader, epub_factory, "Second")
    op = session_op(first)
    assert result_of(push(client, reader, op))["status"] == "applied"
    # The epub (same sha256) now belongs to another book, as after a rebuild.
    with Session(db_engine) as s:
        s.execute(delete(BookFile).where(BookFile.book_id == UUID(second["id"])))
        s.execute(
            update(BookFile)
            .where(BookFile.book_id == UUID(first["id"]))
            .values(book_id=UUID(second["id"]))
        )
        s.commit()
    again = session_op(first, sid=op["id"], by_sha=True)
    result = result_of(push(client, reader, again))
    assert result["status"] == "applied"
    assert result["book_id"] == first["id"]
    with Session(db_engine) as s:
        assert str(s.scalars(select(ReadingSession.book_id)).one()) == first["id"]
    assert count(db_engine) == 1


# --- Pages ------------------------------------------------------------------


def test_stored_estimate_never_changes_after_reindex(
    client, db_engine, readers, epub_factory
):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    make_ready(db_engine, book, 20480)
    op = session_op(book, start_progression=0.1, end_progression=0.2)
    assert result_of(push(client, reader, op))["status"] == "applied"
    assert list_sessions(client, reader).json()["sessions"][0]["pages"] == 2.0
    make_ready(db_engine, book, 204800)  # reindexed: ten times the text
    assert result_of(push(client, reader, op))["status"] == "applied"
    again = session_op(book, sid=op["id"], by_sha=True, start_progression=0.1)
    again["fields"] = {**op["fields"]}
    assert result_of(push(client, reader, again))["status"] == "applied"
    assert list_sessions(client, reader).json()["sessions"][0]["pages"] == 2.0
    # A new session now uses the new length.
    fresh = session_op(book, start_progression=0.1, end_progression=0.2)
    assert result_of(push(client, reader, fresh))["status"] == "applied"
    with Session(db_engine) as s:
        assert s.get(ReadingSession, (reader.user_id, UUID(fresh["id"]))).pages == 20.0
        assert s.get(ReadingSession, (reader.user_id, UUID(op["id"]))).pages == 2.0


def test_stored_null_pages_stay_null_after_index_ready(
    client, db_engine, readers, epub_factory
):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    with Session(db_engine) as s:
        s.execute(text("UPDATE book_files SET index_state = 'pending'"))
        s.commit()
    op = session_op(book, start_progression=0.1, end_progression=0.2)
    assert result_of(push(client, reader, op))["status"] == "applied"
    seed(db_engine, reader, book, "2026-12-12T10:00:00Z", seconds=600, pages=None)
    make_ready(db_engine, book, 20480)
    again = session_op(book, sid=op["id"], start_progression=0.1, end_progression=0.2)
    again["fields"] = {**op["fields"]}
    assert result_of(push(client, reader, again))["status"] == "applied"
    assert [s["pages"] for s in list_sessions(client, reader).json()["sessions"]] == [
        None,
        None,
    ]
    assert stats(client, reader)["totals"]["pages"] == 0.0
    # Only a session recorded after the index is ready is estimated.
    fresh = session_op(book, start_progression=0.1, end_progression=0.2)
    assert result_of(push(client, reader, fresh))["status"] == "applied"
    with Session(db_engine) as s:
        assert s.get(ReadingSession, (reader.user_id, UUID(op["id"]))).pages is None
        assert s.get(ReadingSession, (reader.user_id, UUID(fresh["id"]))).pages == 2.0


# --- Status -----------------------------------------------------------------


def test_status_is_independent_of_sessions_and_progression(
    client, db_engine, readers, epub_factory
):
    from test_sync import operation

    reader = readers[0]
    book = upload(client, reader, epub_factory)
    pos = push(client, reader, operation(book, progress=1.0))
    assert result_of(pos)["status"] == "applied"
    for _ in range(2):
        push(client, reader, session_op(book, start_progression=0, end_progression=1))
    body = detail(client, reader, book)
    assert (body["status"], body["started_at"], body["finished_at"]) == (
        None,
        None,
        None,
    )
    assert body["rating"] is None
    assert body["position"]["locator"]["locations"]["totalProgression"] == 1.0
    # Setting a status leaves sessions and progression alone, and vice versa.
    assert send(client, reader, book, {"status": "reading"})["status"] == "applied"
    push(client, reader, session_op(book, start_progression=0, end_progression=1))
    body = detail(client, reader, book)
    assert body["status"] == "reading"
    assert body["started_at"] is None and body["finished_at"] is None
    assert body["position"]["locator"]["locations"]["totalProgression"] == 1.0
    assert count(db_engine) == 3
    assert stats(client, reader)["totals"]["books_started"] == 0


def test_reread_replaces_dates_and_reversed_pairs_are_accepted(
    client, readers, epub_factory
):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    first = send(client, reader, book, FOUR)
    assert first["status"] == "applied"
    path = f"/v1/books/{book['id']}"
    reread = client.patch(
        path,
        headers=reader.headers,
        json={"status": "reading", "started_at": "2026-12-10", "finished_at": None},
    )
    assert reread.status_code == 200, reread.text
    body = reread.json()
    assert (body["status"], body["started_at"], body["finished_at"]) == (
        "reading",
        "2026-12-10",
        None,
    )
    assert body["rating"] == 4.5  # untouched keys stay
    # The finish date may precede the start date: no ordering check.
    reversed_pair = client.patch(
        path,
        headers=reader.headers,
        json={
            "status": "finished",
            "started_at": "2026-12-10",
            "finished_at": "2026-01-01",
        },
    )
    assert reversed_pair.status_code == 200, reversed_pair.text
    assert reversed_pair.json()["finished_at"] == "2026-01-01"
    assert detail(client, reader, book)["started_at"] == "2026-12-10"
    again = send(
        client,
        reader,
        book,
        {"started_at": "2026-12-11", "finished_at": "2026-12-09"},
        base=pull(client, reader)["head_rev"],
    )
    assert again["status"] == "applied"
    body = detail(client, reader, book)
    assert (body["started_at"], body["finished_at"]) == ("2026-12-11", "2026-12-09")


def test_mixed_patch_is_atomic(client, db_engine, readers, epub_factory, monkeypatch):
    from booksync.errors import ApiError
    from booksync.library import edits

    reader = readers[0]
    book = upload(client, reader, epub_factory, "Original")
    path = f"/v1/books/{book['id']}"
    before = detail(client, reader, book)
    # Invalid state value: nothing is written, metadata included.
    response = client.patch(
        path, headers=reader.headers, json={"title": "Changed", "rating": 9}
    )
    assert response.status_code == 422
    # A failure after the metadata write rolls the metadata back too.
    real = edits.rest_write

    def failing(*args, **kwargs):
        if kwargs.get("type") == "book_state":
            raise ApiError(409, "conflict", "Conflict", "Forced failure")
        return real(*args, **kwargs)

    monkeypatch.setattr(edits, "rest_write", failing)
    response = client.patch(
        path,
        headers=reader.headers,
        json={"title": "Changed", "status": "reading", "rating": 3},
    )
    assert response.status_code == 409, response.text
    monkeypatch.setattr(edits, "rest_write", real)
    after = detail(client, reader, book)
    assert after["title"] == before["title"] == "Original"
    assert after["rev"] == before["rev"]
    assert after["status"] is None and after["rating"] is None
    with Session(db_engine) as s:
        assert s.get(BookState, (reader.user_id, UUID(book["id"]))) is None
    # Without the failure the same body applies as a whole.
    response = client.patch(
        path,
        headers=reader.headers,
        json={"title": "Changed", "status": "reading", "rating": 3},
    )
    assert response.status_code == 200, response.text
    assert (response.json()["title"], response.json()["status"]) == (
        "Changed",
        "reading",
    )


@pytest.mark.parametrize(
    ("field", "first", "second"),
    [
        ("status", "reading", "finished"),
        ("started_at", "2026-11-01", "2026-11-02"),
        ("finished_at", "2026-12-01", "2026-12-02"),
        ("rating", 4, 2.5),
    ],
)
def test_each_field_conflicts_and_clears(
    client, db_engine, readers, epub_factory, field, first, second
):
    phone, tablet = readers[:2]
    book = upload(client, phone, epub_factory)
    assert send(client, phone, book, {field: first})["status"] == "applied"
    stale = send(client, tablet, book, {field: second})
    assert stale["status"] == "conflict"
    assert detail(client, tablet, book)[field] == first
    # A write based on the current revision wins and may clear the field.
    head = pull(client, tablet)["head_rev"]
    assert send(client, tablet, book, {field: second}, base=head)["status"] == (
        "applied"
    )
    assert detail(client, phone, book)[field] == second
    head = pull(client, phone)["head_rev"]
    assert send(client, phone, book, {field: None}, base=head)["status"] == "applied"
    assert detail(client, tablet, book)[field] is None
    with Session(db_engine) as s:
        row = s.get(BookState, (phone.user_id, UUID(book["id"])))
        assert getattr(row, field) is None
        assert row.field_meta[field]["device"] == str(phone.device_id)
        assert row.deleted_at is None
    # The change feed carries the cleared value as an explicit null.
    data = [c for c in pull(client, phone)["changes"] if c["type"] == "book_state"][-1][
        "data"
    ]
    assert data[field] is None


# --- Stats ------------------------------------------------------------------


def test_overlapping_sessions_all_count(client, db_engine, readers, epub_factory):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    seed(db_engine, reader, book, "2026-12-05T10:00:00Z", seconds=1800)
    seed(db_engine, reader, book, "2026-12-05T10:10:00Z", seconds=1800)
    seed(db_engine, reader, book, "2026-12-05T10:10:00Z", seconds=60)
    body = stats(client, reader, **{"from": "2026-12-05", "to": "2026-12-05"})
    assert body["totals"]["seconds"] == 3660
    assert body["totals"]["sessions"] == 3
    assert body["totals"]["active_days"] == 1
    assert body["totals"]["books_read"] == 1
    assert body["streaks"]["longest"]["days"] == 1


def test_ranking_uses_nfkc_casefold_and_lowest_spelling(
    client, db_engine, readers, epub_factory
):
    reader = readers[0]
    books = [upload(client, reader, epub_factory, f"B{i}") for i in range(3)]
    set_book(
        db_engine,
        books[0],
        authors=[{"name": "ANN LEE", "role": "aut"}],
        tags=["Ｓｃｉ-Fi"],
    )
    set_book(
        db_engine,
        books[1],
        authors=[{"name": "ａnn lee", "role": None}],
        tags=["sci-fi"],
    )
    # Duplicate normalised names inside one book are credited once.
    set_book(
        db_engine,
        books[2],
        authors=[
            {"name": "Ann Lee", "role": "aut"},
            {"name": "ANN LEE", "role": "aut"},
            {"name": "ﬃ", "role": "aut"},
            {"name": "ffi", "role": "aut"},
        ],
        tags=["SCI-FI", "sci-fi", "ſci-fi"],
    )
    for index, book in enumerate(books):
        seed(db_engine, reader, book, "2026-12-03T10:00:00Z", seconds=100 * (index + 1))
    body = stats(client, reader)
    assert body["top_authors"][0] == {"name": "ANN LEE", "seconds": 600, "books": 3}
    assert body["top_tags"] == [{"name": "SCI-FI", "seconds": 600, "books": 3}]
    # `ﬃ` NFKC-folds to `ffi`: one entry, credited once for its book.
    ffi = [a for a in body["top_authors"] if a["name"] in ("ffi", "ﬃ")]
    assert ffi == [{"name": "ffi", "seconds": 300, "books": 1}]


def test_multi_author_full_credit_and_roles(client, db_engine, readers, epub_factory):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    set_book(
        db_engine,
        book,
        authors=[
            {"name": "Ann", "role": "aut"},
            {"name": "Bob", "role": None},
            {"name": "Cy", "role": "trl"},
            {"name": "Di"},
        ],
        tags=["a", "b"],
    )
    seed(db_engine, reader, book, "2026-12-03T10:00:00Z", seconds=500)
    body = stats(client, reader)
    assert body["totals"]["seconds"] == 500
    assert {a["name"]: a["seconds"] for a in body["top_authors"]} == {
        "Ann": 500,
        "Bob": 500,
        "Di": 500,
    }
    assert [t["seconds"] for t in body["top_tags"]] == [500, 500]
    assert all(entry["books"] == 1 for entry in body["top_authors"])


@pytest.mark.parametrize(
    "value",
    [0, -1, 10001, 2.5, 24.5, "24", True, False, [24], {"n": 24}, 10**30],
)
def test_invalid_goal_values_are_null(client, db_engine, readers, value):
    reader = readers[0]
    put_goal(db_engine, reader, value)
    assert stats(client, reader)["goals"] == {"books_per_year": None}


@pytest.mark.parametrize("value", [1, 10000])
def test_goal_bounds_accepted(client, db_engine, readers, value):
    reader = readers[0]
    put_goal(db_engine, reader, value)
    assert stats(client, reader)["goals"] == {"books_per_year": value}


def test_deleted_or_other_scope_goal_is_null(client, db_engine, readers):
    reader = readers[0]
    put_goal(db_engine, reader, None, deleted=True)
    assert stats(client, reader)["goals"] == {"books_per_year": None}
    with Session(db_engine) as s:
        s.execute(delete(UserPref))
        s.commit()
    put_goal(db_engine, reader, 12, scope="book:other")
    put_goal(db_engine, reader, 7, key="goals.books_per_month")
    assert stats(client, reader)["goals"] == {"books_per_year": None}
    # Another user's goal is never echoed.
    put_goal(db_engine, readers[2], 30)
    assert stats(client, reader)["goals"] == {"books_per_year": None}
    assert stats(client, readers[2])["goals"] == {"books_per_year": 30}


def put_goal(db_engine, reader, value, *, deleted=False, scope="global", key=None):
    with Session(db_engine) as s:
        s.add(
            UserPref(
                user_id=reader.user_id,
                scope=scope,
                key=key or "goals.books_per_year",
                value=None if deleted else value,
                device_id=reader.device_id,
                rev=1,
                updated_at=datetime(2026, 12, 12, tzinfo=UTC),
                deleted_at=datetime(2026, 12, 12, tzinfo=UTC) if deleted else None,
            )
        )
        s.commit()
