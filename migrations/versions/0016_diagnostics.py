"""Add diagnostics lines uploaded by allow-listed accounts (§25).

Revision ID: 0016_diagnostics
Revises: 0015_reading_sessions
"""

import sqlalchemy as sa
from alembic import op

revision = "0016_diagnostics"
down_revision = "0015_reading_sessions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "diagnostics",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("device_id", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("app_version", sa.Text(), nullable=False),
        sa.Column("build", sa.Text(), nullable=False),
        sa.Column("batch_seq", sa.BigInteger(), nullable=False),
        sa.Column("line_no", sa.Integer(), nullable=False),
        sa.Column("ts", sa.Text(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column(
            "received_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_diagnostics")),
        sa.UniqueConstraint(
            "user_id",
            "device_id",
            "kind",
            "batch_seq",
            "line_no",
            name=op.f("uq_diagnostics_user_id"),
        ),
        sa.CheckConstraint("kind IN ('perf', 'log')", name=op.f("ck_diagnostics_kind")),
    )
    op.create_table(
        "diagnostic_batches",
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("device_id", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("batch_seq", sa.BigInteger(), nullable=False),
        sa.Column(
            "received_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint(
            "user_id",
            "device_id",
            "kind",
            "batch_seq",
            name=op.f("pk_diagnostic_batches"),
        ),
    )
    op.create_index(
        "ix_diagnostic_batches_received", "diagnostic_batches", ["received_at"]
    )
    op.create_index("ix_diagnostics_user_id_id", "diagnostics", ["user_id", "id"])
    op.create_index(
        "ix_diagnostics_user_received", "diagnostics", ["user_id", "received_at"]
    )


def downgrade() -> None:
    op.drop_table("diagnostic_batches")
    op.drop_table("diagnostics")
