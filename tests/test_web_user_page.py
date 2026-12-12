"""The per-user reading page (task 43): access, visibility, numbers, links."""

import re
from datetime import UTC, date, datetime, timedelta
from html import unescape
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, update
from sqlalchemy.orm import Session
from test_web import Browser, make_web, upload
from test_web import users as users_fixture
from test_web import web as web_fixture

from booksync import reading_stats
from booksync.models import (
    Book,
    BookState,
    Device,
    Position,
    ReadingSession,
    User,
    UserPref,
)

users = users_fixture
web = web_fixture
NOW = datetime(2026, 12, 12, 20, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    monkeypatch.setattr(reading_stats, "utcnow", lambda: NOW)


def ids(db_engine) -> dict[str, UUID]:
    with Session(db_engine) as session:
        return {u.username: u.id for u in session.scalars(select(User))}


def device_of(session: Session, user_id: UUID) -> UUID:
    found = session.scalar(select(Device.id).where(Device.user_id == user_id))
    if found:
        return found
    device = Device(user_id=user_id, name="Phone", platform="ios")
    session.add(device)
    session.flush()
    return device.id


def read(db_engine, username, book_id, when, seconds=3600, pages=30.0):
    with Session(db_engine) as session:
        user_id = ids(db_engine)[username]
        session.add(
            ReadingSession(
                user_id=user_id,
                id=uuid4(),
                book_id=UUID(str(book_id)),
                device_id=device_of(session, user_id),
                client_started_at=when,
                duration_s=seconds,
                start_progression=0.1,
                end_progression=0.2,
                pages=pages,
                payload_hash=b"\0" * 32,
            )
        )
        session.commit()


def state(db_engine, username, book_id, **values):
    with Session(db_engine) as session:
        session.add(
            BookState(
                user_id=ids(db_engine)[username],
                book_id=UUID(str(book_id)),
                rev=1,
                **values,
            )
        )
        session.commit()


def progress(db_engine, username, book_id, value):
    with Session(db_engine) as session:
        session.add(
            Position(
                user_id=ids(db_engine)[username],
                book_id=UUID(str(book_id)),
                rev=1,
                locator={"href": "c.xhtml"},
                total_progression=value,
            )
        )
        session.commit()


def text_of(response) -> str:
    return unescape(re.sub(r"<[^>]+>", " ", response.text))


@pytest.fixture
def scene(web, epub_factory, db_engine):
    """eli reads one book and finished one; sara has nothing yet."""
    now_book = upload(web, epub_factory, "Now Reading Book")
    done_book = upload(web, epub_factory, "Finished Book")
    state(db_engine, "eli", now_book, status="reading", started_at=date(2026, 12, 1))
    state(
        db_engine,
        "eli",
        done_book,
        status="finished",
        started_at=date(2026, 11, 1),
        finished_at=date(2026, 11, 20),
        rating=4.5,
    )
    progress(db_engine, "eli", now_book, 0.4)
    read(db_engine, "eli", now_book, NOW - timedelta(hours=2))  # today, 1 h, 30 pp
    read(db_engine, "eli", now_book, NOW - timedelta(days=1, hours=2))
    return {"now": now_book, "done": done_book}


def page(browser: Browser, db_engine, username: str):
    return browser.get(f"/web/u/{ids(db_engine)[username]}")


def test_own_page_shows_reading_finished_and_rounded_stats(
    web,
    scene,
    db_engine,
):
    response = page(web, db_engine, "eli")
    assert response.status_code == 200
    body = text_of(response)
    assert "Currently reading" in body and "Now Reading Book" in body
    assert "40%" in body
    assert "Finished Book" in body and "2026-11-20" in body and "4.5" in body
    # two 1 h sessions: this week (Mon 7th) and month/year; rounded for display
    assert "about 2 h" in body
    assert "~60 pages" in body
    assert "2 days" in body  # current streak
    assert f'href="/web/books/{scene["now"]}"' in response.text
    assert "1 of" not in body  # no goal set, no goal line


def test_goal_and_books_finished_this_year(web, scene, db_engine):
    with Session(db_engine) as session:
        uid = ids(db_engine)["eli"]
        session.add(
            UserPref(
                user_id=uid,
                scope="global",
                key="goals.books_per_year",
                value=24,
                device_id=device_of(session, uid),
                rev=1,
                updated_at=NOW,
            )
        )
        session.commit()
    body = text_of(page(web, db_engine, "eli"))
    assert "1 of 24 books" in body


def test_teammate_sees_page_but_no_other_users_data(
    web,
    scene,
    db_engine,
    epub_factory,
):
    sara = make_web(web.http, "sara")
    sara_book = upload(sara, epub_factory, "Sara Only Read")
    state(db_engine, "sara", sara_book, status="reading")
    read(db_engine, "sara", sara_book, NOW - timedelta(hours=1), 1800, 10.0)
    response = page(web, db_engine, "sara")  # eli views sara
    assert response.status_code == 200
    body = text_of(response)
    assert "Sara Only Read" in body
    assert "Now Reading Book" not in body and "about 2 h" not in body
    assert "about 30 min" in body and "~10 pages" in body


def test_empty_state(web, scene, db_engine):
    response = page(web, db_engine, "sara")
    assert response.status_code == 200
    body = text_of(response)
    assert "Nothing in progress" in body
    assert "No finished books yet" in body
    assert "No reading time yet" in body


def test_non_teammate_and_unknown_get_404(web, scene, db_engine):
    mallory = make_web(web.http, "mallory")
    assert page(mallory, db_engine, "eli").status_code == 404
    assert page(web, db_engine, "mallory").status_code == 404
    assert web.get(f"/web/u/{uuid4()}").status_code == 404
    # a 404 reveals nothing about the user's data
    assert "Now Reading Book" not in page(mallory, db_engine, "eli").text


def test_teammate_not_sharing_or_disabled_is_404_but_own_page_works(
    web,
    scene,
    db_engine,
):
    with Session(db_engine) as session:
        session.execute(
            update(User).where(User.username == "sara").values(share_with_team=False)
        )
        session.commit()
    assert page(web, db_engine, "sara").status_code == 404
    sara = make_web(web.http, "sara")
    assert page(sara, db_engine, "sara").status_code == 200
    assert page(sara, db_engine, "eli").status_code == 200  # eli shares
    with Session(db_engine) as session:
        session.execute(
            update(User)
            .where(User.username == "sara")
            .values(share_with_team=True, disabled_at=NOW)
        )
        session.commit()
    assert page(web, db_engine, "sara").status_code == 404


def test_unshared_titles_hidden_and_counted(
    web,
    scene,
    db_engine,
    epub_factory,
):
    mallory = make_web(web.http, "mallory")
    foreign = upload(mallory, epub_factory, "Foreign Secret Title")
    other = upload(mallory, epub_factory, "Another Foreign Title")
    with Session(db_engine) as session:
        # sara kept history on books of a tenant she is no longer part of
        uid = ids(db_engine)["sara"]
        for book_id, status in ((foreign, "reading"), (other, "finished")):
            session.add(
                BookState(
                    user_id=uid,
                    book_id=UUID(book_id),
                    rev=1,
                    status=status,
                    finished_at=date(2026, 12, 3) if status == "finished" else None,
                )
            )
        session.commit()
    read(db_engine, "sara", foreign, NOW - timedelta(hours=1), 1800, 10.0)
    response = page(web, db_engine, "sara")
    assert response.status_code == 200
    assert "Foreign Secret Title" not in response.text
    assert "Another Foreign Title" not in response.text
    assert str(foreign) not in response.text and str(other) not in response.text
    body = text_of(response)
    assert "2 other books" in body
    assert "about 30 min" in body  # aggregates still count


def test_removed_and_purged_books(web, scene, db_engine):
    with Session(db_engine) as session:
        session.execute(
            update(Book).where(Book.id == UUID(scene["done"])).values(purged_at=NOW)
        )
        session.commit()
    body = text_of(page(web, db_engine, "eli"))
    assert "Finished Book" not in body
    assert "other book" not in body  # purged books count for nothing


def test_titles_are_escaped(web, epub_factory, db_engine):
    book = upload(web, epub_factory, "<script>alert(1)</script>")
    state(db_engine, "eli", book, status="reading")
    response = page(web, db_engine, "eli")
    assert "<script>alert(1)" not in response.text
    assert "&lt;script&gt;" in response.text


def test_anonymous_cannot_view(web, scene, db_engine):
    anon = Browser(web.app)
    response = anon.get(f"/web/u/{ids(db_engine)['eli']}")
    assert response.status_code == 303
    assert response.headers["location"].endswith("/login")
    assert "Now Reading Book" not in response.text


def test_library_initials_and_team_page_link_to_user_page(
    web,
    scene,
    db_engine,
):
    progress(db_engine, "sara", scene["now"], 0.3)
    library = web.get("/web/books").text
    for name in ("eli", "sara"):
        assert f'href="/web/u/{ids(db_engine)[name]}"' in library
    team = web.get("/web/team").text
    for name in ("eli", "sara"):
        assert f'href="/web/u/{ids(db_engine)[name]}"' in team


def test_team_page_does_not_link_members_who_do_not_share(
    web,
    scene,
    db_engine,
):
    with Session(db_engine) as session:
        session.execute(
            update(User).where(User.username == "sara").values(share_with_team=False)
        )
        session.commit()
    team = web.get("/web/team").text
    assert f'href="/web/u/{ids(db_engine)["sara"]}"' not in team
    assert f'href="/web/u/{ids(db_engine)["eli"]}"' in team


def test_page_is_phone_friendly(web, scene, db_engine):
    assert 'name="viewport"' in page(web, db_engine, "eli").text


@pytest.mark.parametrize(
    ("seconds", "text"),
    [
        (0, "none"),
        (45, "under a minute"),
        (90, "about 5 min"),
        (1800, "about 30 min"),
        (3600, "about 1 h"),
        (5400, "about 1.5 h"),
        (4 * 3600 + 600, "about 4 h"),
        (13 * 3600, "about 13 h"),
    ],
)
def test_time_rounding(seconds, text):
    from booksync.web.user_page import approx_time

    assert approx_time(seconds) == text


@pytest.mark.parametrize(
    ("pages", "text"),
    [(0, "no pages"), (1.2, "~1 page"), (30, "~30 pages"), (118, "~120 pages")],
)
def test_page_rounding(pages, text):
    from booksync.web.user_page import approx_pages

    assert approx_pages(pages) == text
