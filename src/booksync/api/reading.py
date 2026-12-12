"""HTTP adapters for reading sessions and stats (§24.5, §24.6)."""

import re
from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from booksync.auth.dependencies import Principal, require_scope, tenant_read_snapshot
from booksync.db import get_session
from booksync.errors import ApiError
from booksync.reading_stats import (
    GROUPS,
    compute_stats,
    invalid,
    list_sessions,
    parse_day,
)
from booksync.sync.sessions import parse_instant

router = APIRouter(tags=["reading"])
Read = Annotated[Principal, Depends(require_scope("read"))]
Db = Annotated[Session, Depends(get_session)]


def instant(value: str | None, name: str) -> datetime | None:
    if value is None:
        return None
    try:
        return parse_instant(value)
    except ValueError as error:
        raise invalid(name) from error


def bounded(value: str | None, name: str, limit: int) -> str | None:
    if value is not None and len(value) > limit:
        raise invalid(name)
    return value


def required(value: str | None, name: str, limit: int) -> str:
    if value is None:
        raise invalid(name, "required")
    return bounded(value, name, limit) or ""


@router.get("/sessions")
def sessions_endpoint(
    principal: Read,
    session: Db,
    from_: Annotated[str | None, Query(alias="from")] = None,
    to: str | None = None,
    book_id: str | None = None,
    limit: str = "100",
    page_token: str | None = None,
) -> dict:
    since = instant(bounded(from_, "from", 64), "from")
    until = instant(bounded(to, "to", 64), "to")
    book = None
    if book_id is not None:
        try:
            book = UUID(bounded(book_id, "book_id", 64) or "")
        except ValueError as error:
            raise invalid("book_id") from error
    if not re.fullmatch(r"[0-9]{1,4}", limit) or not 1 <= int(limit) <= 500:
        raise invalid("limit")
    if page_token is not None and len(page_token) > 8192:
        raise ApiError(
            400,
            "bad_request",
            "Bad request",
            "Invalid page token.",
            errors=[{"path": "page_token", "code": "invalid"}],
        )
    with tenant_read_snapshot(session, principal.user_id):
        return list_sessions(
            session,
            principal.user_id,
            since=since,
            until=until,
            book_id=book,
            limit=int(limit),
            page_token=page_token,
        )


@router.get("/stats")
def stats_endpoint(
    principal: Read,
    session: Db,
    from_: Annotated[str | None, Query(alias="from")] = None,
    to: str | None = None,
    group: str = "day",
    tz: str = "UTC",
) -> dict:
    # Collect every missing parameter before validating values.
    missing = [
        {"path": name, "code": "required"}
        for name, value in (("from", from_), ("to", to))
        if value is None
    ]
    if missing:
        raise ApiError(
            422,
            "validation_failed",
            "Validation failed",
            "Request validation failed.",
            errors=missing,
        )
    start = parse_day(required(from_, "from", 32), "from")
    end = parse_day(required(to, "to", 32), "to")
    bounded(group, "group", 16)
    if group not in GROUPS:
        raise invalid("group")
    bounded(tz, "tz", 128)
    with tenant_read_snapshot(session, principal.user_id) as tenant_id:
        return compute_stats(
            session,
            principal.user_id,
            tenant_id,
            start=start,
            end=end,
            group=group,
            tz=tz,
        )
