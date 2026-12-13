"""Diagnostics ingest (§25): bounded decoding, rate limit, idempotent storage."""

import hashlib
import json
import time
import zlib
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, StrictInt, StrictStr, ValidationError
from sqlalchemy import Engine, delete, or_, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from booksync.errors import ApiError
from booksync.models import Diagnostic, DiagnosticBatch, RequestBudget

MAX_DECOMPRESSED_BYTES = 1024 * 1024
MAX_LINES = 5000
MAX_LINE_BYTES = 4096
REQUESTS_PER_HOUR = 60
RETENTION = timedelta(days=30)
REPORT_RETENTION = timedelta(days=365)
RECEIPT_RETENTION = timedelta(days=90)
MAX_ROWS_PER_USER = 200_000
CHUNK = 1000


Kind = Literal["perf", "log", "crash", "metrics", "report"]


class Line(BaseModel):
    ts: StrictStr = Field(max_length=64)
    text: StrictStr


class Batch(BaseModel):
    device_id: StrictStr = Field(min_length=1, max_length=64)
    app_version: StrictStr = Field(max_length=64)
    build: StrictStr = Field(max_length=64)
    kind: Kind
    batch_seq: StrictInt = Field(ge=0, le=2**62)
    lines: list[Line] = Field(max_length=MAX_LINES)


def too_large() -> ApiError:
    return ApiError(
        413,
        "payload_too_large",
        "Payload too large",
        "Diagnostics batch exceeds 1 MiB after decompression.",
    )


def bad(detail: str) -> ApiError:
    return ApiError(400, "bad_request", "Bad request", detail)


def decode_body(raw: bytes, encoding: str | None) -> bytes:
    """Return the JSON bytes, never inflating more than the cap plus one byte."""
    encoding = (encoding or "identity").strip().lower()
    if encoding in {"gzip", "x-gzip"}:
        inflater = zlib.decompressobj(wbits=31)  # gzip container only
        try:
            out = inflater.decompress(raw, MAX_DECOMPRESSED_BYTES + 1)
        except zlib.error as error:
            raise bad("Invalid gzip body.") from error
        if len(out) > MAX_DECOMPRESSED_BYTES:
            raise too_large()
        if not inflater.eof:
            raise bad("Truncated gzip body.")
        if inflater.unused_data:
            raise bad("Trailing data after gzip body.")
        return out
    if encoding != "identity":
        raise ApiError(
            415,
            "unsupported_media_type",
            "Unsupported media type",
            "Content-Encoding must be gzip or absent.",
        )
    if len(raw) > MAX_DECOMPRESSED_BYTES:
        raise too_large()
    return raw


def parse_batch(data: bytes) -> Batch:
    try:
        document = json.loads(data)
    except (ValueError, RecursionError) as error:
        raise bad("Body is not valid JSON.") from error
    try:
        return Batch.model_validate(document)
    except ValidationError as error:
        # Never echo inputs back: report only paths and codes.
        raise ApiError(
            422,
            "validation_failed",
            "Validation failed",
            "Request validation failed.",
            errors=[
                {"path": ".".join(str(p) for p in e["loc"]), "code": e["type"]}
                for e in error.errors()[:20]
            ],
        ) from error


def clean(value: str, limit_bytes: int | None = None) -> str:
    """Make text storable: no NULs (Postgres rejects them), no lone surrogates."""
    value = value.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")
    if limit_bytes is not None:
        value = value.encode("utf-8")[:limit_bytes].decode("utf-8", "ignore")
    return value


def charge_rate_limit(engine: Engine, user_id: UUID) -> None:
    """Count this request against the user's hourly budget, in its own commit.

    Reuses `request_budgets`. Its minute-based pruning removes rows whose window
    is before the current minute, so the window is the *end of the current hour*
    expressed in minutes: the row stays until the hour is over, then resets.
    """
    now = int(time.time())
    window = (now // 3600 + 1) * 60
    key = f"diagnostics:user:{user_id}"
    statement = insert(RequestBudget).values(key=key, window=window, count=1)
    statement = statement.on_conflict_do_update(
        index_elements=["key"],
        set_={
            "window": window,
            "count": text(
                "CASE WHEN request_budgets.window = excluded.window "
                "THEN request_budgets.count + 1 ELSE 1 END"
            ),
        },
    ).returning(RequestBudget.count)
    with Session(engine) as session:
        count = session.scalar(statement)
        session.commit()
    if count > REQUESTS_PER_HOUR:
        raise ApiError(
            429,
            "rate_limited",
            "Too many requests",
            "Diagnostics upload budget exhausted.",
            headers={"Retry-After": str(3600 - now % 3600)},
        )


def user_lock_key(user_id: UUID) -> int:
    """Signed 63-bit advisory-lock key serializing one user's diagnostics writes."""
    digest = hashlib.sha256(f"diagnostics:{user_id}".encode()).digest()
    return int.from_bytes(digest[:8], "big") >> 1


def store_batch(session: Session, user_id: UUID, batch: Batch) -> tuple[int, bool]:
    """Insert a batch's lines once; returns (accepted lines, was a replay).

    The receipt row is the idempotency key, so it holds even for empty batches,
    after pruning, and when a retry carries a different number of lines. The
    per-user advisory lock serializes receipt, insert and prune, so concurrent
    batches cannot push the user past the retention cap.
    """
    session.execute(
        text("SELECT pg_advisory_xact_lock(:key)"), {"key": user_lock_key(user_id)}
    )
    device_id = clean(batch.device_id)
    receipt = session.scalar(
        insert(DiagnosticBatch)
        .values(
            user_id=user_id,
            device_id=device_id,
            kind=batch.kind,
            batch_seq=batch.batch_seq,
        )
        .on_conflict_do_nothing()
        .returning(DiagnosticBatch.batch_seq)
    )
    if receipt is None:
        session.rollback()  # releases the lock
        return 0, True
    accepted = 0
    for start in range(0, len(batch.lines), CHUNK):
        rows = [
            {
                "user_id": user_id,
                "device_id": device_id,
                "kind": batch.kind,
                "app_version": clean(batch.app_version),
                "build": clean(batch.build),
                "batch_seq": batch.batch_seq,
                "line_no": start + offset,
                "ts": clean(line.ts),
                "text": clean(line.text, MAX_LINE_BYTES),
            }
            for offset, line in enumerate(batch.lines[start : start + CHUNK])
        ]
        inserted = session.scalars(
            insert(Diagnostic)
            .values(rows)
            .on_conflict_do_nothing()
            .returning(Diagnostic.id)
        )
        accepted += len(inserted.all())
    prune(session, user_id)
    session.commit()
    return accepted, False


def prune(session: Session, user_id: UUID) -> None:
    session.execute(
        delete(DiagnosticBatch).where(
            DiagnosticBatch.user_id == user_id,
            DiagnosticBatch.received_at < datetime.now(UTC) - RECEIPT_RETENTION,
        )
    )
    session.execute(
        delete(Diagnostic).where(
            Diagnostic.user_id == user_id,
            or_(
                (Diagnostic.kind != "report")
                & (Diagnostic.received_at < datetime.now(UTC) - RETENTION),
                Diagnostic.received_at < datetime.now(UTC) - REPORT_RETENTION,
            ),
        )
    )
    cutoff = session.scalar(
        select(Diagnostic.id)
        .where(Diagnostic.user_id == user_id)
        .order_by(Diagnostic.id.desc())
        .offset(MAX_ROWS_PER_USER)
        .limit(1)
    )
    if cutoff is not None:
        session.execute(
            delete(Diagnostic).where(
                Diagnostic.user_id == user_id, Diagnostic.id <= cutoff
            )
        )


def list_rows(
    session: Session,
    user_id: UUID,
    *,
    kind: str | None,
    since: datetime | None,
    limit: int,
) -> list[dict]:
    query = select(Diagnostic).where(Diagnostic.user_id == user_id)
    if kind is not None:
        query = query.where(Diagnostic.kind == kind)
    if since is not None:
        query = query.where(Diagnostic.received_at > since)
    found = session.scalars(query.order_by(Diagnostic.id.desc()).limit(limit)).all()
    return [
        {
            "id": row.id,
            "kind": row.kind,
            "device_id": row.device_id,
            "app_version": row.app_version,
            "build": row.build,
            "batch_seq": row.batch_seq,
            "ts": row.ts,
            "text": row.text,
            "received_at": row.received_at.isoformat(),
        }
        for row in reversed(found)
    ]
