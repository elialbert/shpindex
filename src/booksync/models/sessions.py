"""Reading sessions (spec §24): append-only, per-user, never merged."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Double,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    LargeBinary,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from booksync.db import Base


class ReadingSession(Base):
    __tablename__ = "reading_sessions"

    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), primary_key=True)
    id: Mapped[UUID] = mapped_column(primary_key=True)
    book_id: Mapped[UUID] = mapped_column(ForeignKey("books.id", ondelete="CASCADE"))
    device_id: Mapped[UUID]
    client_started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    duration_s: Mapped[int]
    start_progression: Mapped[float] = mapped_column(Double)
    end_progression: Mapped[float] = mapped_column(Double)
    pages: Mapped[float | None] = mapped_column(Double)
    payload_hash: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["device_id", "user_id"], ["devices.id", "devices.user_id"]
        ),
        CheckConstraint("duration_s BETWEEN 1 AND 86400", name="duration"),
        CheckConstraint(
            "start_progression BETWEEN 0 AND 1 AND end_progression BETWEEN 0 AND 1",
            name="progression",
        ),
        CheckConstraint("pages IS NULL OR pages >= 0", name="pages"),
        CheckConstraint("octet_length(payload_hash) = 32", name="hash"),
        Index("ix_reading_sessions_user_started", "user_id", "client_started_at", "id"),
        Index(
            "ix_reading_sessions_user_book_started",
            "user_id",
            "book_id",
            "client_started_at",
        ),
        Index("ix_reading_sessions_book_id", "book_id"),
    )
