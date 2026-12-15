"""Annotation and book-state wire shapes shared by REST and sync."""

from booksync.library.serialize import _time, serialize_book
from booksync.models import Annotation, Book, BookState

BOOK_STATE_PAYLOAD = ("favorite", "status", "started_at", "finished_at", "rating")
ANNOTATION_FIELDS = (
    "kind",
    "locator",
    "file_sha256",
    "color",
    "style",
    "note",
    "title",
    "strokes",
    "opacity",
    "width",
    "layout",
    "client_data",
    "client_created_at",
)

ANNOTATION_TOMBSTONE = (
    *ANNOTATION_FIELDS,
    "total_progression",
    "reply_to_user_id",
    "reply_to_annotation_id",
    "created_device_id",
)


def reply_to_data(row: Annotation) -> dict | None:
    if row.reply_to_user_id is None or row.reply_to_annotation_id is None:
        return None
    return {
        "user_id": str(row.reply_to_user_id),
        "annotation_id": str(row.reply_to_annotation_id),
    }


def annotation_entity(row: Annotation) -> dict:
    data = {"book_id": str(row.book_id)}
    if row.deleted_at is None:
        data.update({field: getattr(row, field) for field in ANNOTATION_FIELDS})
        data.update(
            reply_to=reply_to_data(row),
            created_device_id=str(row.created_device_id)
            if row.created_device_id
            else None,
            created_at=_time(row.created_at),
            updated_at=_time(row.updated_at),
            client_created_at=_time(row.client_created_at)
            if row.client_created_at
            else None,
        )
    return {
        "type": "annotation",
        "id": str(row.id),
        "rev": row.rev,
        "deleted": row.deleted_at is not None,
        "data": data,
    }


def book_state_entity(row: BookState) -> dict:
    data = {"book_id": str(row.book_id)}
    if row.deleted_at is None:
        data.update(
            favorite=row.favorite,
            status=row.status,
            started_at=row.started_at.isoformat() if row.started_at else None,
            finished_at=row.finished_at.isoformat() if row.finished_at else None,
            rating=float(row.rating) if row.rating is not None else None,
            updated_at=_time(row.updated_at),
        )
    return {
        "type": "book_state",
        "id": str(row.book_id),
        "rev": row.rev,
        "deleted": row.deleted_at is not None,
        "data": data,
    }


def book_entity(row: Book) -> dict:
    return {
        "type": "book",
        "id": str(row.id),
        "rev": row.rev,
        "deleted": row.purged_at is not None,
        "data": {} if row.purged_at else serialize_book(row),
    }


def rest_annotation(row: Annotation) -> dict:
    return {"id": str(row.id), "rev": row.rev, **annotation_entity(row)["data"]}
