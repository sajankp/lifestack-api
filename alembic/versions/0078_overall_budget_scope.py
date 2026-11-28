"""Allow an overall monthly limit in spending_budgets (spec-113 step 5, §4.2).

A budget row with neither a category nor a category group is the workspace's **overall** limit for
the months it covers. ``ck_budget_scope`` used to demand exactly one scope; it now only forbids
setting both. A partial unique index allows one overall row per ``(workspace, start_month)``; the
service rejects overlapping ranges, as it does for category and group budgets.

The downgrade deletes overall rows (the old constraint cannot hold them) before restoring it.
"""

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0078_overall_budget_scope"
down_revision: str | None = "0077_tax_loss_carry_forward"
branch_labels: str | None = None
depends_on: str | None = None

OVERALL_INDEX = "uq_spending_budgets_overall_start"


def upgrade() -> None:
    op.drop_constraint("ck_budget_scope", "spending_budgets", type_="check")
    op.create_check_constraint(
        "ck_budget_scope",
        "spending_budgets",
        "NOT (category_id IS NOT NULL AND category_group_id IS NOT NULL)",
    )
    op.create_index(
        OVERALL_INDEX,
        "spending_budgets",
        ["workspace_id", "start_month"],
        unique=True,
        postgresql_where=sa.text("category_id IS NULL AND category_group_id IS NULL"),
    )


def downgrade() -> None:
    op.execute(
        "DELETE FROM spending_budgets WHERE category_id IS NULL AND category_group_id IS NULL"
    )
    op.drop_index(OVERALL_INDEX, table_name="spending_budgets")
    op.drop_constraint("ck_budget_scope", "spending_budgets", type_="check")
    op.create_check_constraint(
        "ck_budget_scope",
        "spending_budgets",
        "(category_id IS NULL) != (category_group_id IS NULL)",
    )
