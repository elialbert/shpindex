from uuid import UUID

from sqlalchemy.orm import Session

from booksync.auth.dependencies import Principal, recheck_write_auth
from booksync.library.books import get_book
from booksync.library.serialize import rest_book
from booksync.models import Book, BookState
from booksync.sync.positions import current_position
from booksync.sync.rest import base_revision, rest_write
from booksync.sync.revisions import locked_tenant_id

STATE_KEYS = ("favorite", "status", "started_at", "finished_at", "rating")


def book_detail(session: Session, book: Book, user_id: UUID) -> dict:
    state = session.get(BookState, (user_id, book.id))
    live = state if state and state.deleted_at is None else None
    return {
        **rest_book(book),
        "favorite": bool(live and live.favorite),
        "status": live.status if live else None,
        "started_at": live.started_at.isoformat() if live and live.started_at else None,
        "finished_at": (
            live.finished_at.isoformat() if live and live.finished_at else None
        ),
        "rating": float(live.rating) if live and live.rating is not None else None,
        "position": current_position(session, user_id, book.id),
    }


def edit_book(
    session: Session,
    book_id: UUID,
    principal: Principal,
    fields: dict,
    if_match: str | None,
) -> dict:
    user_id, device_id = principal.user_id, principal.device_id
    tenant_id = locked_tenant_id(session, user_id)
    recheck_write_auth(session, principal)
    book = get_book(session, tenant_id, book_id)
    current = book_detail(session, book, user_id)
    base = base_revision(if_match, book.rev)
    metadata = {k: v for k, v in fields.items() if k not in STATE_KEYS}
    private = {k: v for k, v in fields.items() if k in STATE_KEYS}
    rest_write(
        session,
        user_id,
        tenant_id,
        device_id,
        current,
        base_rev=base,
        type="book",
        action="update",
        id=book_id,
        fields=metadata,
    )
    if private:
        state = session.get(BookState, (user_id, book_id))
        rest_write(
            session,
            user_id,
            tenant_id,
            device_id,
            current,
            base_rev=state.rev if state else 0,
            type="book_state",
            action="update",
            book_id=book_id,
            fields=private,
        )
    session.commit()
    return book_detail(session, book, user_id)
