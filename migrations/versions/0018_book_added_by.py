"""Record who added each book (task 0048).

Revision ID: 0018_book_added_by
Revises: 0017_diagnostics_kinds
"""

import sqlalchemy as sa
from alembic import op

revision = "0018_book_added_by"
down_revision = "0017_diagnostics_kinds"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "books",
        sa.Column(
            "added_by_user_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", name=op.f("fk_books_added_by_user_id_users")),
            nullable=True,
        ),
    )
    # Uploads rows are deleted once consumed, so there is no link to follow.
    # Backfill only where one person could have added the book: a tenant with a
    # single member and no recorded departures (a leaver may have added books).
    op.execute(
        """
        UPDATE books SET added_by_user_id = only_member.id
        FROM (
            SELECT MIN(id::text)::uuid AS id, tenant_id
            FROM users
            WHERE tenant_id NOT IN (
                SELECT tenant_id FROM team_visibility_tombstones
            )
            GROUP BY tenant_id
            HAVING COUNT(*) = 1
        ) AS only_member
        WHERE books.tenant_id = only_member.tenant_id
        """
    )


def downgrade() -> None:
    op.drop_column("books", "added_by_user_id")
