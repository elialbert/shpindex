"""Reading sessions (§24): the insert-only `session` push op and its list query."""

import hashlib
import json
import math
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from pydantic import AwareDatetime, TypeAdapter, ValidationError
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from booksync.errors import ApiError
from booksync.models import BookFile, BookText, ReadingSession
from booksync.sync.operations import Operation, invalid_op, resolve_book

SESSION_FIELDS = {
    "client_started_at",
    "duration_s",
    "start_progression",
    "end_progression",
    "pages",
}
MIN_STARTED_AT = datetime(2000, 1, 1, tzinfo=UTC)
MAX_FUTURE = timedelta(days=7)
MAX_PAGES = 10000
NUMBER_LIMIT = 10**9
CHARS_PER_PAGE = 1024
SECONDS_PER_PAGE = 6

_instant = TypeAdapter(AwareDatetime)


INSTANT_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[Zz]|[+-]\d{2}:\d{2})"
)

FRACTION_RE = re.compile(r"\.\d+")


def parse_instant(value: object) -> datetime:
    """Parse an RFC 3339 string with `Z` or an offset; nothing else is accepted.

    Raises ValueError for every rejection, including calendar overflow.
    """
    if not isinstance(value, str) or not INSTANT_RE.fullmatch(value):
        raise ValueError("instant")
    try:
        # Python parses at most microseconds; extra digits are truncated.
        trimmed = FRACTION_RE.sub(lambda m: m.group(0)[:7], value, count=1)
        return _instant.validate_strings(trimmed).astimezone(UTC)
    except (ValidationError, OverflowError) as error:
        raise ValueError("instant") from error


def field_error(*paths: str) -> ApiError:
    return ApiError(
        422,
        "validation_failed",
        "Invalid operation",
        "Invalid sync operation",
        errors=[{"path": path, "code": "invalid"} for path in paths],
    )


def is_number(value: object) -> bool:
    """A JSON number inside ±1e9; checked before any float conversion."""
    if type(value) is int:
        return -NUMBER_LIMIT <= value <= NUMBER_LIMIT
    return type(value) is float and math.isfinite(value)


def validate_session_fields(fields: dict, now: datetime) -> dict:
    bad = []
    clean: dict = {}
    try:
        started = parse_instant(fields.get("client_started_at"))
        if not MIN_STARTED_AT <= started <= now + MAX_FUTURE:
            raise ValueError("range")
        clean["client_started_at"] = started
    except ValueError:
        bad.append("fields.client_started_at")
    duration = fields.get("duration_s")
    if type(duration) is int and 1 <= duration <= 86400:
        clean["duration_s"] = duration
    else:
        bad.append("fields.duration_s")
    for key in ("start_progression", "end_progression"):
        value = fields.get(key)
        if is_number(value) and 0 <= value <= 1:
            clean[key] = value
        else:
            bad.append(f"fields.{key}")
    if "pages" in fields:
        pages = fields["pages"]
        if is_number(pages) and 0 <= pages <= MAX_PAGES:
            clean["pages"] = pages
        else:
            bad.append("fields.pages")
    if bad:
        raise field_error(*bad)
    return clean


def canonical_number(value: int | float) -> str:
    """RFC 8785 (ECMAScript) number serialization for finite values."""
    if type(value) is int:
        return str(value)
    if value == 0:
        return "0"
    if value == int(value) and abs(value) < 1e16:
        # Exact below 2**53; larger floats need the shortest round-trip digits.
        return str(int(value))
    text = repr(value)
    magnitude = abs(value)
    if 1e-6 <= magnitude < 1e21:
        return format(Decimal(text), "f")
    mantissa, _, exponent = text.partition("e")
    sign = "-" if exponent.startswith("-") else "+"
    return f"{mantissa}e{sign}{int(exponent.lstrip('+-'))}"


def utc_text(moment: datetime) -> str:
    text = moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S")
    if moment.microsecond:
        text += f".{moment.microsecond:06d}".rstrip("0")
    return text + "Z"


def canonical_json(members: dict) -> bytes:
    parts = []
    for key in sorted(members):
        value = members[key]
        encoded = (
            json.dumps(value, ensure_ascii=False)
            if isinstance(value, str)
            else canonical_number(value)
        )
        parts.append(f"{json.dumps(key)}:{encoded}")
    return ("{" + ",".join(parts) + "}").encode()


def book_sha256(session: Session, book_id: UUID, tenant_id: UUID) -> str:
    sha = session.scalar(
        select(BookFile.blob_sha256)
        .where(BookFile.book_id == book_id, BookFile.tenant_id == tenant_id)
        .order_by((BookFile.role != "epub"), BookFile.role)
        .limit(1)
    )
    if sha is None:
        raise invalid_op()
    return sha


def session_hash(sha: str, clean: dict) -> bytes:
    members = {
        "book_sha256": sha,
        "client_started_at": utc_text(clean["client_started_at"]),
        "duration_s": clean["duration_s"],
        "start_progression": clean["start_progression"],
        "end_progression": clean["end_progression"],
    }
    if "pages" in clean:
        members["pages"] = clean["pages"]
    return hashlib.sha256(canonical_json(members)).digest()


def estimate_pages(
    session: Session, book_id: UUID, tenant_id: UUID, clean: dict
) -> float | None:
    """§24.2: length-based estimate for an indexed epub, capped by reading speed."""
    blob = session.scalar(
        select(BookFile.blob_sha256).where(
            BookFile.book_id == book_id,
            BookFile.tenant_id == tenant_id,
            BookFile.role == "epub",
            BookFile.index_state == "ready",
        )
    )
    if blob is None:
        return None
    length = session.scalar(
        select(func.coalesce(func.sum(func.length(BookText.text)), 0)).where(
            BookText.blob_sha256 == blob
        )
    )
    span = max(clean["end_progression"] - clean["start_progression"], 0)
    pages = min(span * length / CHARS_PER_PAGE, clean["duration_s"] / SECONDS_PER_PAGE)
    return round(pages, 2)


def apply_session(
    session: Session, user_id: UUID, tenant_id: UUID, device_id: UUID, op: Operation
) -> dict:
    if op.type == "session" and op.action == "add" and op.id is None:
        raise ApiError(
            422,
            "validation_failed",
            "Invalid operation",
            "Invalid sync operation",
            errors=[{"path": "id", "code": "required"}],
        )
    if op.type != "session" or op.action != "add":
        raise invalid_op()
    if op.collection_id is not None or (op.book_id is None) == (op.book is None):
        raise invalid_op()
    clean = validate_session_fields(op.fields, datetime.now(UTC))
    book = resolve_book(session, tenant_id, op)
    if book is None or book.purged_at is not None:
        return {"op_id": str(op.op_id), "status": "gone"}
    digest = session_hash(book_sha256(session, book.id, tenant_id), clean)
    existing = session.get(ReadingSession, (user_id, op.id))
    if existing is not None:
        if existing.payload_hash != digest:
            raise invalid_op("session_id_reused")
    else:
        pages = clean.get("pages")
        if pages is None:
            pages = estimate_pages(session, book.id, tenant_id, clean)
        session.execute(
            insert(ReadingSession)
            .values(
                user_id=user_id,
                id=op.id,
                book_id=book.id,
                device_id=device_id,
                client_started_at=clean["client_started_at"],
                duration_s=clean["duration_s"],
                start_progression=clean["start_progression"],
                end_progression=clean["end_progression"],
                pages=pages,
                payload_hash=digest,
            )
            .on_conflict_do_nothing()
        )
    return {
        "op_id": str(op.op_id),
        "status": "applied",
        "id": str(op.id),
        "book_id": str(existing.book_id if existing else book.id),
    }
