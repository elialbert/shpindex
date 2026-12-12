"""Add reading sessions and book reading status (§24).

Revision ID: 0015_reading_sessions
Revises: 0014_user_prefs
"""

import sqlalchemy as sa
from alembic import op

revision = "0015_reading_sessions"
down_revision = "0014_user_prefs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "reading_sessions",
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "book_id",
            sa.Uuid(),
            sa.ForeignKey("books.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("device_id", sa.Uuid(), nullable=False),
        sa.Column("client_started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("duration_s", sa.Integer(), nullable=False),
        sa.Column("start_progression", sa.Double(), nullable=False),
        sa.Column("end_progression", sa.Double(), nullable=False),
        sa.Column("pages", sa.Double()),
        sa.Column("payload_hash", sa.LargeBinary(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("user_id", "id", name=op.f("pk_reading_sessions")),
        sa.ForeignKeyConstraint(
            ["device_id", "user_id"],
            ["devices.id", "devices.user_id"],
            name=op.f("fk_reading_sessions_device_id_devices"),
        ),
        sa.CheckConstraint(
            "duration_s BETWEEN 1 AND 86400", name=op.f("ck_reading_sessions_duration")
        ),
        sa.CheckConstraint(
            "start_progression BETWEEN 0 AND 1 AND end_progression BETWEEN 0 AND 1",
            name=op.f("ck_reading_sessions_progression"),
        ),
        sa.CheckConstraint(
            "pages IS NULL OR pages >= 0", name=op.f("ck_reading_sessions_pages")
        ),
        sa.CheckConstraint(
            "octet_length(payload_hash) = 32", name=op.f("ck_reading_sessions_hash")
        ),
    )
    op.create_index(
        "ix_reading_sessions_user_started",
        "reading_sessions",
        ["user_id", "client_started_at", "id"],
    )
    op.create_index(
        "ix_reading_sessions_user_book_started",
        "reading_sessions",
        ["user_id", "book_id", "client_started_at"],
    )
    op.create_index("ix_reading_sessions_book_id", "reading_sessions", ["book_id"])
    op.add_column(
        "book_states",
        sa.Column(
            "status",
            sa.Text(),
        ),
    )
    op.add_column("book_states", sa.Column("started_at", sa.Date()))
    op.add_column("book_states", sa.Column("finished_at", sa.Date()))
    op.add_column("book_states", sa.Column("rating", sa.Numeric(2, 1)))
    op.create_check_constraint(
        op.f("ck_book_states_status"),
        "book_states",
        "status IN ('want', 'reading', 'finished', 'dnf')",
    )
    op.create_check_constraint(
        op.f("ck_book_states_rating"),
        "book_states",
        "rating BETWEEN 0.5 AND 5.0 AND (rating * 2) = round(rating * 2)",
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_book_states_rating"), "book_states")
    op.drop_constraint(op.f("ck_book_states_status"), "book_states")
    for column in ("rating", "finished_at", "started_at", "status"):
        op.drop_column("book_states", column)
    op.drop_table("reading_sessions")
