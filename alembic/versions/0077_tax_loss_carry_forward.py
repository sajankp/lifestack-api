"""Brought-forward capital losses for the tax estimate (spec-114 T2).

Adds ``tax_loss_carry_forward``: the losses the owner's filed return (ITR Schedule CFL) lets them
bring into a financial year, one row per ``(workspace, applies_to_fy, arising_fy, term)``. The
estimate reads them after the current year's set-off; nothing is written back, because next year's
rows come from next year's return.

The downgrade drops the table and the losses recorded in it.
"""

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0077_tax_loss_carry_forward"
down_revision: str | None = "0076_todo_title_and_category"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.create_table(
        "tax_loss_carry_forward",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("public_id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Integer(), nullable=False),
        sa.Column("applies_to_fy", sa.String(length=7), nullable=False),
        sa.Column("arising_fy", sa.String(length=7), nullable=False),
        sa.Column("term", sa.String(length=10), nullable=False),
        sa.Column("amount_inr", sa.Numeric(precision=18, scale=2), nullable=False),
        sa.Column("note", sa.String(length=200), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"], ["workspaces.id"], name="fk_tax_loss_carry_forward_workspace"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "workspace_id",
            "applies_to_fy",
            "arising_fy",
            "term",
            name="uq_tax_loss_carry_forward_key",
        ),
        sa.CheckConstraint("arising_fy < applies_to_fy", name="ck_tax_loss_cf_arising_before"),
        sa.CheckConstraint("amount_inr > 0", name="ck_tax_loss_cf_amount_positive"),
        sa.CheckConstraint("term IN ('short_term', 'long_term')", name="ck_tax_loss_cf_term"),
    )
    op.create_index(
        "ix_tax_loss_carry_forward_public_id", "tax_loss_carry_forward", ["public_id"], unique=True
    )
    op.create_index(
        "ix_tax_loss_carry_forward_workspace_id", "tax_loss_carry_forward", ["workspace_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_tax_loss_carry_forward_workspace_id", table_name="tax_loss_carry_forward")
    op.drop_index("ix_tax_loss_carry_forward_public_id", table_name="tax_loss_carry_forward")
    op.drop_table("tax_loss_carry_forward")
