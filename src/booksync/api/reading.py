"""HTTP adapters for reading sessions and stats (§24.5, §24.6)."""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import ValidationError
from sqlalchemy.orm import Session

from booksync.auth.dependencies import Principal, require_scope, tenant_read_snapshot
from booksync.db import get_session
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
    except (ValueError, ValidationError) as error:
        raise invalid(name) from error


@router.get("/sessions")
def sessions_endpoint(
    principal: Read,
    session: Db,
    from_: Annotated[str | None, Query(alias="from", max_length=64)] = None,
    to: Annotated[str | None, Query(max_length=64)] = None,
    book_id: UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    page_token: Annotated[str | None, Query(max_length=8192)] = None,
) -> dict:
    since, until = instant(from_, "from"), instant(to, "to")
    with tenant_read_snapshot(session, principal.user_id):
        return list_sessions(
            session,
            principal.user_id,
            since=since,
            until=until,
            book_id=book_id,
            limit=limit,
            page_token=page_token,
        )


@router.get("/stats")
def stats_endpoint(
    principal: Read,
    session: Db,
    from_: Annotated[str, Query(alias="from", max_length=32)],
    to: Annotated[str, Query(max_length=32)],
    group: Annotated[str, Query(max_length=16)] = "day",
    tz: Annotated[str, Query(max_length=128)] = "UTC",
) -> dict:
    start, end = parse_day(from_, "from"), parse_day(to, "to")
    if group not in GROUPS:
        raise invalid("group")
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
