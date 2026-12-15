"""Task 0050: optional, immutable `reply_to` reference on annotations."""

from uuid import uuid4

from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from test_migrations import ALEMBIC_INI
from test_sync import pull, upload
from test_sync import push as raw_push
from test_tenants import annotation_op, applied, team_drain, tenants
from test_tombstones import annotation

from booksync.models import Annotation

tenants = tenants


def reply_op(book, parent_user, parent_id, *, kind="highlight", **extra):
    op = annotation_op(book, note="my reply")
    op["fields"]["kind"] = kind
    op["fields"]["reply_to"] = {
        "user_id": str(parent_user),
        "annotation_id": str(parent_id),
    }
    op["fields"].update(extra)
    return op


def push(client, reader, *ops):
    return raw_push(client, reader, *ops, epoch=pull(client, reader)["epoch"])


def rejected(response):
    assert response.status_code == 200, response.text
    result = response.json()["results"][0]
    assert result["status"] == "rejected", result
    assert result["error"]["status"] == 422


def own_feed(client, reader):
    changes, cursor = [], None
    while True:
        page = pull(client, reader, **({"cursor": cursor} if cursor else {}))
        changes += page["changes"]
        cursor = page["cursor"]
        if not page["has_more"]:
            return {c["id"]: c for c in changes if c["type"] == "annotation"}


def set_up(client, tenants, epub_factory):
    a0, a1 = tenants.a0, tenants.a1
    book = upload(client, a0, epub_factory, "Replies")
    parent = annotation_op(book, note="teammate note")
    applied(push(client, a0, parent))
    return a0, a1, book, parent


def test_reply_round_trips_through_own_rest_and_team_feeds(
    client, tenants, epub_factory
):
    a0, a1, book, parent = set_up(client, tenants, epub_factory)
    reply = reply_op(book, a0.user_id, parent["id"])
    applied(push(client, a1, reply))
    expected = {"user_id": str(a0.user_id), "annotation_id": parent["id"]}

    own = own_feed(client, a1)[reply["id"]]["data"]
    assert own["reply_to"] == expected
    assert own_feed(client, a0)[parent["id"]]["data"]["reply_to"] is None

    rest = client.get(f"/v1/annotations/{reply['id']}", headers=a1.headers).json()
    assert rest["reply_to"] == expected

    changes, _ = team_drain(client, a0)
    team = next(c for c in changes if c["id"] == reply["id"])
    assert team["type"] == "team_annotation"
    assert team["data"]["reply_to"] == expected
    assert team["data"]["user_id"] == str(a1.user_id)

    # The teammate's own row is untouched: the reply is a separate row.
    with Session(client.app.state.engine) as session:
        row = session.get(Annotation, (a0.user_id, parent["id"]))
        assert row.reply_to_user_id is None and row.rev is not None


def test_reply_via_rest_create(client, tenants, epub_factory):
    a0, a1, book, parent = set_up(client, tenants, epub_factory)
    body = {
        **annotation(book, note="rest reply"),
        "reply_to": {"user_id": str(a0.user_id), "annotation_id": parent["id"]},
    }
    response = client.post(
        f"/v1/books/{book['id']}/annotations", headers=a1.headers, json=body
    )
    assert response.status_code == 201, response.text
    assert response.json()["reply_to"]["annotation_id"] == parent["id"]


def test_reply_to_rejected_on_bookmark_and_ink(client, tenants, epub_factory):
    a0, a1, book, parent = set_up(client, tenants, epub_factory)
    bookmark = reply_op(book, a0.user_id, parent["id"], kind="bookmark", title="b")
    bookmark["fields"].pop("note")
    ink = reply_op(
        book,
        a0.user_id,
        parent["id"],
        kind="ink",
        color="#ff0000",
        strokes=[[0, 0, 10, 10]],
        width=0.01,
        layout={"aspect_ratio": 1.0, "font_size": 16, "layout_id": "x"},
    )
    ink["fields"].pop("note")
    ink["fields"]["locator"]["locations"] = {"progression": 0.1}
    for op in (bookmark, ink):
        rejected(push(client, a1, op))
    assert own_feed(client, a1) == {}
    # The ink and bookmark ops are otherwise valid: only reply_to is refused.
    for op in (bookmark, ink):
        del op["fields"]["reply_to"]
        applied(push(client, a1, op))


def test_half_set_and_malformed_reply_to_rejected(client, tenants, epub_factory):
    a0, a1, book, parent = set_up(client, tenants, epub_factory)
    for bad in (
        {"user_id": str(a0.user_id)},
        {"annotation_id": parent["id"]},
        {"user_id": "nope", "annotation_id": parent["id"]},
        {"user_id": str(a0.user_id), "annotation_id": parent["id"], "x": 1},
    ):
        op = annotation_op(book, note="x")
        op["fields"]["reply_to"] = bad
        rejected(push(client, a1, op))
    assert own_feed(client, a1) == {}


def test_check_constraint_rejects_half_set_row(client, db_engine, tenants):
    with Session(db_engine) as session:
        session.execute(
            text("INSERT INTO books (id, tenant_id, rev) VALUES (:b, :t, 1)"),
            {"b": (book := uuid4()), "t": tenants.a0.tenant_id},
        )
        session.add(
            Annotation(
                user_id=tenants.a0.user_id,
                id=uuid4(),
                book_id=book,
                kind="note",
                rev=1,
                reply_to_user_id=uuid4(),
                field_meta={},
            )
        )
        try:
            session.flush()
        except IntegrityError:
            session.rollback()
        else:
            raise AssertionError("half-set reply_to accepted")


def test_reply_to_immutable_but_omit_and_same_value_preserve(
    client, tenants, epub_factory
):
    a0, a1, book, parent = set_up(client, tenants, epub_factory)
    reply = reply_op(book, a0.user_id, parent["id"])
    applied(push(client, a1, reply))
    rev = own_feed(client, a1)[reply["id"]]["rev"]
    expected = {"user_id": str(a0.user_id), "annotation_id": parent["id"]}

    def update(fields, base=None):
        return {
            "op_id": str(uuid4()),
            "type": "annotation",
            "action": "upsert",
            "id": reply["id"],
            "base_rev": base or rev,
            "fields": fields,
        }

    # Omitting it (older client) edits the note and preserves reply_to.
    applied(push(client, a1, update({"note": "edited"})))
    data = own_feed(client, a1)[reply["id"]]["data"]
    assert data["note"] == "edited" and data["reply_to"] == expected
    rev = own_feed(client, a1)[reply["id"]]["rev"]
    # Same value is fine.
    applied(push(client, a1, update({"reply_to": expected, "note": "again"})))
    rev = own_feed(client, a1)[reply["id"]]["rev"]
    # Changing or clearing it is rejected, and nothing changes.
    other = {"user_id": str(a0.user_id), "annotation_id": str(uuid4())}
    for value in (other, None):
        rejected(push(client, a1, update({"reply_to": value})))
    assert own_feed(client, a1)[reply["id"]]["data"]["reply_to"] == expected
    # A plain highlight cannot gain a reply_to later.
    plain = annotation_op(book, note="plain")
    applied(push(client, a1, plain))
    gain = {**update({"reply_to": expected}), "id": plain["id"]}
    gain["base_rev"] = own_feed(client, a1)[plain["id"]]["rev"]
    rejected(push(client, a1, gain))
    # null on a row that has none is fine.
    nul = {
        **update({"reply_to": None}),
        "id": plain["id"],
        "base_rev": gain["base_rev"],
    }
    applied(push(client, a1, nul))


def test_old_client_without_reply_to_gets_null(client, tenants, epub_factory):
    a0, a1, book, parent = set_up(client, tenants, epub_factory)
    assert own_feed(client, a0)[parent["id"]]["data"]["reply_to"] is None


def test_tombstone_nulls_reply_to_and_deleted_parent_still_syncs(
    client, db_engine, tenants, epub_factory
):
    a0, a1, book, parent = set_up(client, tenants, epub_factory)
    reply = reply_op(book, a0.user_id, parent["id"])
    applied(push(client, a1, reply))
    # The parent is deleted; the reply survives and still syncs.
    delete = {
        "op_id": str(uuid4()),
        "type": "annotation",
        "action": "delete",
        "id": parent["id"],
        "base_rev": 1,
    }
    applied(push(client, a0, delete))
    kept = own_feed(client, a1)[reply["id"]]["data"]
    assert kept["reply_to"]["annotation_id"] == parent["id"]
    changes, _ = team_drain(client, a0)
    assert next(c for c in changes if c["id"] == reply["id"])["data"]["reply_to"]

    delete["id"], delete["op_id"] = reply["id"], str(uuid4())
    delete["base_rev"] = own_feed(client, a1)[reply["id"]]["rev"]
    applied(push(client, a1, delete))
    gone = own_feed(client, a1)[reply["id"]]
    assert gone["deleted"] and "reply_to" not in gone["data"]
    with Session(db_engine) as session:
        row = session.get(Annotation, (a1.user_id, reply["id"]))
        assert row.reply_to_user_id is None and row.reply_to_annotation_id is None


def test_migration_up_down(db_engine):
    config = Config(str(ALEMBIC_INI))
    config.set_main_option(
        "sqlalchemy.url",
        db_engine.url.render_as_string(hide_password=False).replace("%", "%%"),
    )

    def columns():
        with db_engine.connect() as c:
            return {
                r[0]
                for r in c.execute(
                    text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = 'annotations'"
                    )
                )
            }

    command.downgrade(config, "0018_book_added_by")
    try:
        assert not {"reply_to_user_id", "reply_to_annotation_id"} & columns()
    finally:
        command.upgrade(config, "head")
    assert {"reply_to_user_id", "reply_to_annotation_id"} <= columns()


def test_web_marks_replies(client, tenants, epub_factory, db_engine):
    from booksync.web.reading import annotations as web_annotations

    a0, a1, book, parent = set_up(client, tenants, epub_factory)
    reply = reply_op(book, a0.user_id, parent["id"])
    applied(push(client, a1, reply))
    orphan = reply_op(book, a0.user_id, uuid4())
    applied(push(client, a1, orphan))
    from uuid import UUID

    with Session(db_engine) as session:
        items = {
            i["id"]: i
            for i in web_annotations(
                session, tenants.alpha, a1.user_id, book_id=UUID(book["id"])
            )["items"]
        }
    assert items[reply["id"]]["reply_parent"] == "a0"
    assert items[orphan["id"]]["reply_parent"] is None
    assert items[orphan["id"]]["reply_to"] is not None
    assert items[parent["id"]]["reply_to"] is None
