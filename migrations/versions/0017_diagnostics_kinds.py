"""Allow diagnostics kinds crash, metrics and report (§25).

Revision ID: 0017_diagnostics_kinds
Revises: 0016_diagnostics
"""

from alembic import op

revision = "0017_diagnostics_kinds"
down_revision = "0016_diagnostics"
branch_labels = None
depends_on = None

NAME = "ck_diagnostics_kind"
TABLE = "diagnostics"


def upgrade() -> None:
    op.drop_constraint(op.f(NAME), TABLE, type_="check")
    op.create_check_constraint(
        op.f(NAME), TABLE, "kind IN ('perf', 'log', 'crash', 'metrics', 'report')"
    )


def downgrade() -> None:
    op.execute("DELETE FROM diagnostics WHERE kind NOT IN ('perf', 'log')")
    op.execute("DELETE FROM diagnostic_batches WHERE kind NOT IN ('perf', 'log')")
    op.drop_constraint(op.f(NAME), TABLE, type_="check")
    op.create_check_constraint(op.f(NAME), TABLE, "kind IN ('perf', 'log')")
