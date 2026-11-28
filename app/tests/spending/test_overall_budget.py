"""spec-113 step 5 (§4.2): an optional overall monthly limit (migration 0078).

An overall budget is a ``spending_budgets`` row with neither a category nor a group. It limits
*all* of the month's spend, including spend no category or group budget covers.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import date
from decimal import Decimal

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from alembic import command
from app.config import settings
from app.core.database import postgres
from app.core.exceptions import ConflictError
from app.spending.models import SpendingBudget
from app.spending.schemas import BudgetCreate, BudgetUpdate
from app.tests.spending.test_month_budget_status import (
    JUNE,
    _budget,
    _category,
    _group,
    _service,
    _spend,
    _workspace,
)

REVISION = "0078_overall_budget_scope"
PREVIOUS = "0077_tax_loss_carry_forward"


# ---------------------------------------------------------------------------
# Schema and service
# ---------------------------------------------------------------------------


def test_budget_create_accepts_no_scope_as_the_overall_limit():
    overall = BudgetCreate(amount=Decimal("1500.00"), start_month=JUNE)
    assert overall.category_id is None and overall.category_group_id is None


def test_budget_create_still_rejects_both_scopes_at_once():
    with pytest.raises(PydanticValidationError):
        BudgetCreate(
            category_id=uuid.uuid4(),
            category_group_id=uuid.uuid4(),
            amount=Decimal("10.00"),
            start_month=JUNE,
        )


@pytest.mark.asyncio
async def test_create_overall_budget_and_read_it_back(override_database_url):
    async with postgres.async_session_maker() as session:
        ws = await _workspace(session, 7301)
        created = await _service(session).create_budget(
            ws, BudgetCreate(amount=Decimal("2000.00"), start_month=JUNE)
        )
        assert created.category_id is None and created.category_group_id is None
        listed, total = await _service(session).list_budgets(ws, month_start=JUNE)
    assert total == 1 and listed[0].amount == Decimal("2000.00")


@pytest.mark.asyncio
async def test_a_second_overall_budget_for_the_same_months_is_a_conflict(override_database_url):
    async with postgres.async_session_maker() as session:
        ws = await _workspace(session, 7302)
        service = _service(session)
        await service.create_budget(ws, BudgetCreate(amount=Decimal("2000.00"), start_month=JUNE))
        with pytest.raises(ConflictError):
            await service.create_budget(
                ws, BudgetCreate(amount=Decimal("2500.00"), start_month=JUNE)
            )
        # An open-ended row overlaps every later month too.
        with pytest.raises(ConflictError):
            await service.create_budget(
                ws, BudgetCreate(amount=Decimal("2500.00"), start_month=date(2026, 9, 1))
            )


@pytest.mark.asyncio
async def test_an_overall_budget_does_not_collide_with_category_or_group_budgets(
    override_database_url,
):
    """The overlap check must not read 'no scope' as 'any row whose group is null'."""
    async with postgres.async_session_maker() as session:
        ws = await _workspace(session, 7303)
        cat = await _category(session, ws, "Groceries")
        group = await _group(session, ws, "Food")
        await _budget(session, ws, "100.00", category_id=cat)
        await _budget(session, ws, "300.00", group_id=group)

        created = await _service(session).create_budget(
            ws, BudgetCreate(amount=Decimal("2000.00"), start_month=JUNE)
        )
        assert created.id is not None

        # ...and a category budget is still allowed next to the overall row.
        other = await _category(session, ws, "Gym")
        await _budget(session, ws, "50.00", category_id=other)


@pytest.mark.asyncio
async def test_overall_budget_can_be_closed_and_replaced(override_database_url):
    async with postgres.async_session_maker() as session:
        ws = await _workspace(session, 7304)
        service = _service(session)
        first = await service.create_budget(
            ws, BudgetCreate(amount=Decimal("2000.00"), start_month=JUNE)
        )
        await service.update_budget(ws, first.public_id, BudgetUpdate(end_month=date(2026, 8, 1)))
        second = await service.create_budget(
            ws, BudgetCreate(amount=Decimal("2400.00"), start_month=date(2026, 9, 1))
        )
    assert second.amount == Decimal("2400.00")


# ---------------------------------------------------------------------------
# MonthBudgetStatus.overall
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_status_has_no_overall_line_without_an_overall_budget(override_database_url):
    async with postgres.async_session_maker() as session:
        ws = await _workspace(session, 7311)
        cat = await _category(session, ws, "Groceries")
        await _budget(session, ws, "100.00", category_id=cat)
        await _spend(session, ws, cat, "40.00")
        status = await _service(session).get_month_budget_status(ws, JUNE)
    assert status.overall is None


@pytest.mark.asyncio
async def test_overall_line_covers_spend_that_no_other_budget_covers(override_database_url):
    async with postgres.async_session_maker() as session:
        ws = await _workspace(session, 7312)
        budgeted = await _category(session, ws, "Groceries")
        unbudgeted = await _category(session, ws, "Everything else")
        await _budget(session, ws, "100.00", category_id=budgeted)
        await _budget(session, ws, "1000.00")  # overall
        await _spend(session, ws, budgeted, "40.00")
        await _spend(session, ws, unbudgeted, "460.00")
        status = await _service(session).get_month_budget_status(ws, JUNE)

    assert status.overall is not None
    assert status.overall.kind == "overall"
    assert status.overall.limit == Decimal("1000.00")
    assert status.overall.spent == Decimal("500.00")  # all spend, covered or not
    assert status.overall.remaining == Decimal("500.00")
    assert status.overall.used_pct == pytest.approx(50.0)
    assert status.overall.status == "on_track"
    # The covered/uncovered rule (spec-115) is untouched by an overall limit.
    assert status.covered_limit == Decimal("100.00")
    assert status.covered_spend == Decimal("40.00")
    assert status.uncovered_spend == Decimal("460.00")
    assert [line.category_name for line in status.lines] == ["Groceries"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("spent", "expected"),
    [
        ("899.00", "on_track"),
        ("900.00", "warning"),
        ("1000.00", "warning"),
        ("1000.01", "exceeded"),
    ],
)
async def test_overall_status_uses_the_same_thresholds_as_other_lines(
    override_database_url, spent, expected
):
    async with postgres.async_session_maker() as session:
        ws = await _workspace(session, 7313 + int(Decimal(spent)))
        cat = await _category(session, ws, "Anything")
        await _budget(session, ws, "1000.00")
        await _spend(session, ws, cat, spent)
        status = await _service(session).get_month_budget_status(ws, JUNE)
    assert status.overall is not None and status.overall.status == expected


@pytest.mark.asyncio
async def test_overall_limit_is_not_counted_as_a_covered_limit_or_a_breach(override_database_url):
    """An overall limit is its own line: it must not inflate used_pct or breached_count."""
    async with postgres.async_session_maker() as session:
        ws = await _workspace(session, 7330)
        cat = await _category(session, ws, "Anything")
        await _budget(session, ws, "100.00")  # overall, blown by the spend below
        await _spend(session, ws, cat, "250.00")
        status = await _service(session).get_month_budget_status(ws, JUNE)
    assert status.overall is not None and status.overall.status == "exceeded"
    assert status.breached_count == 0
    assert status.covered_limit == Decimal("0")
    assert status.used_pct is None


@pytest.mark.asyncio
async def test_category_budget_totals_ignore_the_overall_row(override_database_url):
    async with postgres.async_session_maker() as session:
        ws = await _workspace(session, 7331)
        cat = await _category(session, ws, "Groceries")
        await _budget(session, ws, "100.00", category_id=cat)
        await _budget(session, ws, "5000.00")
        total = await _service(session).get_month_total_budget(ws, JUNE)
    assert total == Decimal("100.00")


# ---------------------------------------------------------------------------
# Database constraint and migration
# ---------------------------------------------------------------------------


def test_there_is_exactly_one_alembic_head():
    """Renumber after a rebase if main moved: two heads break `alembic upgrade head`."""
    script = ScriptDirectory.from_config(Config("alembic.ini"))
    assert len(script.get_heads()) == 1  # later migrations extend the chain; one head only


@pytest.mark.asyncio
async def test_database_allows_one_overall_row_per_start_month(override_database_url):
    async with postgres.async_session_maker() as session:
        ws = await _workspace(session, 7340)
        await _budget(session, ws, "100.00")
        session.add(SpendingBudget(workspace_id=ws, amount=Decimal("200.00"), start_month=JUNE))
        with pytest.raises(IntegrityError):
            await session.flush()
        await session.rollback()


@pytest.mark.asyncio
async def test_migration_downgrades_and_upgrades(race_engine, monkeypatch):
    """Run 0078 both ways on a private clone; the downgrade drops overall rows it cannot keep."""
    url = race_engine.url.render_as_string(hide_password=False)
    monkeypatch.setattr(settings, "DATABASE_URL", url)
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", settings.sync_database_url)

    async with AsyncSession(race_engine) as session:
        ws = await _workspace(session, 990)
        await _budget(session, ws, "100.00")  # an overall row
        await session.commit()

    await asyncio.to_thread(command.downgrade, config, PREVIOUS)
    async with race_engine.connect() as conn:
        remaining = (await conn.execute(text("select count(*) from spending_budgets"))).scalar()
    assert remaining == 0  # the overall row could not survive the old constraint

    async with AsyncSession(race_engine) as session:
        session.add(SpendingBudget(workspace_id=990, amount=Decimal("100.00"), start_month=JUNE))
        with pytest.raises(IntegrityError):
            await session.flush()
        await session.rollback()

    await asyncio.to_thread(command.upgrade, config, "head")
    async with race_engine.connect() as conn:
        version = (await conn.execute(text("select version_num from alembic_version"))).scalar()
    assert version == ScriptDirectory.from_config(config).get_current_head()
