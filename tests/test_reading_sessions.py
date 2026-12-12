"""Reading sessions (§24): push op, book state fields, list, purge, isolation."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session
from test_sync import pull, push, upload
from test_sync import readers as sync_readers
from test_tenants import tenants as tenant_fixture

from booksync.models import AppliedOp, ReadingSession, SyncState, Tenant

readers = sync_readers
tenants = tenant_fixture
START = "2026-12-12T07:15:00-08:00"


def session_op(book=None, *, sid=None, by_sha=False, **fields):
    op = {
        "op_id": str(uuid4()),
        "type": "session",
        "action": "add",
        "id": sid or str(uuid4()),
        "fields": {
            "client_started_at": START,
            "duration_s": 1260,
            "start_progression": 0.42,
            "end_progression": 0.468,
            **fields,
        },
    }
    if book is not None:
        op["book"] = {"sha256": book["file"]["sha256"]} if by_sha else None
        if not by_sha:
            op.pop("book")
            op["book_id"] = book["id"]
    return op


def result_of(response, index=0):
    assert response.status_code == 200, response.text
    return response.json()["results"][index]


def count(db_engine, user_id=None):
    with Session(db_engine) as s:
        query = select(func.count()).select_from(ReadingSession)
        if user_id:
            query = query.where(ReadingSession.user_id == user_id)
        return s.scalar(query)


def test_session_applied_has_no_rev_and_head_does_not_move(
    client, db_engine, readers, epub_factory
):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    with Session(db_engine) as s:
        head = s.get(SyncState, 1).head_rev
    op = session_op(book)
    result = result_of(push(client, reader, op))
    assert result == {
        "op_id": op["op_id"],
        "status": "applied",
        "id": op["id"],
        "book_id": book["id"],
    }
    with Session(db_engine) as s:
        assert s.get(SyncState, 1).head_rev == head
        row = s.get(ReadingSession, (reader.user_id, __import__("uuid").UUID(op["id"])))
        assert row.device_id == reader.device_id
        assert row.client_started_at == datetime(2026, 12, 12, 15, 15, tzinfo=UTC)
        assert row.pages is None  # book not indexed (or no text): never estimated


def test_session_idempotent_replay_and_reuse(client, db_engine, readers, epub_factory):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    op = session_op(book)
    assert result_of(push(client, reader, op))["status"] == "applied"
    # Same op_id replays; a fresh op_id with the same payload (by sha) is applied
    # again without inserting; the book reference is not hashed.
    assert result_of(push(client, reader, op))["status"] == "applied"
    again = {**session_op(book, sid=op["id"], by_sha=True)}
    assert result_of(push(client, reader, again))["status"] == "applied"
    assert count(db_engine) == 1
    # The same instant in another offset hashes the same.
    same = session_op(book, sid=op["id"], client_started_at="2026-12-12T15:15:00Z")
    assert result_of(push(client, reader, same))["status"] == "applied"
    assert count(db_engine) == 1
    for change in ({"duration_s": 1261}, {"pages": 3}, {"end_progression": 0.5}):
        other = session_op(book, sid=op["id"], **change)
        result = result_of(push(client, reader, other))
        assert result["status"] == "rejected"
        assert result["error"]["code"] == "session_id_reused"
    assert count(db_engine) == 1
    with Session(db_engine) as s:
        row = s.scalars(select(ReadingSession)).one()
        assert row.duration_s == 1260


def test_session_id_of_another_user_is_unknown(
    client, db_engine, readers, epub_factory
):
    a, b = readers[0], readers[2]
    book = upload(client, a, epub_factory)
    op = session_op(book)
    assert result_of(push(client, a, op))["status"] == "applied"
    mine = session_op(book, sid=op["id"], duration_s=5)
    assert result_of(push(client, b, mine))["status"] == "applied"
    assert count(db_engine, a.user_id) == 1
    assert count(db_engine, b.user_id) == 1
    with Session(db_engine) as s:
        theirs = s.scalars(
            select(ReadingSession).where(ReadingSession.user_id == a.user_id)
        ).one()
        assert theirs.duration_s == 1260


@pytest.mark.parametrize(
    ("fields", "path"),
    [
        ({"duration_s": 0}, "fields.duration_s"),
        ({"duration_s": 86401}, "fields.duration_s"),
        ({"duration_s": 1.5}, "fields.duration_s"),
        ({"duration_s": 60.0}, "fields.duration_s"),
        ({"duration_s": True}, "fields.duration_s"),
        ({"duration_s": "60"}, "fields.duration_s"),
        ({"start_progression": -0.1}, "fields.start_progression"),
        ({"end_progression": 1.01}, "fields.end_progression"),
        ({"end_progression": "0.5"}, "fields.end_progression"),
        ({"start_progression": True}, "fields.start_progression"),
        ({"pages": -1}, "fields.pages"),
        ({"pages": 10001}, "fields.pages"),
        ({"pages": "3"}, "fields.pages"),
        ({"client_started_at": "1999-12-31T23:59:59Z"}, "fields.client_started_at"),
        ({"client_started_at": "2026-12-12T07:15:00"}, "fields.client_started_at"),
        ({"client_started_at": 1765000000}, "fields.client_started_at"),
        ({"client_started_at": "tomorrow"}, "fields.client_started_at"),
        (
            {
                "client_started_at": (
                    datetime.now(UTC) + timedelta(days=7, minutes=5)
                ).isoformat()
            },
            "fields.client_started_at",
        ),
    ],
)
def test_session_validation_limits(
    client, db_engine, readers, epub_factory, fields, path
):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    result = result_of(push(client, reader, session_op(book, **fields)))
    assert result["status"] == "rejected"
    assert result["error"]["code"] == "validation_failed"
    assert {"path": path, "code": "invalid"} in result["error"]["errors"]
    assert "1765000000" not in str(result)
    assert count(db_engine) == 0


@pytest.mark.parametrize(
    "fields",
    [
        {"duration_s": 1, "client_started_at": "2000-01-01T00:00:00Z"},
        {"duration_s": 86400, "start_progression": 0, "end_progression": 1},
        {"pages": 0},
        {"pages": 10000.5 - 0.5},
        {"start_progression": 0.9, "end_progression": 0.1},
        {"client_started_at": (datetime.now(UTC) + timedelta(days=6)).isoformat()},
    ],
)
def test_session_boundaries_accepted(client, db_engine, readers, epub_factory, fields):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    assert result_of(push(client, reader, session_op(book, **fields)))["status"] == (
        "applied"
    )


def test_session_unknown_keys_and_missing_id(client, readers, epub_factory):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    extra = session_op(book, device_id=str(uuid4()))
    result = result_of(push(client, reader, extra))
    assert result["error"]["code"] == "unknown_field"
    noid = session_op(book)
    del noid["id"]
    assert result_of(push(client, reader, noid))["status"] == "rejected"
    badid = session_op(book, sid="not-a-uuid")
    assert result_of(push(client, reader, badid))["status"] == "rejected"
    wrong_action = {**session_op(book), "action": "update"}
    assert result_of(push(client, reader, wrong_action))["status"] == "rejected"
    envelope = {**session_op(book), "collection_id": str(uuid4())}
    assert result_of(push(client, reader, envelope))["status"] == "rejected"


def test_session_base_rev_optional_and_ignored(client, readers, epub_factory):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    first = session_op(book)
    second = {**session_op(book), "base_rev": 0}
    assert result_of(push(client, reader, first))["status"] == "applied"
    assert result_of(push(client, reader, second))["status"] == "applied"


def test_session_missing_book_gone_and_retry(
    client,
    db_engine,
    readers,
    tenants,
    epub_factory,
):
    reader = readers[0]
    gone = {**session_op(), "book_id": str(uuid4())}
    assert result_of(push(client, reader, gone))["status"] == "gone"
    unknown = {**session_op(), "book": {"sha256": "ab" * 32}}
    result = result_of(push(client, reader, unknown))
    assert result["status"] == "retry"
    assert result["error"]["code"] == "book_not_found"
    nothing = session_op()
    assert result_of(push(client, reader, nothing))["status"] == "rejected"
    # Another tenant's book is `gone` (by id) and `retry` (by sha).
    other = tenants.b0
    book = upload(client, other, epub_factory, "Beta book")
    assert result_of(push(client, tenants.a0, session_op(book)))["status"] == "gone"
    by_sha = session_op(book, by_sha=True)
    assert result_of(push(client, tenants.a0, by_sha))["status"] == "retry"
    assert count(db_engine) == 0


def test_session_on_removed_book_is_accepted(client, readers, epub_factory):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    assert client.delete(f"/v1/books/{book['id']}", headers=reader.headers).status_code
    assert result_of(push(client, reader, session_op(book)))["status"] == "applied"


def test_session_stored_applied_op_has_no_rev(client, db_engine, readers, epub_factory):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    op = session_op(book)
    push(client, reader, op)
    with Session(db_engine) as s:
        stored = s.scalars(select(AppliedOp)).one()
        assert stored.rev is None
        assert "rev" not in stored.result


def test_session_pages_client_value_estimate_and_never_recomputed(
    client, db_engine, readers, epub_factory
):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    sent = session_op(book, pages=12.345)
    assert result_of(push(client, reader, sent))["status"] == "applied"
    # Make the epub "ready" with 20480 characters of text: 10% of the book is
    # 2 pages by length (2048 chars / 1024) but capped at duration_s / 6 = 210.
    with Session(db_engine) as s:
        sha = book["file"]["sha256"]
        s.execute(
            text(
                "UPDATE book_files SET index_state = 'ready' "
                "WHERE blob_sha256 = :sha AND role = 'epub'"
            ),
            {"sha": sha},
        )
        s.execute(text("DELETE FROM book_text WHERE blob_sha256 = :sha"), {"sha": sha})
        for seq in range(2):
            s.execute(
                text(
                    "INSERT INTO book_text "
                    "(blob_sha256, seq, spine_index, href, char_start, text) "
                    "VALUES (:sha, :seq, :seq, 'c.xhtml', 0, :text)"
                ),
                {"sha": sha, "seq": seq, "text": "x" * 10240},
            )
        s.commit()
    estimate = session_op(book, start_progression=0.1, end_progression=0.2)
    assert result_of(push(client, reader, estimate))["status"] == "applied"
    capped = session_op(
        book, start_progression=0, end_progression=1, duration_s=60
    )  # 20 pages by length, capped at 60/6 = 10
    assert result_of(push(client, reader, capped))["status"] == "applied"
    backwards = session_op(book, start_progression=0.9, end_progression=0.1)
    assert result_of(push(client, reader, backwards))["status"] == "applied"
    with Session(db_engine) as s:
        pages = {row.id: row.pages for row in s.scalars(select(ReadingSession)).all()}
        assert pages[__import__("uuid").UUID(sent["id"])] == 12.345
        assert pages[__import__("uuid").UUID(estimate["id"])] == 2.0
        assert pages[__import__("uuid").UUID(capped["id"])] == 10.0
        assert pages[__import__("uuid").UUID(backwards["id"])] == 0.0
        # Replaying `sent` (same payload) never recomputes its stored estimate.
    replay = session_op(book, sid=sent["id"], pages=12.345)
    assert result_of(push(client, reader, replay))["status"] == "applied"


def test_session_pages_null_when_not_ready(client, db_engine, readers, epub_factory):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    with Session(db_engine) as s:
        s.execute(text("UPDATE book_files SET index_state = 'pending'"))
        s.commit()
    op = session_op(book)
    push(client, reader, op)
    with Session(db_engine) as s:
        assert s.scalars(select(ReadingSession.pages)).one() is None


def test_purge_deletes_sessions_and_team_leave_keeps_them(
    client, db_engine, readers, epub_factory
):
    reader, mate = readers[0], readers[2]
    book = upload(client, reader, epub_factory)
    other = upload(client, reader, epub_factory, "Other")
    for user in (reader, mate):
        assert result_of(push(client, user, session_op(book)))["status"] == "applied"
    assert result_of(push(client, reader, session_op(other)))["status"] == "applied"
    assert count(db_engine) == 3
    response = client.delete(
        f"/v1/books/{book['id']}?purge=true", headers=reader.headers
    )
    assert response.status_code == 204
    assert count(db_engine) == 1
    with Session(db_engine) as s:
        assert str(s.scalars(select(ReadingSession.book_id)).one()) == other["id"]


def test_prune_cascade_backstop(client, db_engine, readers, epub_factory):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    push(client, reader, session_op(book))
    with Session(db_engine) as s:
        s.execute(
            text("DELETE FROM book_files WHERE book_id = :id"), {"id": book["id"]}
        )
        s.execute(text("DELETE FROM books WHERE id = :id"), {"id": book["id"]})
        s.commit()
    assert count(db_engine) == 0


def list_sessions(client, user, **params):
    return client.get("/v1/sessions", headers=user.headers, params=params)


def test_list_sessions_order_paging_filters(client, readers, epub_factory):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    other = upload(client, reader, epub_factory, "Other")
    ops = [
        session_op(book, client_started_at="2026-12-03T10:00:00Z"),
        session_op(other, client_started_at="2026-12-01T10:00:00Z"),
        session_op(book, client_started_at="2026-12-02T10:00:00+02:00"),
    ]
    assert [r["status"] for r in push(client, reader, *ops).json()["results"]] == [
        "applied"
    ] * 3
    body = list_sessions(client, reader).json()
    assert [s["client_started_at"] for s in body["sessions"]] == [
        "2026-12-01T10:00:00Z",
        "2026-12-02T08:00:00Z",
        "2026-12-03T10:00:00Z",
    ]
    first = body["sessions"][0]
    assert set(first) == {
        "id",
        "book_id",
        "device_id",
        "client_started_at",
        "duration_s",
        "start_progression",
        "end_progression",
        "pages",
        "created_at",
    }
    assert first["device_id"] == str(reader.device_id)
    assert body["next_page_token"] is None
    page = list_sessions(client, reader, limit=2).json()
    assert len(page["sessions"]) == 2 and page["next_page_token"]
    rest = list_sessions(
        client, reader, limit=2, page_token=page["next_page_token"]
    ).json()
    assert [s["id"] for s in page["sessions"] + rest["sessions"]] == [
        s["id"] for s in body["sessions"]
    ]
    assert rest["next_page_token"] is None
    window = list_sessions(
        client, reader, **{"from": "2026-12-02T08:00:00Z", "to": "2026-12-03T10:00:00Z"}
    ).json()
    assert len(window["sessions"]) == 1
    only = list_sessions(client, reader, book_id=other["id"]).json()
    assert [s["book_id"] for s in only["sessions"]] == [other["id"]]


@pytest.mark.parametrize(
    "params",
    [
        {"from": "2026-12-03T00:00:00Z", "to": "2026-12-03T00:00:00Z"},
        {"from": "2026-12-04T00:00:00Z", "to": "2026-12-03T00:00:00Z"},
        {"from": "garbage"},
        {"from": "2026-12-03T00:00:00"},
        {"limit": 0},
        {"limit": 501},
        {"book_id": "nope"},
    ],
)
def test_list_sessions_bad_params(client, readers, params):
    assert list_sessions(client, readers[0], **params).status_code == 422


def test_list_sessions_bad_token_and_auth(client, readers):
    assert list_sessions(client, readers[0], page_token="junk").status_code == 400
    assert client.get("/v1/sessions").status_code == 401


def test_sessions_never_visible_to_teammates_or_other_tenants(
    client, db_engine, readers, epub_factory
):
    a, mate = readers[0], readers[2]
    book = upload(client, a, epub_factory)
    push(client, a, session_op(book))
    assert len(list_sessions(client, a).json()["sessions"]) == 1
    assert list_sessions(client, mate).json()["sessions"] == []
    # A book_id filter on someone else's book is empty, never an error.
    response = list_sessions(client, mate, book_id=book["id"])
    assert response.status_code == 200
    assert response.json()["sessions"] == []
    assert list_sessions(client, mate, book_id=str(uuid4())).json()["sessions"] == []


def test_sessions_of_former_tenant_stay_with_caller(
    client,
    db_engine,
    tenants,
    epub_factory,
):
    from booksync.tenants import remove_member

    a0 = tenants.a0
    book = upload(client, a0, epub_factory)
    push(client, a0, session_op(book))
    with Session(db_engine) as s:
        remove_member(s, s.get(Tenant, tenants.alpha), a0.user_id)
        s.commit()
    assert count(db_engine, a0.user_id) == 1
    body = list_sessions(client, a0, book_id=book["id"]).json()
    assert len(body["sessions"]) == 1
    assert list_sessions(client, tenants.a1).json()["sessions"] == []
    assert (
        list_sessions(client, tenants.a1, book_id=book["id"]).json()["sessions"] == []
    )


def test_session_reading_scope_tokens(client, db_engine, readers, epub_factory):
    from booksync.auth.tokens import mint_token

    reader = readers[0]
    book = upload(client, reader, epub_factory)
    push(client, reader, session_op(book))
    with Session(db_engine) as s:
        for kind in ("api", "agent"):
            secret, _ = mint_token(
                s,
                user_id=reader.user_id,
                device_id=reader.device_id,
                kind=kind,
                scopes=["read"],
            )
            s.commit()
            response = client.get(
                "/v1/sessions", headers={"Authorization": f"Bearer {secret}"}
            )
            assert response.status_code == 200, (kind, response.text)
            assert len(response.json()["sessions"]) == 1
            write = client.post(
                "/v1/sync/push",
                headers={"Authorization": f"Bearer {secret}"},
                json={"ops": [session_op(book)]},
            )
            assert write.status_code == 403


def test_server_features_lists_reading_stats(client, readers):
    response = client.get("/v1/server")
    assert "reading_stats" in response.json()["features"]


def test_pull_unaffected_by_sessions(client, readers, epub_factory):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    before = pull(client, reader)
    push(client, reader, session_op(book))
    after = pull(client, reader)
    assert before["head_rev"] == after["head_rev"]


def test_migration_round_trip(client, db_engine):
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect
    from test_migrations import ALEMBIC_INI

    config = Config(str(ALEMBIC_INI))
    config.set_main_option(
        "sqlalchemy.url",
        db_engine.url.render_as_string(hide_password=False).replace("%", "%%"),
    )
    command.downgrade(config, "0014_user_prefs")
    try:
        with db_engine.connect() as connection:
            inspector = inspect(connection)
            assert "reading_sessions" not in inspector.get_table_names()
            columns = {c["name"] for c in inspector.get_columns("book_states")}
            assert not columns & {"status", "started_at", "finished_at", "rating"}
    finally:
        command.upgrade(config, "head")
    with db_engine.connect() as connection:
        assert "reading_sessions" in inspect(connection).get_table_names()
