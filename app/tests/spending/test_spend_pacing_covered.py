"""spec-115 §2.1: spend pacing compares covered spend with covered limits."""

from decimal import Decimal

import pytest

from app.core.database import postgres
from app.spending.repository import BudgetRepository, CategoryGroupRepository, CategoryRepository
from app.spending.service import BudgetService
from app.tests.spending.test_month_budget_status import (
    JUNE,
    _budget,
    _category,
    _group,
    _spend,
    _workspace,
)


def _service(session) -> BudgetService:
    return BudgetService(
        BudgetRepository(session), CategoryRepository(session), CategoryGroupRepository(session)
    )


@pytest.mark.asyncio
async def test_seeded_case_is_not_over_budget(override_database_url):
    """Entertainment $120 / $57.99 with $750.04 total spend used to read 625% over budget."""
    async with postgres.async_session_maker() as session:
        ws = await _workspace(session, 7201)
        ent = await _category(session, ws, "Entertainment")
        other = await _category(session, ws, "Everything else")
        await _budget(session, ws, "120.00", category_id=ent)
        await _spend(session, ws, ent, "57.99")
        await _spend(session, ws, other, "692.05")

        pacing = await _service(session).get_spend_pacing(ws, JUNE)

    assert pacing.status != "over_pacing"
    assert pacing.status == "under_budget"
    assert pacing.total_budget == Decimal("120.00")
    assert pacing.budget_consumed_pct == pytest.approx(48.33, abs=0.01)
    assert pacing.covered_spend == Decimal("57.99")
    assert pacing.uncovered_spend == Decimal("692.05")
    assert pacing.breached_count == 0
    # All-spend fields keep their meaning (additive change).
    assert pacing.actual_spend == Decimal("750.04")


@pytest.mark.asyncio
async def test_group_sub_limit_is_not_added_to_the_total_budget(override_database_url):
    async with postgres.async_session_maker() as session:
        ws = await _workspace(session, 7202)
        group = await _group(session, ws, "Food")
        a = await _category(session, ws, "Groceries", group)
        await _budget(session, ws, "300.00", group_id=group)
        await _budget(session, ws, "100.00", category_id=a)
        await _spend(session, ws, a, "150.00")

        pacing = await _service(session).get_spend_pacing(ws, JUNE)

    assert pacing.total_budget == Decimal("300.00")  # was 400 (double count)
    assert pacing.budget_consumed_pct == pytest.approx(50.0, abs=0.01)
    assert pacing.breached_count == 1  # Groceries is over its own 100


@pytest.mark.asyncio
async def test_pacing_without_budgets_is_no_budget(override_database_url):
    async with postgres.async_session_maker() as session:
        ws = await _workspace(session, 7203)
        cat = await _category(session, ws, "Misc")
        await _spend(session, ws, cat, "42.00")

        pacing = await _service(session).get_spend_pacing(ws, JUNE)

    assert pacing.status == "no_budget"
    assert pacing.total_budget is None
    assert pacing.budget_consumed_pct is None
    assert pacing.uncovered_spend == Decimal("42.00")
    assert pacing.covered_spend == Decimal("0")
