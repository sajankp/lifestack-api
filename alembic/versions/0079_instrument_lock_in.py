"""Add an optional lock-in to investing_instruments (spec-113 step 6, §5.5).

``lock_in_months`` marks an instrument whose units cannot be sold for a number of months after each
purchase (ELSS: 36). It is a workspace fact set by the owner, so it sits beside
``exchange_country_override`` on the instrument row and is never filled in automatically. NULL means
no lock-in. The check keeps the value to a sensible range; the downgrade drops the column.
"""

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0079_instrument_lock_in"
down_revision: str | None = "0078_overall_budget_scope"
branch_labels: str | None = None
depends_on: str | None = None

CHECK = "ck_investing_instruments_lock_in_months"


def upgrade() -> None:
    op.add_column(
        "investing_instruments",
        sa.Column("lock_in_months", sa.Integer(), nullable=True),
    )
    op.create_check_constraint(
        CHECK,
        "investing_instruments",
        "lock_in_months IS NULL OR (lock_in_months >= 1 AND lock_in_months <= 120)",
    )


def downgrade() -> None:
    op.drop_constraint(CHECK, "investing_instruments", type_="check")
    op.drop_column("investing_instruments", "lock_in_months")
