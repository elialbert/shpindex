"""Data for the per-user reading page (task 43, §24.10).

The numbers come from `reading_stats.compute_stats`; this module only decides
who may look, which books may be named, and how to round for display.
"""

from datetime import UTC, date, datetime, timedelta
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from booksync import reading_stats
from booksync.errors import ApiError
from booksync.models import Book, BookState, Position, ReadingSession, User

LIST_LIMIT = 200
EARLIEST = datetime.min.replace(tzinfo=UTC)


def not_found() -> ApiError:
    return ApiError(404, "not_found", "Not found", "No such user.")


def find_viewable_user(
    session: Session, viewer_id: UUID, tenant_id: UUID, target_id: UUID
) -> User:
    """The viewer themself, or an active teammate who shares with the team.

    Anyone else, or an unknown id, is a 404 so the page confirms nothing.
    """
    target = session.scalar(
        select(User).where(
            User.id == target_id,
            User.tenant_id == tenant_id,
            User.disabled_at.is_(None),
        )
    )
    if target is None or (target.id != viewer_id and not target.share_with_team):
        raise not_found()
    return target


def approx_time(seconds: int) -> str:
    if seconds <= 0:
        return "none"
    if seconds < 60:
        return "under a minute"
    if seconds < 3600:
        return f"about {max(5, round(seconds / 300) * 5)} min"
    hours = seconds / 3600
    hours = round(hours * 2) / 2 if hours < 10 else round(hours)
    return f"about {hours:g} h"


def approx_pages(pages: float) -> str:
    if pages < 1:
        return "no pages"
    step = 5 if pages < 100 else 10
    count = max(step if pages >= 3 else 1, round(pages / step) * step)
    return f"~{count} page" + ("" if count == 1 else "s")


def period(session, user_id, tenant_id, start: date, end: date, tz: str) -> dict:
    return reading_stats.compute_stats(
        session, user_id, tenant_id, start=start, end=end, group="year", tz=tz
    )


def _book_card(book: Book, **extra) -> dict:
    return {
        "id": str(book.id),
        "title": book.title or "Untitled",
        "authors": ", ".join(
            a["name"]
            for a in book.authors or []
            if isinstance(a, dict) and a.get("name")
        ),
        "has_cover": book.cover_sha256 is not None,
        **extra,
    }


def user_page(
    session: Session, viewer_id: UUID, tenant_id: UUID, target: User, tz: str
) -> dict:
    zone = reading_stats.parse_zone(tz)
    today = reading_stats.local_day(reading_stats.utcnow(), zone)
    windows = {
        "week": today - timedelta(days=today.weekday()),
        "month": today.replace(day=1),
        "year": today.replace(month=1, day=1),
    }
    totals = {}
    full = None
    for name, start in windows.items():
        result = period(session, target.id, tenant_id, start, today, tz)
        totals[name] = {
            "time": approx_time(result["totals"]["seconds"]),
            "pages": approx_pages(result["totals"]["pages"]),
            "any": result["totals"]["seconds"] > 0,
        }
        if name == "year":
            full = result
    goal = full["goals"]["books_per_year"]
    states = session.execute(
        select(BookState, Book)
        .join(Book, Book.id == BookState.book_id)
        .where(
            BookState.user_id == target.id,
            BookState.deleted_at.is_(None),
            BookState.status.in_(("reading", "finished")),
            Book.purged_at.is_(None),
        )
    ).all()
    visible = [
        (s, b) for s, b in states if b.tenant_id == tenant_id and b.removed_at is None
    ]
    reading_ids = [b.id for s, b in visible if s.status == "reading"]
    last_read = dict(
        session.execute(
            select(ReadingSession.book_id, func.max(ReadingSession.client_started_at))
            .where(
                ReadingSession.user_id == target.id,
                ReadingSession.book_id.in_(reading_ids),
            )
            .group_by(ReadingSession.book_id)
        ).all()
    )
    progression = dict(
        session.execute(
            select(Position.book_id, Position.total_progression).where(
                Position.user_id == target.id,
                Position.book_id.in_(reading_ids),
                Position.deleted_at.is_(None),
            )
        ).all()
    )
    floor = date.min
    current = sorted(
        (
            (last_read.get(b.id), s.updated_at, b)
            for s, b in visible
            if s.status == "reading"
        ),
        key=lambda row: (
            row[0] is not None,
            row[0] or EARLIEST,
            row[1],
            row[2].title or "",
        ),
        reverse=True,
    )[:LIST_LIMIT]
    finished = sorted(
        ((s, b) for s, b in visible if s.status == "finished"),
        key=lambda row: (row[0].finished_at or floor, row[1].title or ""),
        reverse=True,
    )[:LIST_LIMIT]
    return {
        "user": {
            "id": str(target.id),
            "username": target.username,
            "own": target.id == viewer_id,
        },
        "today": today.isoformat(),
        "tz": tz,
        "current": [
            _book_card(b, progress=progression.get(b.id)) for _, _, b in current
        ],
        "finished": [
            _book_card(
                b,
                finished_at=s.finished_at.isoformat() if s.finished_at else None,
                rating=f"{s.rating:g}" if s.rating is not None else None,
            )
            for s, b in finished
        ],
        "others": len(states) - len(visible),
        "totals": totals,
        "streak": full["streaks"]["current"]["days"],
        "year_finished": full["totals"]["books_finished"],
        "goal": goal,
    }
