"""Diagnostics upload and own-rows read (§25)."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from booksync.auth.dependencies import Principal, require_scope
from booksync.db import get_session
from booksync.diagnostics import (
    decode_body,
    list_rows,
    parse_batch,
    store_batch,
)
from booksync.errors import ApiError
from booksync.sync.sessions import parse_instant

router = APIRouter(tags=["diagnostics"])
Db = Annotated[Session, Depends(get_session)]


def require_allowed(request: Request, principal: Principal) -> None:
    if not request.app.state.settings.diagnostics_allowed(principal.user.username):
        raise ApiError(
            403, "forbidden", "Forbidden", "Diagnostics are not enabled for this user."
        )


@router.post("/diagnostics")
async def upload_diagnostics(
    request: Request,
    principal: Annotated[Principal, Depends(require_scope("write"))],
    session: Db,
) -> dict:
    require_allowed(request, principal)
    # The hourly budget was already charged by the budget middleware, before
    # the body was buffered, so oversized bodies count too.
    # BodyLimitMiddleware has already bounded the (compressed) body to 4 MiB.
    raw = await request.body()
    batch = parse_batch(decode_body(raw, request.headers.get("content-encoding")))
    accepted, duplicate = await run_in_threadpool(
        store_batch, session, principal.user_id, batch
    )
    return {"accepted": accepted, "duplicate": duplicate}


@router.get("/diagnostics")
def read_diagnostics(
    request: Request,
    principal: Annotated[Principal, Depends(require_scope("read"))],
    session: Db,
    kind: Literal["perf", "log"] | None = None,
    since: Annotated[str | None, Query(max_length=64)] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 200,
) -> dict:
    require_allowed(request, principal)
    after = None
    if since is not None:
        try:
            after = parse_instant(since)
        except ValueError as error:
            raise ApiError(
                422,
                "validation_failed",
                "Validation failed",
                "since must be an RFC 3339 instant.",
                errors=[{"path": "since", "code": "invalid"}],
            ) from error
    return {
        "items": list_rows(
            session, principal.user_id, kind=kind, since=after, limit=limit
        )
    }
