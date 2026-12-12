"""Review fixes for task 42 (§24.8): auth recheck, bounds, syntax, tokens, codes."""

import base64
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Event
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_reading_sessions import (
    count,
    list_sessions,
    result_of,
    session_op,
)
from test_reading_sessions import readers as sessions_readers
from test_stats import fixed_clock, seed, set_book, stats  # noqa: F401
from test_sync import push, upload
from test_tenants import tenants as tenant_fixture

from booksync.models import BookState, ReadingSession, Token, User
from booksync.sync.revisions import lock_sync_state, locked_tenant_id

readers = sessions_readers
tenants = tenant_fixture
HUGE = 10**400


def token(members) -> str:
    raw = json.dumps(members).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


@pytest.mark.parametrize("route", ["patch", "purge"])
@pytest.mark.parametrize("condition", ["token_revoked", "disabled"])
def test_rest_writes_recheck_auth_after_lock(
    client, db_engine, readers, epub_factory, monkeypatch, route, condition
):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    push(client, reader, session_op(book))
    waiting = Event()
    module = "booksync.library.edits" if route == "patch" else "booksync.sync.purge"

    def observed_lock(session, user_id):
        waiting.set()
        return locked_tenant_id(session, user_id)

    monkeypatch.setattr(module + ".locked_tenant_id", observed_lock)
    path = f"/v1/books/{book['id']}"
    with ThreadPoolExecutor(max_workers=1) as pool:
        with Session(db_engine) as blocker:
            lock_sync_state(blocker)
            if route == "patch":
                future = pool.submit(
                    client.patch,
                    path,
                    headers=reader.headers,
                    json={"status": "reading"},
                )
            else:
                future = pool.submit(
                    client.delete, path + "?purge=true", headers=reader.headers
                )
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
    with Session(db_engine) as s:
        assert s.get(BookState, (reader.user_id, UUID(book["id"]))) is None
    assert count(db_engine) == 1


@pytest.mark.parametrize(
    "fields,path",
    [
        ({"duration_s": HUGE}, "fields.duration_s"),
        ({"start_progression": HUGE}, "fields.start_progression"),
        ({"end_progression": -HUGE}, "fields.end_progression"),
        ({"pages": HUGE}, "fields.pages"),
        (
            {"client_started_at": "0001-01-01T00:00:00+01:00"},
            "fields.client_started_at",
        ),
        (
            {"client_started_at": "9999-12-31T23:59:59-01:00"},
            "fields.client_started_at",
        ),
        ({"client_started_at": "1765000000"}, "fields.client_started_at"),
        (
            {"client_started_at": "2026-12-12T15:15:00+0000"},
            "fields.client_started_at",
        ),
    ],
)
def test_session_field_bounds_and_syntax(
    client, db_engine, readers, epub_factory, fields, path
):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    result = result_of(push(client, reader, session_op(book, **fields)))
    assert result["status"] == "rejected", result
    assert result["error"]["code"] == "validation_failed"
    assert {"path": path, "code": "invalid"} in result["error"]["errors"]
    assert count(db_engine) == 0


def test_huge_rating_is_field_error(client, readers, epub_factory):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    op = {
        "op_id": str(uuid4()),
        "type": "book_state",
        "action": "update",
        "book_id": book["id"],
        "base_rev": 0,
        "fields": {"rating": HUGE},
    }
    result = result_of(push(client, reader, op))
    assert result["status"] == "rejected"
    assert result["error"]["code"] == "validation_failed"
    response = client.patch(
        f"/v1/books/{book['id']}", headers=reader.headers, json={"rating": HUGE}
    )
    assert response.status_code == 422


@pytest.mark.parametrize(
    "params",
    [
        {"from": "1765000000"},
        {"to": "2026-12-12T15:15:00+0000"},
        {"from": "0001-01-01T00:00:00+01:00"},
        {"to": "9999-12-31T23:59:59-01:00"},
    ],
)
def test_list_filter_instant_syntax(client, readers, params):
    response = list_sessions(client, readers[0], **params)
    assert response.status_code == 422, response.text
    assert response.json()["errors"][0]["path"] == next(iter(params))


@pytest.mark.parametrize(
    "members",
    [
        {"t": "2026-12-12T00:00:00+00:00", "i": 1},
        {"t": "2026-12-12T00:00:00+00:00", "i": [1]},
        {"t": "2026-12-12T00:00:00+00:00", "i": {"a": 1}},
        {"t": 5, "i": str(uuid4())},
        {"t": ["x"], "i": str(uuid4())},
        {"t": None, "i": None},
        {"t": "2026-12-12T00:00:00+00:00"},
    ],
)
def test_malformed_page_token_members_are_400(client, readers, members):
    response = list_sessions(client, readers[0], page_token=token(members))
    assert response.status_code == 400, response.text
    assert response.json()["code"] == "bad_request"


def test_missing_and_bad_session_id_name_the_field(client, readers, epub_factory):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    noid = session_op(book)
    del noid["id"]
    result = result_of(push(client, reader, noid))
    assert {"path": "id", "code": "required"} in result["error"]["errors"]
    badid = session_op(book, sid="not-a-uuid")
    result = result_of(push(client, reader, badid))
    assert {"path": "id", "code": "invalid"} in result["error"]["errors"]


@pytest.mark.parametrize(
    "params,path,code",
    [
        ({"limit": 0}, "limit", "invalid"),
        ({"limit": 501}, "limit", "invalid"),
        ({"book_id": "nope"}, "book_id", "invalid"),
    ],
)
def test_sessions_query_error_codes(client, readers, params, path, code):
    response = list_sessions(client, readers[0], **params)
    assert response.status_code == 422
    assert response.json()["errors"] == [{"path": path, "code": code}]


def test_stats_query_error_codes(client, readers):
    response = client.get("/v1/stats", headers=readers[0].headers)
    assert response.status_code == 422
    assert {"path": "from", "code": "required"} in response.json()["errors"]
    assert {"path": "to", "code": "required"} in response.json()["errors"]
    response = client.get(
        "/v1/stats",
        headers=readers[0].headers,
        params={"from": "2026-01-01", "to": "2026-01-02", "group": "x" * 40},
    )
    assert response.status_code == 422
    assert response.json()["errors"] == [{"path": "group", "code": "invalid"}]


def test_stats_range_follows_span_limit_only(client, readers):
    body = stats(client, readers[0], **{"from": "1899-12-31", "to": "1899-12-31"})
    assert body["totals"]["seconds"] == 0
    assert len(body["buckets"]) == 1
    stats(client, readers[0], **{"from": "0001-01-01", "to": "0001-01-01"})
    stats(client, readers[0], **{"from": "9999-12-31", "to": "9999-12-31"})
    stats(client, readers[0], expect=422, **{"from": "0000-01-01", "to": "0000-01-02"})
    # Week grouping at the calendar edge must not overflow internally.
    stats(
        client,
        readers[0],
        group="week",
        **{"from": "0001-01-01", "to": "0001-01-01"},
    )
    stats(
        client,
        readers[0],
        group="week",
        **{"from": "9999-12-31", "to": "9999-12-31"},
    )
    stats(
        client,
        readers[0],
        tz="America/New_York",
        **{"from": "9999-12-31", "to": "9999-12-31"},
    )
    stats(
        client,
        readers[0],
        tz="Asia/Tokyo",
        **{"from": "0001-01-01", "to": "0001-01-01"},
    )


# --- coverage gaps (finding 8) ------------------------------------------------


def test_stats_independent_tenant_sees_nothing(
    client, db_engine, tenants, epub_factory
):
    a0, b0 = tenants.a0, tenants.b0
    book = upload(client, a0, epub_factory)
    seed(db_engine, a0, book, "2026-12-02T10:00:00Z", seconds=300)
    assert stats(client, a0)["totals"]["seconds"] == 300
    other = stats(client, b0)
    assert other["totals"]["seconds"] == 0
    assert other["totals"]["books_read"] == 0
    assert other["streaks"]["longest"]["days"] == 0


def test_stats_after_team_removal_keeps_totals_drops_metadata(
    client, db_engine, tenants, epub_factory
):
    from booksync.models import Tenant
    from booksync.tenants import remove_member

    a0 = tenants.a0
    book = upload(client, a0, epub_factory)
    set_book(db_engine, book, tags=["x"], authors=[{"name": "Ann", "role": "aut"}])
    seed(db_engine, a0, book, "2026-12-02T10:00:00Z", seconds=300)
    before = stats(client, a0)
    assert [t["name"] for t in before["top_tags"]] == ["x"]
    with Session(db_engine) as s:
        remove_member(s, s.get(Tenant, tenants.alpha), a0.user_id)
        s.commit()
    after = stats(client, a0)
    assert after["totals"]["seconds"] == 300
    assert after["top_tags"] == [] and after["top_authors"] == []
    assert stats(client, tenants.a1)["totals"]["seconds"] == 0


def test_purge_erases_state_fields_and_sessions(
    client, db_engine, readers, epub_factory
):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    push(client, reader, session_op(book))
    response = client.patch(
        f"/v1/books/{book['id']}",
        headers=reader.headers,
        json={
            "status": "finished",
            "started_at": "2026-11-01",
            "finished_at": "2026-12-01",
            "rating": 4.5,
        },
    )
    assert response.status_code == 200, response.text
    assert (
        client.delete(
            f"/v1/books/{book['id']}?purge=true", headers=reader.headers
        ).status_code
        == 204
    )
    with Session(db_engine) as s:
        state = s.get(BookState, (reader.user_id, UUID(book["id"])))
        assert state.deleted_at is not None
        assert state.status is None and state.rating is None
        assert state.started_at is None and state.finished_at is None
    assert count(db_engine) == 0


def test_equal_timestamp_pagination_is_complete(
    client, db_engine, readers, epub_factory
):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    ids = {str(uuid4()) for _ in range(5)}
    for sid in ids:
        assert result_of(push(client, reader, session_op(book, sid=sid)))["status"] == (
            "applied"
        )
    seen, page_token = [], None
    for _ in range(10):
        params = {"limit": 2} | ({"page_token": page_token} if page_token else {})
        body = list_sessions(client, reader, **params).json()
        seen += [row["id"] for row in body["sessions"]]
        page_token = body["next_page_token"]
        if page_token is None:
            break
    assert sorted(seen) == sorted(ids) and len(seen) == 5
    assert seen == sorted(seen)


def test_session_nonzero_base_rev_is_ignored(client, readers, epub_factory):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    op = {**session_op(book), "base_rev": 99999}
    assert result_of(push(client, reader, op))["status"] == "applied"


def test_session_replay_from_another_device(client, db_engine, readers, epub_factory):
    phone, tablet = readers[0], readers[1]
    assert phone.user_id == tablet.user_id and phone.device_id != tablet.device_id
    book = upload(client, phone, epub_factory)
    op = session_op(book)
    first = result_of(push(client, phone, op))
    replay = result_of(push(client, tablet, op))
    assert first["status"] == "applied" and replay["status"] == "applied"
    assert replay["id"] == first["id"] and replay["book_id"] == first["book_id"]
    again = {**op, "op_id": str(uuid4())}
    assert result_of(push(client, tablet, again))["status"] == "applied"
    assert count(db_engine) == 1
    with Session(db_engine) as s:
        assert s.scalars(select(ReadingSession.device_id)).one() == phone.device_id


def test_short_sessions_do_not_combine_into_a_streak_day(
    client, db_engine, readers, epub_factory
):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    for hour in (8, 9, 10):
        seed(db_engine, reader, book, f"2026-12-11T{hour:02d}:00:00Z", seconds=40)
    body = stats(client, reader)
    assert body["totals"]["seconds"] == 120
    assert body["totals"]["active_days"] == 0
    assert body["streaks"]["longest"]["days"] == 0
    assert body["streaks"]["current"]["days"] == 0


def test_future_days_do_not_count_toward_streaks(
    client, db_engine, readers, epub_factory
):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    for day in (11, 12, 13, 14, 15):
        seed(db_engine, reader, book, f"2026-12-{day}T10:00:00Z", seconds=120)
    body = stats(client, reader)
    assert body["streaks"]["longest"] == {
        "days": 2,
        "start": "2026-12-11",
        "end": "2026-12-12",
    }
    assert body["streaks"]["current"]["end"] == "2026-12-12"


def test_stats_api_for_agent_and_api_tokens_and_scope(
    client, db_engine, readers, epub_factory
):
    from booksync.auth.tokens import mint_token

    reader = readers[0]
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
                "/v1/stats",
                headers={"Authorization": f"Bearer {secret}"},
                params={"from": "2026-12-01", "to": "2026-12-02"},
            )
            assert response.status_code == 200, (kind, response.text)
        secret, _ = mint_token(
            s,
            user_id=reader.user_id,
            device_id=reader.device_id,
            kind="api",
            scopes=["write"],
        )
        s.commit()
    for path, params in (
        ("/v1/stats", {"from": "2026-12-01", "to": "2026-12-02"}),
        ("/v1/sessions", {}),
    ):
        response = client.get(
            path, headers={"Authorization": f"Bearer {secret}"}, params=params
        )
        assert response.status_code == 403, response.text
        assert response.json()["code"] == "insufficient_scope"


def test_migration_populated_downgrade_and_upgrade(
    client, db_engine, readers, epub_factory
):
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError
    from test_migrations import ALEMBIC_INI

    reader = readers[0]
    book = upload(client, reader, epub_factory)
    push(client, reader, session_op(book))
    response = client.patch(
        f"/v1/books/{book['id']}",
        headers=reader.headers,
        json={"favorite": True, "status": "reading", "rating": 4.5},
    )
    assert response.status_code == 200, response.text
    config = Config(str(ALEMBIC_INI))
    config.set_main_option(
        "sqlalchemy.url",
        db_engine.url.render_as_string(hide_password=False).replace("%", "%%"),
    )
    command.downgrade(config, "0014_user_prefs")
    try:
        with db_engine.connect() as connection:
            favorite = connection.scalar(
                text("SELECT favorite FROM book_states WHERE book_id = :b"),
                {"b": book["id"]},
            )
            assert favorite is True
    finally:
        command.upgrade(config, "head")
    with Session(db_engine) as s:
        state = s.get(BookState, (reader.user_id, UUID(book["id"])))
        assert state.favorite is True
        assert state.status is None and state.rating is None
    for column, value in (("status", "'bogus'"), ("rating", "0.3")):
        with pytest.raises(IntegrityError), db_engine.begin() as connection:
            connection.execute(
                text(f"UPDATE book_states SET {column} = {value}"),
            )


def test_oversized_page_token_is_400_bad_request(client, readers):
    response = list_sessions(client, readers[0], page_token="A" * 8193)
    assert response.status_code == 400, response.text
    assert response.json()["code"] == "bad_request"


def test_long_fraction_instant_accepted_in_push_and_filter(
    client, readers, epub_factory
):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    stamp = "2026-12-12T15:15:00.1234567890Z"
    result = result_of(push(client, reader, session_op(book, client_started_at=stamp)))
    assert result["status"] == "applied", result
    response = list_sessions(client, reader, **{"from": stamp})
    assert response.status_code == 200, response.text
