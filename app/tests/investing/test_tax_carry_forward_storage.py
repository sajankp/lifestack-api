"""spec-114 T2: the tax_loss_carry_forward table (migration 0077)."""

from __future__ import annotations

import asyncio
from decimal import Decimal

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from alembic import command
from app.auth.models import User
from app.config import settings
from app.core.database import postgres
from app.finance.models import TaxLossCarryForward
from app.platform.models import Workspace, WorkspaceMembership

REVISION = "0078_overall_budget_scope"
PREVIOUS = "0076_todo_title_and_category"
TAX_REVISION = "0077_tax_loss_carry_forward"


def test_there_is_exactly_one_alembic_head():
    """Renumber after a rebase if main moved: two heads break `alembic upgrade head`."""
    script = ScriptDirectory.from_config(Config("alembic.ini"))
    assert len(script.get_heads()) == 1  # later migrations extend the chain; one head only
    assert script.get_revision(REVISION).down_revision == TAX_REVISION


async def _workspace(session, ws_id: int) -> int:
    session.add(
        User(
            id=ws_id,
            email=f"cf{ws_id}@example.com",
            username=f"cf{ws_id}",
            hashed_password="x",
        )
    )
    session.add(Workspace(id=ws_id, name=f"CF {ws_id}"))
    await session.flush()
    session.add(WorkspaceMembership(workspace_id=ws_id, user_id=ws_id, role="owner"))
    await session.flush()
    return ws_id


def _row(ws: int, **overrides) -> TaxLossCarryForward:
    values = {
        "workspace_id": ws,
        "applies_to_fy": "2026-27",
        "arising_fy": "2024-25",
        "term": "short_term",
        "amount_inr": Decimal("30000.00"),
    }
    values.update(overrides)
    return TaxLossCarryForward(**values)


@pytest.mark.asyncio
async def test_a_valid_row_round_trips(override_database_url):
    async with postgres.async_session_maker() as session:
        ws = await _workspace(session, 8101)
        row = _row(ws, note="ITR AY 2026-27 Schedule CFL")
        session.add(row)
        await session.flush()
        assert row.id is not None and row.public_id is not None
        assert row.created_at is not None and row.updated_at is not None
        await session.refresh(row)
        assert (row.amount_inr, row.term, row.note) == (
            Decimal("30000.00"),
            "short_term",
            "ITR AY 2026-27 Schedule CFL",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("overrides", "why"),
    [
        ({"arising_fy": "2026-27"}, "arising must be before applies_to"),
        ({"arising_fy": "2027-28"}, "arising after applies_to"),
        ({"amount_inr": Decimal("0")}, "amount must be positive"),
        ({"amount_inr": Decimal("-5")}, "amount must be positive"),
        ({"term": "mid_term"}, "term must be short_term or long_term"),
    ],
)
async def test_check_constraints_reject_bad_rows(override_database_url, overrides, why):
    async with postgres.async_session_maker() as session:
        ws = await _workspace(session, 8102)
        session.add(_row(ws, **overrides))
        with pytest.raises(IntegrityError):
            await session.flush()
        await session.rollback()


@pytest.mark.asyncio
async def test_unique_per_workspace_year_arising_and_term(override_database_url):
    async with postgres.async_session_maker() as session:
        ws = await _workspace(session, 8103)
        other = await _workspace(session, 8104)
        session.add(_row(ws))
        # Same key in another workspace, and a different term / arising year, are all fine.
        session.add(_row(other))
        session.add(_row(ws, term="long_term"))
        session.add(_row(ws, arising_fy="2023-24"))
        await session.flush()
        session.add(_row(ws))  # the duplicate
        with pytest.raises(IntegrityError):
            await session.flush()
        await session.rollback()


@pytest.mark.asyncio
async def test_rows_are_removed_with_their_workspace_fk(override_database_url):
    async with postgres.async_session_maker() as session:
        session.add(_row(999_999))  # no such workspace
        with pytest.raises(IntegrityError):
            await session.flush()
        await session.rollback()


@pytest.mark.asyncio
async def test_migration_downgrades_and_upgrades(race_engine, monkeypatch):
    """Run the real migration both ways on a private clone of the migrated database."""
    url = race_engine.url.render_as_string(hide_password=False)
    monkeypatch.setattr(settings, "DATABASE_URL", url)
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", settings.sync_database_url)

    async def tables() -> set[str]:
        async with race_engine.connect() as conn:
            return await conn.run_sync(lambda c: set(inspect(c).get_table_names()))

    assert "tax_loss_carry_forward" in await tables()

    # env.py drives its own event loop, so alembic runs in a worker thread.
    await asyncio.to_thread(command.downgrade, config, PREVIOUS)
    assert "tax_loss_carry_forward" not in await tables()

    await asyncio.to_thread(command.upgrade, config, "head")
    assert "tax_loss_carry_forward" in await tables()

    async with race_engine.connect() as conn:
        columns = await conn.run_sync(
            lambda c: {col["name"] for col in inspect(c).get_columns("tax_loss_carry_forward")}
        )
        unique = await conn.run_sync(
            lambda c: {
                u["name"]: u["column_names"]
                for u in inspect(c).get_unique_constraints("tax_loss_carry_forward")
            }
        )
        version = (await conn.execute(text("select version_num from alembic_version"))).scalar()
    assert columns >= {
        "id",
        "public_id",
        "workspace_id",
        "applies_to_fy",
        "arising_fy",
        "term",
        "amount_inr",
        "note",
        "created_at",
        "updated_at",
    }
    assert ["workspace_id", "applies_to_fy", "arising_fy", "term"] in unique.values()
    assert version == ScriptDirectory.from_config(config).get_current_head()
