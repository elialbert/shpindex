"""Task 0048: books record who added them; the feed exposes it additively."""

from uuid import UUID, uuid4

from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.orm import Session
from test_migrations import ALEMBIC_INI
from test_sync import pull, upload
from test_tenants import tenants

from booksync.models import Book, Tenant
from booksync.tenants import remove_member

tenants = tenants


def feed_book(client, reader, book_id):
    changes = []
    cursor = None
    while True:
        page = pull(client, reader, **({"cursor": cursor} if cursor else {}))
        changes += page["changes"]
        cursor = page["cursor"]
        if not page["has_more"]:
            break
    return next(
        (c for c in changes if c["type"] == "book" and c["id"] == book_id), None
    )


def test_upload_records_adder_in_feed_and_rest(client, tenants, epub_factory):
    a0, a1 = tenants.a0, tenants.a1
    book = upload(client, a0, epub_factory, "Added")
    expected = {"user_id": str(a0.user_id), "username": "a0"}
    assert book["added_by"] == expected
    assert feed_book(client, a0, book["id"])["data"]["added_by"] == expected
    # A teammate sees who added it.
    assert feed_book(client, a1, book["id"])["data"]["added_by"] == expected
    listing = client.get("/v1/books", headers=a1.headers).json()["items"]
    assert [b["added_by"] for b in listing] == [expected]


def test_reupload_by_teammate_keeps_original_adder(client, tenants, epub_factory):
    a0, a1 = tenants.a0, tenants.a1
    book = upload(client, a0, epub_factory, "Twice")
    response = client.post(
        "/v1/books",
        headers=a1.headers,
        files={"file": ("book.epub", epub_factory("Twice"), "application/epub+zip")},
    )
    assert response.status_code == 200
    again = response.json()["book"]
    assert again["id"] == book["id"]
    assert again["added_by"] == {"user_id": str(a0.user_id), "username": "a0"}


def test_legacy_row_without_adder_is_null(client, db_engine, tenants, epub_factory):
    a0 = tenants.a0
    book = upload(client, a0, epub_factory, "Legacy")
    with Session(db_engine) as session:
        session.execute(text("UPDATE books SET added_by_user_id = NULL"))
        session.commit()
    assert feed_book(client, a0, book["id"])["data"]["added_by"] is None


def test_adder_is_never_exposed_across_tenants(client, tenants, epub_factory):
    a0, b0 = tenants.a0, tenants.b0
    book = upload(client, a0, epub_factory, "Alpha secret")
    own = upload(client, b0, epub_factory, "Beta own")
    assert own["added_by"]["username"] == "b0"
    changes = pull(client, b0)["changes"]
    assert all(c["id"] != book["id"] for c in changes)
    assert str(a0.user_id) not in str(changes) and "Alpha" not in str(changes)


def test_adder_who_left_the_tenant_is_null(client, db_engine, tenants, epub_factory):
    a0, a1 = tenants.a0, tenants.a1
    book = upload(client, a1, epub_factory, "Leaver's")
    with Session(db_engine) as session:
        remove_member(session, session.get(Tenant, tenants.alpha), a1.user_id)
        session.commit()
    # The username of someone no longer on the team is not exposed.
    assert feed_book(client, a0, book["id"])["data"]["added_by"] is None
    with Session(db_engine) as session:
        row = session.get(Book, UUID(book["id"]))
        assert row.added_by_user_id == a1.user_id


def test_backfill_only_where_unambiguous(db_engine):
    config = Config(str(ALEMBIC_INI))
    config.set_main_option(
        "sqlalchemy.url",
        db_engine.url.render_as_string(hide_password=False).replace("%", "%%"),
    )
    names = ("solo", "team", "left", "elsewhere", "u_solo", "u_t1", "u_t2")
    ids = {name: uuid4() for name in (*names, "u_l1", "u_l2", "b_solo", "b_team")}
    ids["b_left"] = uuid4()
    command.downgrade(config, "0017_diagnostics_kinds")
    try:
        with db_engine.begin() as c:
            for t in ("solo", "team", "left", "elsewhere"):
                c.execute(
                    text(
                        "INSERT INTO tenants (id, name, team_reseed_epoch) "
                        "VALUES (:id, :n, 1)"
                    ),
                    {"id": ids[t], "n": t},
                )
            for key, tenant in (
                ("u_solo", "solo"),
                ("u_t1", "team"),
                ("u_t2", "team"),
                ("u_l1", "left"),
                ("u_l2", "elsewhere"),
            ):
                c.execute(
                    text(
                        "INSERT INTO users (id, tenant_id, username, password_hash) "
                        "VALUES (:id, :t, :n, 'x')"
                    ),
                    {"id": ids[key], "t": ids[tenant], "n": key},
                )
            # u_l2 left "left" earlier: its remaining member is not the sole author.
            c.execute(
                text(
                    "INSERT INTO team_visibility_tombstones "
                    "(tenant_id, user_id, rev) VALUES (:t, :u, 1)"
                ),
                {"t": ids["left"], "u": ids["u_l2"]},
            )
            for key, tenant in (
                ("b_solo", "solo"),
                ("b_team", "team"),
                ("b_left", "left"),
            ):
                c.execute(
                    text("INSERT INTO books (id, tenant_id, rev) VALUES (:id, :t, 1)"),
                    {"id": ids[key], "t": ids[tenant]},
                )
        command.upgrade(config, "head")
        with db_engine.connect() as c:
            got = {
                row.id: row.added_by_user_id
                for row in c.execute(text("SELECT id, added_by_user_id FROM books"))
            }
        assert got[ids["b_solo"]] == ids["u_solo"]
        assert got[ids["b_team"]] is None
        assert got[ids["b_left"]] is None
    finally:
        command.upgrade(config, "head")


def test_migration_round_trips(db_engine):
    config = Config(str(ALEMBIC_INI))
    config.set_main_option(
        "sqlalchemy.url",
        db_engine.url.render_as_string(hide_password=False).replace("%", "%%"),
    )
    command.downgrade(config, "0017_diagnostics_kinds")
    try:
        with db_engine.connect() as c:
            cols = {
                r[0]
                for r in c.execute(
                    text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = 'books'"
                    )
                )
            }
        assert "added_by_user_id" not in cols
    finally:
        command.upgrade(config, "head")
    with db_engine.connect() as c:
        assert (
            c.execute(
                text(
                    "SELECT is_nullable FROM information_schema.columns "
                    "WHERE table_name='books' AND column_name='added_by_user_id'"
                )
            ).scalar()
            == "YES"
        )
