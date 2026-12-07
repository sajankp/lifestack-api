"""Add company.theme and workspace sector->theme mappings (spec-117)."""

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0080_company_themes"
down_revision: str | None = "0079_instrument_lock_in"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.add_column(
        "investing_companies",
        sa.Column("theme", sa.String(length=64), nullable=True),
    )
    op.create_table(
        "investing_sector_theme_mappings",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("public_id", sa.Uuid(), nullable=False),
        sa.Column(
            "workspace_id",
            sa.Integer(),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("sector", sa.String(length=100), nullable=False),
        sa.Column("theme", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "workspace_id", "sector", name="uq_investing_sector_theme_workspace_sector"
        ),
    )
    op.create_index(
        "ix_investing_sector_theme_mappings_public_id",
        "investing_sector_theme_mappings",
        ["public_id"],
        unique=True,
    )
    op.create_index(
        "ix_investing_sector_theme_mappings_workspace_id",
        "investing_sector_theme_mappings",
        ["workspace_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_investing_sector_theme_mappings_workspace_id",
        table_name="investing_sector_theme_mappings",
    )
    op.drop_index(
        "ix_investing_sector_theme_mappings_public_id",
        table_name="investing_sector_theme_mappings",
    )
    op.drop_table("investing_sector_theme_mappings")
    op.drop_column("investing_companies", "theme")
