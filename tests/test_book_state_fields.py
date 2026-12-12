from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session
from test_sync import pull, push, upload
from test_sync import readers as sync_readers
from test_tenants import tenants as tenant_fixture

from booksync.models import BookState

readers = sync_readers
tenants = tenant_fixture


def state_op(book, fields, base=0):
    return {
        "op_id": str(uuid4()),
        "type": "book_state",
        "action": "update",
        "id": book["id"],
        "book_id": book["id"],
        "base_rev": base,
        "fields": fields,
    }


def send(client, reader, book, fields, base=0):
    epoch = pull(client, reader)["epoch"]
    response = push(client, reader, state_op(book, fields, base), epoch=epoch)
    assert response.status_code == 200, response.text
    return response.json()["results"][0]


def detail(client, reader, book):
    response = client.get(f"/v1/books/{book['id']}", headers=reader.headers)
    assert response.status_code == 200, response.text
    return response.json()


def test_defaults_are_null_without_state(client, readers, epub_factory):
    book = upload(client, readers[0], epub_factory)
    body = detail(client, readers[0], book)
    for key in ("status", "started_at", "finished_at", "rating"):
        assert body[key] is None


def test_push_sets_partial_and_null_clears(client, readers, epub_factory):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    first = send(
        client,
        reader,
        book,
        {
            "favorite": True,
            "status": "reading",
            "started_at": "2026-12-01",
            "rating": 4.5,
        },
    )
    assert first["status"] == "applied"
    body = detail(client, reader, book)
    assert body["status"] == "reading"
    assert body["rating"] == 4.5
    rev = first["rev"]
    # Only supplied keys change; favorite is optional now.
    second = send(
        client,
        reader,
        book,
        {"status": "finished", "finished_at": "2026-12-10"},
        base=rev,
    )
    assert second["status"] == "applied"
    body = detail(client, reader, book)
    assert body["favorite"] is True
    assert body["status"] == "finished"
    assert body["started_at"] == "2026-12-01"
    assert body["finished_at"] == "2026-12-10"
    third = send(
        client,
        reader,
        book,
        {"rating": None, "finished_at": None},
        base=second["rev"],
    )
    assert third["status"] == "applied"
    body = detail(client, reader, book)
    assert body["rating"] is None
    assert body["finished_at"] is None
    assert body["status"] == "finished"


def test_feed_carries_fields(client, readers, epub_factory):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    send(client, reader, book, {"status": "dnf", "rating": 0.5})
    changes = [c for c in pull(client, reader)["changes"] if c["type"] == "book_state"]
    assert len(changes) == 1
    data = changes[0]["data"]
    assert data["status"] == "dnf"
    assert data["rating"] == 0.5
    assert data["started_at"] is None
    assert data["favorite"] is False


def tomorrow(days=1):
    return (datetime.now(UTC) + timedelta(days=days)).date().isoformat()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("status", "abandoned"),
        ("status", ""),
        ("status", 3),
        ("status", True),
        ("started_at", "2026-13-01"),
        ("started_at", "12/01/2026"),
        ("started_at", "2026-12-01T00:00:00Z"),
        ("started_at", "1899-12-31"),
        ("started_at", 20261201),
        ("finished_at", "9999-01-01"),
        ("rating", 0),
        ("rating", 0.3),
        ("rating", 5.5),
        ("rating", -1),
        ("rating", "4"),
        ("rating", True),
        ("rating", [4]),
    ],
)
def test_invalid_values_rejected_with_path(client, readers, epub_factory, field, value):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    response = push(client, reader, state_op(book, {field: value}))
    assert response.status_code == 200, response.text
    result = response.json()["results"][0]
    assert result["status"] == "rejected"
    assert result["error"]["code"] == "validation_failed"
    assert result["error"]["errors"] == [{"path": f"fields.{field}", "code": "invalid"}]
    assert detail(client, reader, book)[field] is None


def test_date_upper_bound_is_today_plus_two(client, readers, epub_factory):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    ok = send(client, reader, book, {"started_at": tomorrow(2)})
    assert ok["status"] == "applied"
    bad = send(client, reader, book, {"finished_at": tomorrow(3)}, base=ok["rev"])
    assert bad["status"] == "rejected"


@pytest.mark.parametrize("rating", [0.5, 1, 2.5, 5, 5.0])
def test_rating_steps_accepted(client, readers, epub_factory, rating):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    assert send(client, reader, book, {"rating": rating})["status"] == "applied"
    assert detail(client, reader, book)["rating"] == float(rating)


def test_favorite_still_strict_and_unknown_keys_rejected(client, readers, epub_factory):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    assert send(client, reader, book, {"favorite": "yes"})["status"] == "rejected"
    assert send(client, reader, book, {"favorite": None})["status"] == "rejected"
    assert send(client, reader, book, {"nope": 1})["status"] == "rejected"


def test_merge_conflict_keeps_server_value_and_stamps_meta(
    client, db_engine, readers, epub_factory
):
    phone, tablet = readers[:2]
    book = upload(client, phone, epub_factory)
    first = send(client, phone, book, {"status": "reading", "rating": 4})
    assert first["status"] == "applied"
    with Session(db_engine) as s:
        row = s.get(BookState, (phone.user_id, book["id"]))
        for key in ("status", "rating"):
            assert row.field_meta[key] == {
                "rev": row.rev,
                "device": str(phone.device_id),
            }
        assert "started_at" not in row.field_meta
    stale = send(
        client, tablet, book, {"status": "finished", "started_at": "2026-12-01"}
    )
    assert stale["status"] == "conflict"
    body = detail(client, tablet, book)
    assert body["status"] == "reading"  # the conflicting field keeps the server value
    assert body["started_at"] == "2026-12-01"  # the other field still merges
    # A newer base on the other device wins.
    win = send(client, tablet, book, {"status": "finished"}, base=first["rev"])
    assert win["status"] == "applied"
    assert detail(client, phone, book)["status"] == "finished"


def test_rest_patch_sets_and_validates(client, readers, epub_factory):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    path = f"/v1/books/{book['id']}"
    response = client.patch(
        path,
        headers=reader.headers,
        json={"status": "reading", "started_at": "2026-12-02", "rating": 3.5},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["status"], body["started_at"], body["rating"]) == (
        "reading",
        "2026-12-02",
        3.5,
    )
    assert body["title"] == book["title"]
    cleared = client.patch(path, headers=reader.headers, json={"rating": None})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["rating"] is None
    assert cleared.json()["status"] == "reading"
    for bad in ({"rating": 9}, {"status": "x"}, {"started_at": "nope"}):
        response = client.patch(path, headers=reader.headers, json=bad)
        assert response.status_code == 422, response.text
    assert detail(client, reader, book)["status"] == "reading"


def test_teammates_do_not_see_each_others_state(client, readers, epub_factory):
    first, other = readers[0], readers[2]
    book = upload(client, first, epub_factory)
    send(client, first, book, {"status": "finished", "rating": 5})
    assert detail(client, other, book)["status"] is None
    assert not any(c["type"] == "book_state" for c in pull(client, other)["changes"])
