"""Read-only web projections using the REST API's team eligibility and shapes."""

import json
import math
import re
from datetime import datetime
from uuid import UUID

from sqlalchemy import func, or_, select, tuple_
from sqlalchemy.orm import Session

from booksync.api.pagination import decode_page_token, encode_page_token
from booksync.errors import ApiError
from booksync.library.books import get_book
from booksync.models import Annotation, Book, Device, DevicePosition, Position, User
from booksync.sync.entities import rest_annotation
from booksync.team import eligible_teammates, team_annotation_data

KINDS = ("highlight", "note", "bookmark", "ink")
FINISHED_PROGRESSION = 0.98


def visible_annotations(tenant_id: UUID, user_id: UUID):
    return (
        select(Annotation)
        .join(Book, Book.id == Annotation.book_id)
        .where(
            Book.tenant_id == tenant_id,
            Book.purged_at.is_(None),
            Annotation.deleted_at.is_(None),
            or_(
                Annotation.user_id == user_id,
                Annotation.user_id.in_(eligible_teammates(tenant_id, user_id)),
            ),
        )
    )


def annotation_counts(
    session: Session, tenant_id: UUID, user_id: UUID, book_id: UUID
) -> dict[str, int]:
    """Count every visible kind without loading annotation payloads."""
    counts = dict(
        session.execute(
            visible_annotations(tenant_id, user_id)
            .with_only_columns(Annotation.kind, func.count())
            .where(Annotation.book_id == book_id)
            .group_by(Annotation.kind)
        ).all()
    )
    return {kind: counts.get(kind, 0) for kind in KINDS}


BOOK_SORTS = ("recent", "title", "count")
POSITION_SORTS = ("recent", "title", "progress")


def _title_key(title: str | None) -> tuple:
    return ((title or "").casefold(), title or "")


def annotation_book_index(
    session: Session,
    tenant_id: UUID,
    user_id: UUID,
    *,
    kind: str | None = None,
    sort: str = "recent",
) -> list[dict]:
    """One row per book with visible annotations: two queries however many books."""
    statement = (
        visible_annotations(tenant_id, user_id)
        .with_only_columns(
            Annotation.book_id,
            Annotation.kind,
            func.count(),
            func.max(Annotation.updated_at),
        )
        .group_by(Annotation.book_id, Annotation.kind)
    )
    if kind is not None:
        statement = statement.where(Annotation.kind == kind)
    books: dict[UUID, dict] = {}
    for book_id, row_kind, count, last in session.execute(statement):
        entry = books.setdefault(
            book_id,
            {"id": str(book_id), "counts": dict.fromkeys(KINDS, 0), "last": last},
        )
        entry["counts"][row_kind] = count
        entry["last"] = max(entry["last"], last)
    if not books:
        return []
    for book in session.scalars(select(Book).where(Book.id.in_(list(books)))):
        entry = books[book.id]
        entry["title"] = book.title or "Untitled"
        entry["authors"] = ", ".join(
            a.get("name", "") for a in book.authors if a.get("name")
        )
    rows = list(books.values())
    for row in rows:
        row["total"] = sum(row["counts"].values())
        row["last_iso"] = row["last"].isoformat()
    if sort == "title":
        rows.sort(key=lambda r: _title_key(r["title"]))
    elif sort == "count":
        rows.sort(key=lambda r: (-r["total"], _title_key(r["title"])))
    else:
        rows.sort(key=lambda r: (-r["last"].timestamp(), _title_key(r["title"])))
    return rows


def positions_overview(
    session: Session, tenant_id: UUID, user_id: UUID, *, sort: str = "recent"
) -> list[dict]:
    """One row per book with a reading position of the user's own; two queries."""
    live = (
        Book.tenant_id == tenant_id,
        Book.purged_at.is_(None),
        Book.removed_at.is_(None),
    )
    rows: dict[UUID, dict] = {}
    current = session.execute(
        select(Position, Book.title, Device.name)
        .join(Book, Book.id == Position.book_id)
        .outerjoin(
            Device,
            (Device.id == Position.device_id) & (Device.user_id == Position.user_id),
        )
        .where(
            Position.user_id == user_id,
            Position.deleted_at.is_(None),
            Position.locator.is_not(None),
            *live,
        )
    )
    for position, title, device in current:
        rows[position.book_id] = {
            "id": str(position.book_id),
            "title": title or "Untitled",
            "progress": position.total_progression,
            "device": device,
            "updated": position.updated_at,
            "href": position.locator.get("href"),
            "devices": [],
        }
    devices = session.execute(
        select(DevicePosition, Book.title, Device.name)
        .join(Book, Book.id == DevicePosition.book_id)
        .join(
            Device,
            (Device.id == DevicePosition.device_id)
            & (Device.user_id == DevicePosition.user_id),
        )
        .where(DevicePosition.user_id == user_id, *live)
        .order_by(DevicePosition.received_at.desc(), DevicePosition.device_id)
    )
    for dp, title, device in devices:
        row = rows.setdefault(
            dp.book_id,
            {
                "id": str(dp.book_id),
                "title": title or "Untitled",
                "progress": dp.total_progression,
                "device": device,
                "updated": dp.received_at,
                "href": dp.locator.get("href"),
                "devices": [],
            },
        )
        row["devices"].append(
            {
                "name": device,
                "progress": dp.total_progression,
                "href": dp.locator.get("href"),
                "received": dp.received_at,
            }
        )
    result = list(rows.values())
    for row in result:
        row["device_count"] = len(row["devices"])
    if sort == "title":
        result.sort(key=lambda r: _title_key(r["title"]))
    elif sort == "progress":
        result.sort(
            key=lambda r: (
                r["progress"] is None,
                -(r["progress"] or 0),
                _title_key(r["title"]),
            )
        )
    else:
        result.sort(key=lambda r: (-r["updated"].timestamp(), _title_key(r["title"])))
    return result


def annotations(
    session: Session,
    tenant_id: UUID,
    user_id: UUID,
    *,
    book_id: UUID | None = None,
    kind: str | None = None,
    page_token: str | None = None,
    limit: int = 100,
) -> dict:
    """A bounded personal/shared view with a lookahead row for keyset pagination."""
    if book_id is not None:
        get_book(session, tenant_id, book_id)
    statement = visible_annotations(tenant_id, user_id)
    if book_id is not None:
        statement = statement.where(Annotation.book_id == book_id)
    if kind is not None:
        statement = statement.where(Annotation.kind == kind)
    progression = func.coalesce(Annotation.total_progression, 2.0)
    key = (progression, Annotation.created_at, Annotation.user_id, Annotation.id)
    filters = {
        "web_reader": str(user_id),
        "tenant": str(tenant_id),
        "book": str(book_id) if book_id else None,
        "kind": kind,
    }
    if page_token:
        token = decode_page_token(page_token)
        try:
            if token["filters"] != filters:
                raise ValueError
            progress = token["progression"]
            if type(progress) not in (int, float) or not 0 <= progress <= 2:
                raise ValueError
            created = datetime.fromisoformat(token["created_at"])
            if created.tzinfo is None:
                raise ValueError
            after = (progress, created, UUID(token["user_id"]), UUID(token["id"]))
        except (KeyError, ValueError, TypeError, AttributeError) as exc:
            raise ApiError(
                400, "bad_request", "Bad request", "Invalid page token"
            ) from exc
        statement = statement.where(tuple_(*key) > tuple_(*after))
    statement = (
        statement.add_columns(Book.title, User.username, Device.name)
        .join(User, User.id == Annotation.user_id)
        .outerjoin(
            Device,
            (Device.id == Annotation.created_device_id)
            & (Device.user_id == user_id)
            & (Annotation.user_id == user_id),
        )
        .order_by(*key)
    )
    rows = list(session.execute(statement.limit(limit + 1)))
    next_token = None
    if len(rows) > limit:
        last = rows[limit - 1][0]
        next_token = encode_page_token(
            {
                "filters": filters,
                "progression": last.total_progression
                if last.total_progression is not None
                else 2.0,
                "created_at": last.created_at.isoformat(),
                "user_id": str(last.user_id),
                "id": str(last.id),
            }
        )
        rows = rows[:limit]
    items = []
    for row, title, username, device in rows:
        own = row.user_id == user_id
        item = (
            rest_annotation(row)
            if own
            else {"id": str(row.id), **team_annotation_data(row)}
        )
        items.append(
            {
                **item,
                "own": own,
                "owner": username,
                "device_name": device,
                "book_title": title,
                "total_progression": row.total_progression,
                "preview": ink_preview(item) if row.kind == "ink" else None,
                "reply_parent": None,
            }
        )
    link_reply_parents(session, tenant_id, user_id, items)
    return {"items": items, "next_page_token": next_token}


def link_reply_parents(
    session: Session,
    tenant_id: UUID,
    user_id: UUID,
    items: list[dict],
) -> None:
    """Name the visible parent of each reply: "reply to <username>".

    The parent may be on another page or no longer visible; then the reply
    stays a standalone annotation with a plain marker (spec §8).
    """
    targets = {
        (reply["user_id"], reply["annotation_id"])
        for item in items
        if (reply := item.get("reply_to"))
    }
    if not targets:
        return
    keys = [(UUID(u), UUID(a)) for u, a in targets]
    found = session.execute(
        visible_annotations(tenant_id, user_id)
        .with_only_columns(Annotation.user_id, Annotation.id, User.username)
        .join(User, User.id == Annotation.user_id)
        .where(tuple_(Annotation.user_id, Annotation.id).in_(keys))
    )
    names = {(str(u), str(a)): name for u, a, name in found}
    for item in items:
        if reply := item.get("reply_to"):
            item["reply_parent"] = names.get((reply["user_id"], reply["annotation_id"]))


def reading_order(item: dict) -> tuple:
    locator = item["locator"]
    locations = locator.get("locations", {})
    return (
        item["total_progression"] if item["total_progression"] is not None else 2,
        locator["href"],
        locations.get("progression", 2),
        locations.get("position", math.inf),
        json.dumps(locator, sort_keys=True),
        item["id"],
        item["owner"],
    )


def library_reading_data(
    session: Session, tenant_id: UUID, user_id: UUID, book_ids: list[UUID]
) -> dict:
    """Batch the library's summaries rather than querying once per book."""
    if not book_ids:
        return {}
    counts = dict(
        session.execute(
            visible_annotations(tenant_id, user_id)
            .with_only_columns(Annotation.book_id, func.count())
            .where(Annotation.book_id.in_(book_ids))
            .group_by(Annotation.book_id)
        ).all()
    )
    # Resolve labels across the visible roster so initials stay consistent even
    # when a member has not started a particular book or is on another page.
    members = list(
        session.execute(
            select(User.id, User.username)
            .where(
                User.tenant_id == tenant_id,
                User.disabled_at.is_(None),
                or_(User.id == user_id, User.share_with_team.is_(True)),
            )
            .order_by(User.username, User.id)
        )
    )
    labels = {}
    for member_id, name in members:
        length = 1
        while length < len(name) and any(
            other_id != member_id
            and other_name[:length].casefold() == name[:length].casefold()
            for other_id, other_name in members
        ):
            length += 1
        labels[member_id] = name[:1].upper() + name[1:length]
        identical = [
            other_id
            for other_id, other_name in members
            if other_name.casefold() == name.casefold()
        ]
        if len(identical) > 1:
            labels[member_id] += f" {identical.index(member_id) + 1}"
    # A numbered label can still equal another member's prefix label ("Eli 1"
    # vs a user named "Eli 1"); bump the later one until every label is unique.
    seen: set[str] = set()
    for member_id, _ in members:
        label = labels[member_id]
        taken = seen | {v for k, v in labels.items() if k != member_id}
        base, n = label, 1
        while label in taken:
            n += 1
            label = f"{base} {n}"
        labels[member_id] = label
        seen.add(label)
    rows = session.execute(
        select(
            Position.book_id,
            Position.user_id,
            Position.total_progression,
            Position.locator.is_not(None).label("has_position"),
        )
        .join(Book, Book.id == Position.book_id)
        .where(
            Book.tenant_id == tenant_id,
            Book.purged_at.is_(None),
            Position.user_id.in_([member_id for member_id, _ in members]),
            Position.deleted_at.is_(None),
            Position.book_id.in_(book_ids),
        )
    )
    names = dict(members)
    data = {
        str(book_id): {"count": counts.get(book_id, 0), "progress": None, "members": []}
        for book_id in book_ids
    }
    for book_id, member_id, progress, has_position in rows:
        summary = data[str(book_id)]
        if member_id == user_id:
            summary["progress"] = progress
        if has_position or (progress is not None and progress > 0):
            summary["members"].append(
                {
                    "id": str(member_id),
                    "name": names[member_id],
                    "label": labels[member_id],
                    "finished": progress is not None
                    and progress >= FINISHED_PROGRESSION,
                }
            )
    for summary in data.values():
        summary["members"].sort(key=lambda member: member["name"])
    return data


def ink_color(value: str | None) -> str:
    # SVG paint accepts URLs as well as colors. Only pass names and hex through;
    # opaque client palette names still appear as text alongside the swatch.
    if value and re.fullmatch(
        r"(?:[a-zA-Z]+|#(?:[0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8}))", value
    ):
        return value
    return "yellow"


def _number(value, default: float, maximum: float) -> float:
    return (
        float(value)
        if type(value) in (int, float) and 0 < value <= maximum and math.isfinite(value)
        else default
    )


def ink_preview(item: dict) -> dict:
    """§6's centered, uniform page transform into a bounded 320 × 240 box."""
    layout = item.get("layout")
    aspect = _number(
        layout.get("aspect_ratio") if isinstance(layout, dict) else None, 1, 10
    )
    if not 0.1 < aspect < 10:
        aspect = 1
    width = min(320, 240 * aspect)
    height = width / aspect
    dx, dy = (320 - width) / 2, (240 - height) / 2
    strokes = []
    raw_strokes = item.get("strokes")
    if not isinstance(raw_strokes, list):
        raw_strokes = []
    for stroke in raw_strokes:
        # Stored/legacy data may predate validation; discard the whole bad stroke.
        if (
            not isinstance(stroke, list)
            or len(stroke) < 2
            or len(stroke) % 2
            or any(type(n) is not int or not 0 <= n <= 10000 for n in stroke)
        ):
            continue
        points = [
            (round(dx + x / 10000 * width, 4), round(dy + y / 10000 * height, 4))
            for x, y in zip(stroke[::2], stroke[1::2], strict=True)
        ]
        strokes.append(
            {
                "points": " ".join(f"{x},{y}" for x, y in points),
                "dot": points[0] if len(points) == 1 else None,
            }
        )
    stroke_width = _number(item.get("width"), 0.03, 0.25) * width
    return {
        "strokes": strokes,
        "width": round(stroke_width, 4),
        "radius": round(stroke_width / 2, 4),
        "opacity": _number(item.get("opacity"), 0.35, 1),
        "color": ink_color(item.get("color")),
    }
