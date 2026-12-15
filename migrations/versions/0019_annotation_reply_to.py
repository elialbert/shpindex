"""Optional reply_to reference on annotations (task 0050).

Revision ID: 0019_annotation_reply_to
Revises: 0018_book_added_by
"""

import sqlalchemy as sa
from alembic import op

revision = "0019_annotation_reply_to"
down_revision = "0018_book_added_by"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("annotations", sa.Column("reply_to_user_id", sa.Uuid()))
    op.add_column("annotations", sa.Column("reply_to_annotation_id", sa.Uuid()))
    op.create_check_constraint(
        "reply_to_both_or_neither",
        "annotations",
        "(reply_to_user_id IS NULL) = (reply_to_annotation_id IS NULL)",
    )


def downgrade() -> None:
    op.drop_constraint("reply_to_both_or_neither", "annotations", type_="check")
    op.drop_column("annotations", "reply_to_annotation_id")
    op.drop_column("annotations", "reply_to_user_id")
