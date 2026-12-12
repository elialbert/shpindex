"""Reading sessions list and aggregate stats (§24.5, §24.6), always per caller."""

import re
import unicodedata
from collections import defaultdict
from datetime import UTC, date, datetime, time, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from booksync.api.pagination import decode_page_token, encode_page_token
from booksync.errors import ApiError
from booksync.models import Book, BookState, ReadingSession, UserPref
from booksync.sync.sessions import utc_text

MAX_DAYS = 1827
QUALIFYING_SECONDS = 60
TOP_LIMIT = 10
GROUPS = ("day", "week", "month", "year")
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
TZ_RE = re.compile(r"[A-Za-z0-9_+\-/]{1,64}")


def utcnow() -> datetime:
    return datetime.now(UTC)


def invalid(path: str, code: str = "invalid") -> ApiError:
    return ApiError(
        422,
        "validation_failed",
        "Validation failed",
        "Request validation failed.",
        errors=[{"path": path, "code": code}],
    )


def session_json(row: ReadingSession) -> dict:
    return {
        "id": str(row.id),
        "book_id": str(row.book_id),
        "device_id": str(row.device_id),
        "client_started_at": utc_text(row.client_started_at),
        "duration_s": row.duration_s,
        "start_progression": row.start_progression,
        "end_progression": row.end_progression,
        "pages": row.pages,
        "created_at": utc_text(row.created_at),
    }


def list_sessions(
    session: Session,
    user_id: UUID,
    *,
    since: datetime | None,
    until: datetime | None,
    book_id: UUID | None,
    limit: int,
    page_token: str | None,
) -> dict:
    if since is not None and until is not None and since >= until:
        raise invalid("from")
    query = select(ReadingSession).where(ReadingSession.user_id == user_id)
    if since is not None:
        query = query.where(ReadingSession.client_started_at >= since)
    if until is not None:
        query = query.where(ReadingSession.client_started_at < until)
    if book_id is not None:
        query = query.where(ReadingSession.book_id == book_id)
    if page_token is not None:
        token = decode_page_token(page_token)
        try:
            if not isinstance(token.get("t"), str) or not isinstance(
                token.get("i"), str
            ):
                raise ValueError("members")
            after = datetime.fromisoformat(token["t"])
            after_id = UUID(token["i"])
            if after.tzinfo is None:
                raise ValueError("naive")
        except (KeyError, TypeError, ValueError, OverflowError) as error:
            raise ApiError(
                400,
                "bad_request",
                "Bad request",
                "Invalid page token.",
                errors=[{"path": "page_token", "code": "invalid"}],
            ) from error
        query = query.where(
            or_(
                ReadingSession.client_started_at > after,
                and_(
                    ReadingSession.client_started_at == after,
                    ReadingSession.id > after_id,
                ),
            )
        )
    rows = session.scalars(
        query.order_by(ReadingSession.client_started_at, ReadingSession.id).limit(
            limit + 1
        )
    ).all()
    more = len(rows) > limit
    rows = rows[:limit]
    token = None
    if more:
        last = rows[-1]
        token = encode_page_token(
            {"t": last.client_started_at.isoformat(), "i": str(last.id)}
        )
    return {"sessions": [session_json(row) for row in rows], "next_page_token": token}


def parse_day(value: str, name: str) -> date:
    if not DATE_RE.fullmatch(value):
        raise invalid(name)
    try:
        day = date.fromisoformat(value)
    except ValueError as error:
        raise invalid(name) from error
    return day


def parse_zone(name: str) -> ZoneInfo:
    if not TZ_RE.fullmatch(name):
        raise invalid("tz")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError) as error:
        raise invalid("tz") from error


def bucket_of(day: date, group: str) -> tuple[str, date]:
    if group == "day":
        return day.isoformat(), day
    if group == "week":
        year, week, weekday = day.isocalendar()
        return f"{year:04d}-W{week:02d}", day - timedelta(days=weekday - 1)
    if group == "month":
        return f"{day.year:04d}-{day.month:02d}", day.replace(day=1)
    return f"{day.year:04d}", day.replace(month=1, day=1)


def local_day(moment: datetime, zone: ZoneInfo) -> date:
    return moment.astimezone(zone).date()


def streaks(days: set[date], as_of: date) -> dict:
    empty = {"days": 0, "start": None, "end": None}
    ordered = sorted(day for day in days if day <= as_of)
    longest = dict(empty)
    previous = None
    runs = []
    for day in ordered:
        if previous is not None and day - previous == timedelta(days=1):
            runs[-1][1] = day
        else:
            runs.append([day, day])
        previous = day
    for start, end in runs:
        length = (end - start).days + 1
        if length > longest["days"]:
            longest = {
                "days": length,
                "start": start.isoformat(),
                "end": end.isoformat(),
            }
    current = dict(empty)
    for start, end in runs:
        if end in (as_of, as_of - timedelta(days=1)):
            current = {
                "days": (end - start).days + 1,
                "start": start.isoformat(),
                "end": end.isoformat(),
            }
    return {"current": current, "longest": longest}


def ranking(seconds_by_book: dict[UUID, int], names_of: dict[UUID, set[str]]) -> list:
    totals: dict[str, int] = defaultdict(int)
    books: dict[str, set[UUID]] = defaultdict(set)
    spellings: dict[str, set[str]] = defaultdict(set)
    for book_id, seconds in seconds_by_book.items():
        keys = set()
        for name in names_of.get(book_id, ()):
            key = unicodedata.normalize("NFKC", name).casefold()
            if key:
                spellings[key].add(name)
                keys.add(key)
        for key in keys:
            totals[key] += seconds
            books[key].add(book_id)
    ordered = sorted(totals, key=lambda key: (-totals[key], key))[:TOP_LIMIT]
    return [
        {"name": min(spellings[key]), "seconds": totals[key], "books": len(books[key])}
        for key in ordered
    ]


def goal_books_per_year(session: Session, user_id: UUID) -> int | None:
    value = session.scalar(
        select(UserPref.value).where(
            UserPref.user_id == user_id,
            UserPref.scope == "global",
            UserPref.key == "goals.books_per_year",
            UserPref.deleted_at.is_(None),
        )
    )
    if type(value) is int and 1 <= value <= 10000:
        return value
    return None


def compute_stats(
    session: Session,
    user_id: UUID,
    tenant_id: UUID,
    *,
    start: date,
    end: date,
    group: str,
    tz: str,
) -> dict:
    zone = parse_zone(tz)
    if end < start:
        raise invalid("to")
    if (end - start).days + 1 > MAX_DAYS:
        raise invalid("to", "range_too_large")
    as_of = local_day(utcnow(), zone)

    # Buckets in order, including empty ones.
    blank = {"seconds": 0, "sessions": 0, "pages": 0.0, "books_started": 0}
    blank["books_finished"] = 0
    buckets: dict[str, dict] = {}
    for offset in range((end - start).days + 1):
        key, first = bucket_of(start + timedelta(days=offset), group)
        if key not in buckets:
            buckets[key] = {"key": key, "start": first.isoformat(), **blank}

    # Sessions are fetched with a day of slack on both sides, then placed by
    # their local date, so the zone rules (DST included) are applied in one place.
    # Clamp at the calendar edges, where the slack day would overflow `date`.
    low = datetime.combine(max(start, date.min + timedelta(days=1)), time.min, UTC)
    low -= timedelta(days=1)
    high = datetime.combine(min(end, date.max - timedelta(days=2)), time.min, UTC)
    high += timedelta(days=2)
    rows = session.execute(
        select(
            ReadingSession.client_started_at,
            ReadingSession.duration_s,
            ReadingSession.pages,
            ReadingSession.book_id,
        ).where(
            ReadingSession.user_id == user_id,
            ReadingSession.client_started_at >= low,
            ReadingSession.client_started_at < high,
        )
    ).all()
    totals = {"seconds": 0, "sessions": 0, "pages": 0.0}
    active: set[date] = set()
    seconds_by_book: dict[UUID, int] = defaultdict(int)
    for started, duration, pages, book_id in rows:
        local = local_day(started, zone)
        if not start <= local <= end:
            continue
        bucket = buckets[bucket_of(local, group)[0]]
        bucket["seconds"] += duration
        bucket["sessions"] += 1
        bucket["pages"] += pages or 0
        totals["seconds"] += duration
        totals["sessions"] += 1
        totals["pages"] += pages or 0
        seconds_by_book[book_id] += duration
        if duration >= QUALIFYING_SECONDS:
            active.add(local)

    states = session.execute(
        select(BookState.status, BookState.started_at, BookState.finished_at).where(
            BookState.user_id == user_id,
            BookState.deleted_at.is_(None),
        )
    ).all()
    started_count = finished_count = 0
    for status, started_at, finished_at in states:
        if started_at is not None and start <= started_at <= end and status != "want":
            buckets[bucket_of(started_at, group)[0]]["books_started"] += 1
            started_count += 1
        if (
            status == "finished"
            and finished_at is not None
            and start <= finished_at <= end
        ):
            buckets[bucket_of(finished_at, group)[0]]["books_finished"] += 1
            finished_count += 1

    qualifying = {
        local_day(moment, zone)
        for moment in session.scalars(
            select(ReadingSession.client_started_at).where(
                ReadingSession.user_id == user_id,
                ReadingSession.duration_s >= QUALIFYING_SECONDS,
            )
        )
    }

    authors: dict[UUID, set[str]] = {}
    tags: dict[UUID, set[str]] = {}
    if seconds_by_book:
        books = session.execute(
            select(Book.id, Book.authors, Book.tags).where(
                Book.tenant_id == tenant_id, Book.id.in_(list(seconds_by_book))
            )
        ).all()
        ranked = {book_id for book_id, _, _ in books}
        for book_id, book_authors, book_tags in books:
            authors[book_id] = {
                author["name"]
                for author in book_authors or []
                if isinstance(author, dict)
                and author.get("role") in (None, "aut")
                and isinstance(author.get("name"), str)
            }
            tags[book_id] = {tag for tag in book_tags or [] if isinstance(tag, str)}
        in_tenant = {k: v for k, v in seconds_by_book.items() if k in ranked}
    else:
        in_tenant = {}

    for bucket in buckets.values():
        bucket["pages"] = round(bucket["pages"], 1)
    return {
        "from": start.isoformat(),
        "to": end.isoformat(),
        "tz": tz,
        "group": group,
        "as_of": as_of.isoformat(),
        "buckets": list(buckets.values()),
        "totals": {
            "seconds": totals["seconds"],
            "sessions": totals["sessions"],
            "pages": round(totals["pages"], 1),
            "books_started": started_count,
            "books_finished": finished_count,
            "active_days": len(active),
            "books_read": len(seconds_by_book),
        },
        "streaks": streaks(qualifying, as_of),
        "top_authors": ranking(in_tenant, authors),
        "top_tags": ranking(in_tenant, tags),
        "goals": {"books_per_year": goal_books_per_year(session, user_id)},
    }
