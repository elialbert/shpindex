from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, update
from sqlalchemy.orm import Session
from test_sync import readers as sync_readers
from test_sync import upload
from test_tenants import tenants as tenant_fixture

from booksync import reading_stats
from booksync.models import Book, BookFile, BookState, ReadingSession, UserPref

readers = sync_readers
tenants = tenant_fixture
NOW = datetime(2026, 12, 12, 20, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    monkeypatch.setattr(reading_stats, "utcnow", lambda: NOW)


def seed(db_engine, reader, book, when, seconds=600, pages=None):
    if isinstance(when, str):
        when = datetime.fromisoformat(when.replace("Z", "+00:00"))
    with Session(db_engine) as s:
        s.add(
            ReadingSession(
                user_id=reader.user_id,
                id=uuid4(),
                book_id=UUID(book["id"]),
                device_id=reader.device_id,
                client_started_at=when,
                duration_s=seconds,
                start_progression=0.1,
                end_progression=0.2,
                pages=pages,
                payload_hash=b"\0" * 32,
            )
        )
        s.commit()


def set_book(db_engine, book, **values):
    with Session(db_engine) as s:
        s.execute(update(Book).where(Book.id == book["id"]).values(**values))
        s.commit()


def stats(client, reader, expect=200, **params):
    params = {"from": "2026-12-01", "to": "2026-12-12", **params}
    response = client.get("/v1/stats", headers=reader.headers, params=params)
    assert response.status_code == expect, response.text
    return response.json()


def by_key(body):
    return {b["key"]: b for b in body["buckets"]}


def test_empty_range_has_all_empty_buckets(client, readers):
    body = stats(client, readers[0], to="2026-12-03")
    assert [b["key"] for b in body["buckets"]] == [
        "2026-12-01",
        "2026-12-02",
        "2026-12-03",
    ]
    assert all(b["seconds"] == b["sessions"] == 0 for b in body["buckets"])
    assert body["totals"] == {
        "seconds": 0,
        "sessions": 0,
        "pages": 0.0,
        "books_started": 0,
        "books_finished": 0,
        "active_days": 0,
        "books_read": 0,
    }
    assert body["streaks"]["current"] == {"days": 0, "start": None, "end": None}
    assert body["top_authors"] == [] and body["top_tags"] == []
    assert body["goals"] == {"books_per_year": None}
    assert body["as_of"] == "2026-12-12" and body["tz"] == "UTC"
    assert body["group"] == "day"


def test_timezone_boundary_moves_session_to_local_day(
    client, db_engine, readers, epub_factory
):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    # 03:30 UTC on the 5th is the evening of the 4th in Los Angeles.
    seed(db_engine, reader, book, "2026-12-05T03:30:00Z", seconds=900, pages=3)
    utc = by_key(stats(client, reader))
    assert utc["2026-12-05"]["seconds"] == 900 and utc["2026-12-04"]["seconds"] == 0
    la = by_key(stats(client, reader, tz="America/Los_Angeles"))
    assert la["2026-12-04"]["seconds"] == 900 and la["2026-12-05"]["seconds"] == 0
    tokyo = by_key(stats(client, reader, tz="Asia/Tokyo"))
    assert tokyo["2026-12-05"]["seconds"] == 900


def test_range_edges_are_read_in_tz(client, db_engine, readers, epub_factory):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    seed(db_engine, reader, book, "2026-12-01T05:00:00Z")  # Nov 30 in LA
    seed(db_engine, reader, book, "2026-12-13T07:00:00Z")  # Dec 12 in LA
    body = stats(client, reader, tz="America/Los_Angeles")
    assert body["totals"]["sessions"] == 1
    assert by_key(body)["2026-12-12"]["sessions"] == 1


def test_dst_transition_days(client, db_engine, readers, epub_factory):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    # US spring-forward 2026-03-08: 02:00 PST becomes 03:00 PDT.
    seed(db_engine, reader, book, "2026-03-08T09:59:00Z", seconds=100)  # 01:59 PST
    seed(db_engine, reader, book, "2026-03-08T10:00:00Z", seconds=200)  # 03:00 PDT
    seed(db_engine, reader, book, "2026-03-09T06:59:00Z", seconds=400)  # Mar 8 23:59
    seed(db_engine, reader, book, "2026-03-09T07:00:00Z", seconds=800)  # Mar 9 00:00
    body = stats(
        client,
        readers[0],
        **{"from": "2026-03-07", "to": "2026-03-10", "tz": "America/Los_Angeles"},
    )
    days = by_key(body)
    assert days["2026-03-08"]["seconds"] == 700
    assert days["2026-03-09"]["seconds"] == 800
    assert days["2026-03-07"]["seconds"] == 0
    # Fall back 2026-11-01: the repeated 01:00 hour is all one local day.
    seed(db_engine, reader, book, "2026-11-01T08:30:00Z", seconds=10)  # 01:30 PDT
    seed(db_engine, reader, book, "2026-11-01T09:30:00Z", seconds=20)  # 01:30 PST
    body = stats(
        client,
        reader,
        **{"from": "2026-10-31", "to": "2026-11-02", "tz": "America/Los_Angeles"},
    )
    assert by_key(body)["2026-11-01"]["seconds"] == 30


def test_grouping_keys_and_partial_buckets(client, db_engine, readers, epub_factory):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    seed(db_engine, reader, book, "2026-11-04T10:00:00Z", seconds=60, pages=1.25)
    seed(db_engine, reader, book, "2026-11-30T10:00:00Z", seconds=120, pages=1.25)
    seed(db_engine, reader, book, "2026-10-31T10:00:00Z", seconds=999)  # outside
    week = stats(
        client, reader, **{"from": "2026-11-01", "to": "2026-11-30"}, group="week"
    )
    assert [b["key"] for b in week["buckets"]] == [
        "2026-W44",
        "2026-W45",
        "2026-W46",
        "2026-W47",
        "2026-W48",
        "2026-W49",
    ]
    assert week["buckets"][0]["start"] == "2026-10-26"  # true Monday, before `from`
    assert week["buckets"][0]["seconds"] == 0  # the Oct 31 session is out of range
    assert week["buckets"][1]["seconds"] == 60
    assert week["buckets"][5]["seconds"] == 120
    assert week["totals"]["seconds"] == 180
    assert week["totals"]["pages"] == 2.5
    month = stats(
        client, reader, **{"from": "2026-10-15", "to": "2026-12-12"}, group="month"
    )
    assert [b["key"] for b in month["buckets"]] == ["2026-10", "2026-11", "2026-12"]
    assert month["buckets"][0]["start"] == "2026-10-01"
    assert month["buckets"][0]["seconds"] == 999
    assert month["buckets"][1]["seconds"] == 180
    year = stats(
        client, reader, **{"from": "2025-12-30", "to": "2026-12-12"}, group="year"
    )
    assert [b["key"] for b in year["buckets"]] == ["2025", "2026"]
    assert year["buckets"][1]["sessions"] == 3


def test_iso_week_year_boundary(client, db_engine, readers, epub_factory):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    seed(db_engine, reader, book, "2026-12-31T10:00:00Z", seconds=5)
    body = stats(
        client, reader, **{"from": "2026-12-28", "to": "2027-01-03"}, group="week"
    )
    assert [b["key"] for b in body["buckets"]] == ["2026-W53"]
    assert body["totals"]["seconds"] == 5


def days_back(n):
    return (NOW - timedelta(days=n)).replace(hour=10)


def test_streaks_current_longest_and_tie(client, db_engine, readers, epub_factory):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    # Run A: 2026-11-01..03 (3 days). Run B: 2026-11-10..12 (3 days, later).
    for day in (1, 2, 3, 10, 11, 12):
        seed(db_engine, reader, book, f"2026-11-{day:02d}T10:00:00Z", seconds=60)
    # Run C ends yesterday (as_of is 12-12): 12-10 and 12-11.
    for day in (10, 11):
        seed(db_engine, reader, book, f"2026-12-{day:02d}T10:00:00Z", seconds=300)
    # A day of only short sessions does not qualify.
    seed(db_engine, reader, book, "2026-12-12T10:00:00Z", seconds=59)
    body = stats(client, reader, **{"from": "2026-12-12", "to": "2026-12-12"})
    assert body["streaks"]["longest"] == {
        "days": 3,
        "start": "2026-11-01",
        "end": "2026-11-03",
    }
    assert body["streaks"]["current"] == {
        "days": 2,
        "start": "2026-12-10",
        "end": "2026-12-11",
    }
    assert body["totals"]["active_days"] == 0  # 59 s is not qualifying
    assert body["totals"]["seconds"] == 59
    # Qualifying today extends the run.
    seed(db_engine, reader, book, "2026-12-12T11:00:00Z", seconds=60)
    body = stats(client, reader, **{"from": "2026-12-12", "to": "2026-12-12"})
    assert body["streaks"]["current"]["days"] == 3
    assert body["streaks"]["current"]["end"] == "2026-12-12"
    assert body["totals"]["active_days"] == 1


def test_streak_broken_when_gap_before_yesterday(
    client, db_engine, readers, epub_factory
):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    seed(db_engine, reader, book, "2026-12-09T10:00:00Z")
    body = stats(client, reader)
    assert body["streaks"]["current"] == {"days": 0, "start": None, "end": None}
    assert body["streaks"]["longest"]["days"] == 1


def test_streaks_use_tz_and_ignore_requested_range(
    client, db_engine, readers, epub_factory
):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    # as_of in Tokyo is already 2026-12-13 at 20:00 UTC.
    seed(db_engine, reader, book, "2026-12-12T10:00:00Z")
    body = stats(
        client, reader, tz="Asia/Tokyo", **{"from": "2026-01-01", "to": "2026-01-02"}
    )
    assert body["as_of"] == "2026-12-13"
    assert body["streaks"]["current"]["end"] == "2026-12-12"
    assert body["totals"]["sessions"] == 0


def test_top_authors_and_tags(client, db_engine, readers, epub_factory):
    reader = readers[0]
    one = upload(client, reader, epub_factory, "One")
    two = upload(client, reader, epub_factory, "Two")
    set_book(
        db_engine,
        one,
        authors=[
            {"name": "Ursula Le Guin", "role": None},
            {"name": "Some Editor", "role": "edt"},
        ],
        tags=["SciFi", "fantasy"],
    )
    set_book(
        db_engine,
        two,
        authors=[{"name": "URSULA LE GUIN", "role": "aut"}],
        tags=["scifi"],
    )
    seed(db_engine, reader, one, "2026-12-02T10:00:00Z", seconds=100)
    seed(db_engine, reader, two, "2026-12-03T10:00:00Z", seconds=50)
    body = stats(client, reader)
    assert body["top_authors"] == [
        {"name": "URSULA LE GUIN", "seconds": 150, "books": 2}
    ]
    assert body["top_tags"] == [
        {"name": "SciFi", "seconds": 150, "books": 2},
        {"name": "fantasy", "seconds": 100, "books": 1},
    ]


def test_ranking_ties_and_top_ten(client, db_engine, readers, epub_factory):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    set_book(db_engine, book, tags=[f"t{i:02d}" for i in range(12)], authors=[])
    seed(db_engine, reader, book, "2026-12-02T10:00:00Z", seconds=10)
    body = stats(client, reader)
    assert [t["name"] for t in body["top_tags"]] == [f"t{i:02d}" for i in range(10)]
    assert body["top_authors"] == []


def test_rankings_exclude_books_outside_tenant_but_totals_count(
    client, db_engine, readers, epub_factory
):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    set_book(db_engine, book, tags=["x"])
    seed(db_engine, reader, book, "2026-12-02T10:00:00Z", seconds=77)
    with Session(db_engine) as s:
        from booksync.models import Tenant

        other = Tenant(name="elsewhere", team_reseed_epoch=1)
        s.add(other)
        s.flush()
        s.execute(delete(BookFile).where(BookFile.book_id == book["id"]))
        s.execute(update(Book).where(Book.id == book["id"]).values(tenant_id=other.id))
        s.commit()
    body = stats(client, reader)
    assert body["totals"]["seconds"] == 77
    assert body["totals"]["books_read"] == 1
    assert body["top_tags"] == []


def test_books_started_and_finished(client, db_engine, readers, epub_factory):
    reader = readers[0]
    books = [upload(client, reader, epub_factory, f"B{i}") for i in range(5)]
    rows = [
        ("reading", date(2026, 12, 2), None),
        (None, date(2026, 12, 3), None),
        ("want", date(2026, 12, 4), None),
        ("finished", date(2026, 12, 2), date(2026, 12, 9)),
        ("dnf", date(2026, 11, 20), date(2026, 12, 5)),
    ]
    with Session(db_engine) as s:
        for book, (status, started, finished) in zip(books, rows, strict=True):
            s.add(
                BookState(
                    user_id=reader.user_id,
                    book_id=UUID(book["id"]),
                    favorite=False,
                    status=status,
                    started_at=started,
                    finished_at=finished,
                    rev=1,
                    field_meta={},
                )
            )
        s.commit()
    body = stats(client, reader)
    assert body["totals"]["books_started"] == 3
    assert body["totals"]["books_finished"] == 1
    assert by_key(body)["2026-12-09"]["books_finished"] == 1
    assert by_key(body)["2026-12-04"]["books_started"] == 0
    # The state dates ignore tz.
    la = stats(client, reader, tz="Pacific/Kiritimati")
    assert la["totals"]["books_started"] == 3


def test_tombstoned_state_not_counted(client, db_engine, readers, epub_factory):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    with Session(db_engine) as s:
        s.add(
            BookState(
                user_id=reader.user_id,
                book_id=UUID(book["id"]),
                favorite=False,
                status="finished",
                started_at=date(2026, 12, 2),
                finished_at=date(2026, 12, 3),
                deleted_at=NOW,
                rev=1,
                field_meta={},
            )
        )
        s.commit()
    totals = stats(client, reader)["totals"]
    assert totals["books_started"] == totals["books_finished"] == 0


def test_goal_echoed(client, db_engine, readers):
    reader = readers[0]
    with Session(db_engine) as s:
        s.add(
            UserPref(
                user_id=reader.user_id,
                scope="global",
                key="goals.books_per_year",
                value=24,
                device_id=reader.device_id,
                rev=1,
                updated_at=NOW,
            )
        )
        s.commit()
    assert stats(client, reader)["goals"] == {"books_per_year": 24}
    assert stats(client, readers[2])["goals"] == {"books_per_year": None}


@pytest.mark.parametrize(
    "params",
    [
        {"from": "2026-12-05", "to": "2026-12-04"},
        {"from": "2026-12-32"},
        {"from": "20261201"},
        {"to": "2026-1-1"},
        {"from": "1899-12-31"},
        {"to": "2201-01-01"},
        {"group": "hour"},
        {"group": "Day"},
        {"tz": "+02:00"},
        {"tz": "Mars/Base"},
        {"tz": "../etc/passwd"},
        {"tz": ""},
        {"tz": "A" * 200},
    ],
)
def test_bad_params_are_422(client, readers, params):
    stats(client, readers[0], expect=422, **params)


def test_missing_required_params(client, readers):
    for missing in ("from", "to"):
        params = {"from": "2026-12-01", "to": "2026-12-02"}
        del params[missing]
        response = client.get("/v1/stats", headers=readers[0].headers, params=params)
        assert response.status_code == 422
        assert response.json()["errors"][0]["path"] == missing


def test_range_limit(client, readers):
    # 1827 days inclusive is allowed, 1828 is not.
    start = date(2021, 1, 1)
    ok = start + timedelta(days=1826)
    assert stats(
        client,
        readers[0],
        group="year",
        **{"from": start.isoformat(), "to": ok.isoformat()},
    )
    bad = stats(
        client,
        readers[0],
        expect=422,
        **{"from": start.isoformat(), "to": (ok + timedelta(days=1)).isoformat()},
    )
    assert bad["errors"] == [{"path": "to", "code": "range_too_large"}]


def test_stats_are_per_caller(client, db_engine, readers, epub_factory):
    mine, theirs = readers[0], readers[2]
    book = upload(client, mine, epub_factory)
    seed(db_engine, mine, book, "2026-12-02T10:00:00Z", seconds=500)
    set_book(db_engine, book, tags=["private"])
    other = stats(client, theirs)
    assert other["totals"]["seconds"] == 0
    assert other["streaks"]["longest"]["days"] == 0
    assert other["top_tags"] == []
    assert stats(client, mine)["totals"]["seconds"] == 500
    # Another device of the same user sees the same numbers.
    assert stats(client, readers[1])["totals"]["seconds"] == 500


def test_stats_requires_auth(client):
    response = client.get(
        "/v1/stats", params={"from": "2026-12-01", "to": "2026-12-02"}
    )
    assert response.status_code == 401
