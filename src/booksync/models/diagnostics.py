"""Opt-in diagnostics lines (§25) uploaded by allow-listed accounts."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    PrimaryKeyConstraint,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from booksync.db import Base


class Diagnostic(Base):
    __tablename__ = "diagnostics"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    device_id: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text)
    app_version: Mapped[str] = mapped_column(Text)
    build: Mapped[str] = mapped_column(Text)
    batch_seq: Mapped[int] = mapped_column(BigInteger)
    line_no: Mapped[int]
    ts: Mapped[str] = mapped_column(Text)
    text: Mapped[str] = mapped_column(Text)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint("user_id", "device_id", "kind", "batch_seq", "line_no"),
        CheckConstraint(
            "kind IN ('perf', 'log', 'crash', 'metrics', 'report')", name="kind"
        ),
        Index("ix_diagnostics_user_id_id", "user_id", "id"),
        Index("ix_diagnostics_user_received", "user_id", "received_at"),
    )


class DiagnosticBatch(Base):
    """Receipt that a batch key was accepted, independent of retained lines."""

    __tablename__ = "diagnostic_batches"

    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    device_id: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text)
    batch_seq: Mapped[int] = mapped_column(BigInteger)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    __table_args__ = (
        PrimaryKeyConstraint("user_id", "device_id", "kind", "batch_seq"),
        Index("ix_diagnostic_batches_received", "received_at"),
    )
