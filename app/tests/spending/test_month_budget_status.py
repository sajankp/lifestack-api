"""spec-115 §2.1: one month budget status, shared by pacing/summary/dashboard/briefing."""

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from app.auth.models import User
from app.core.database import postgres
from app.platform.models import Workspace, WorkspaceMembership
from app.spending.models import (
    CategoryGroup,
    SpendingBudget,
    SpendingCategory,
    SpendingTransaction,
)
from app.spending.repository import (
    BudgetRepository,
    CategoryGroupRepository,
    CategoryRepository,
)
from app.spending.service import BudgetService

JUNE = date(2026, 6, 1)


async def _workspace(session, ws_id: int) -> int:
    session.add(
        User(
            id=ws_id,
            email=f"mbs{ws_id}@example.com",
            username=f"mbs{ws_id}",
            hashed_password="x",
        )
    )
    session.add(Workspace(id=ws_id, name=f"MBS {ws_id}"))
    await session.flush()
    session.add(WorkspaceMembership(workspace_id=ws_id, user_id=ws_id, role="owner"))
    await session.flush()
    return ws_id


async def _category(session, ws_id: int, name: str, group_id: int | None = None) -> int:
    cat = SpendingCategory(
        workspace_id=ws_id,
        name=name,
        normalized_name=name.lower(),
        category_group_id=group_id,
        is_system=False,
    )
    session.add(cat)
    await session.flush()
    return cat.id


async def _group(session, ws_id: int, name: str) -> int:
    group = CategoryGroup(workspace_id=ws_id, name=name, normalized_name=name.lower())
    session.add(group)
    await session.flush()
    return group.id


async def _budget(
    session,
    ws_id: int,
    amount: str,
    *,
    category_id: int | None = None,
    group_id: int | None = None,
) -> None:
    session.add(
        SpendingBudget(
            workspace_id=ws_id,
            category_id=category_id,
            category_group_id=group_id,
            amount=Decimal(amount),
            start_month=JUNE,
        )
    )
    await session.flush()


async def _spend(session, ws_id: int, category_id: int, amount: str, day: int = 5) -> None:
    session.add(
        SpendingTransaction(
            workspace_id=ws_id,
            user_id=ws_id,
            category_id=category_id,
            amount=Decimal(amount),
            type="expense",
            occurred_at=datetime(2026, 6, day, 12, 0, tzinfo=UTC),
        )
    )
    await session.flush()


def _service(session) -> BudgetService:
    return BudgetService(
        BudgetRepository(session), CategoryRepository(session), CategoryGroupRepository(session)
    )


@pytest.mark.asyncio
async def test_unbudgeted_spend_does_not_inflate_used_pct(override_database_url):
    """The seeded case: Entertainment $120 / $57.99, total month spend $750.04."""
    async with postgres.async_session_maker() as session:
        ws = await _workspace(session, 7101)
        ent = await _category(session, ws, "Entertainment")
        other = await _category(session, ws, "Everything else")
        await _budget(session, ws, "120.00", category_id=ent)
        await _spend(session, ws, ent, "57.99")
        await _spend(session, ws, other, "692.05")

        status = await _service(session).get_month_budget_status(ws, JUNE)

    assert status.covered_limit == Decimal("120.00")
    assert status.covered_spend == Decimal("57.99")
    assert status.uncovered_spend == Decimal("692.05")
    assert status.total_spend == Decimal("750.04")
    assert status.used_pct == pytest.approx(48.325, abs=0.01)
    assert status.breached_count == 0
    assert [line.category_name for line in status.lines] == ["Entertainment"]
    assert status.lines[0].status == "on_track"


@pytest.mark.asyncio
async def test_category_budget_inside_budgeted_group_is_not_double_counted(override_database_url):
    async with postgres.async_session_maker() as session:
        ws = await _workspace(session, 7102)
        group = await _group(session, ws, "Food")
        a = await _category(session, ws, "Groceries", group)
        b = await _category(session, ws, "Snacks", group)
        c = await _category(session, ws, "Gym")  # outside the group
        await _budget(session, ws, "300.00", group_id=group)
        await _budget(session, ws, "100.00", category_id=a)  # sub-limit of the group
        await _budget(session, ws, "80.00", category_id=c)
        await _spend(session, ws, a, "50.00")
        await _spend(session, ws, b, "40.00")  # covered through the group, no own budget
        await _spend(session, ws, c, "20.00")

        status = await _service(session).get_month_budget_status(ws, JUNE)

    # 300 (group) + 80 (Gym, its group has none); Groceries' 100 is a sub-limit.
    assert status.covered_limit == Decimal("380.00")
    assert status.covered_spend == Decimal("110.00")
    assert status.uncovered_spend == Decimal("0.00")
    assert status.used_pct == pytest.approx(110 / 380 * 100, abs=0.01)
    names = {line.category_group_name or line.category_name for line in status.lines}
    assert names == {"Food", "Groceries", "Gym"}


@pytest.mark.asyncio
async def test_breached_count_counts_each_line_whose_own_spend_exceeds_its_limit(
    override_database_url,
):
    async with postgres.async_session_maker() as session:
        ws = await _workspace(session, 7103)
        group = await _group(session, ws, "Food")
        a = await _category(session, ws, "Groceries", group)
        c = await _category(session, ws, "Gym")
        await _budget(session, ws, "500.00", group_id=group)
        await _budget(session, ws, "100.00", category_id=a)
        await _budget(session, ws, "80.00", category_id=c)
        await _spend(session, ws, a, "150.00")  # over its own 100, group (500) fine
        await _spend(session, ws, c, "80.00")  # exactly at limit: not breached

        status = await _service(session).get_month_budget_status(ws, JUNE)

    assert status.breached_count == 1
    by_name = {line.category_name or line.category_group_name: line for line in status.lines}
    assert by_name["Groceries"].status == "exceeded"
    assert by_name["Food"].status == "on_track"
    assert by_name["Gym"].status == "warning"


@pytest.mark.asyncio
async def test_no_budgets_gives_null_used_pct(override_database_url):
    async with postgres.async_session_maker() as session:
        ws = await _workspace(session, 7104)
        cat = await _category(session, ws, "Misc")
        await _spend(session, ws, cat, "42.00")

        status = await _service(session).get_month_budget_status(ws, JUNE)

    assert status.used_pct is None
    assert status.lines == []
    assert status.covered_limit == Decimal("0")
    assert status.covered_spend == Decimal("0")
    assert status.uncovered_spend == Decimal("42.00")
    assert status.total_spend == Decimal("42.00")
    assert status.breached_count == 0


@pytest.mark.asyncio
async def test_as_of_caps_spend_and_drives_pace_fields(override_database_url):
    async with postgres.async_session_maker() as session:
        ws = await _workspace(session, 7105)
        cat = await _category(session, ws, "Dining")
        await _budget(session, ws, "600.00", category_id=cat)
        await _spend(session, ws, cat, "100.00", day=5)
        await _spend(session, ws, cat, "250.00", day=20)  # after as_of: ignored

        status = await _service(session).get_month_budget_status(ws, JUNE, as_of=date(2026, 6, 10))

    line = status.lines[0]
    assert line.spent == Decimal("100.00")
    assert line.remaining == Decimal("500.00")
    # 100 over 10 elapsed days -> 300 over June's 30 days
    assert line.projected_month_end == Decimal("300.00")
    # 21 days left including the as_of day (matches the briefing's day count)
    assert line.daily_left == (Decimal("500.00") / Decimal(21)).quantize(Decimal("0.01"))
    assert status.total_spend == Decimal("100.00")
