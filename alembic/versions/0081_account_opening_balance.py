"""Add accounts.opening_balance for derived cash balances (spec-122)."""

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0081_account_opening_balance"
down_revision: str | None = "0080_company_themes"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.add_column(
        "accounts",
        sa.Column(
            "opening_balance",
            sa.Numeric(precision=14, scale=2),
            nullable=False,
            server_default="0",
        ),
    )


def downgrade() -> None:
    op.drop_column("accounts", "opening_balance")
