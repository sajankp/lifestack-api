from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.application.workflows import DashboardSummaryWorkflow
from app.dashboard.schemas import DashboardSummary
from app.tests.dashboard.test_briefing_workflow import _budget_line, _budget_status


@pytest.fixture
def mock_todo_service():
    return AsyncMock()


@pytest.fixture
def mock_transaction_service():
    return AsyncMock()


@pytest.fixture
def mock_budget_service():
    return AsyncMock()


@pytest.fixture
def mock_investing_service():
    return AsyncMock()


@pytest.fixture
def service(
    mock_todo_service, mock_transaction_service, mock_budget_service, mock_investing_service
):
    return DashboardSummaryWorkflow(
        todo_service=mock_todo_service,
        transaction_service=mock_transaction_service,
        budget_service=mock_budget_service,
        investing_performance_service=mock_investing_service,
    )


@pytest.mark.asyncio
async def test_get_summary_success(
    service,
    mock_todo_service,
    mock_transaction_service,
    mock_budget_service,
    mock_investing_service,
):
    workspace_id = 1

    # 1. Setup Todos mock returns
    mock_todo = MagicMock()
    mock_todo.public_id = "abc-123"
    mock_todo.title = "Review Budget"
    mock_todo.due_date = datetime(2026, 5, 26, 12, 0, 0, tzinfo=UTC)
    mock_todo.priority = "high"

    mock_todo_service.get_summary_counts.return_value = (10, 2)
    mock_todo_service.get_next_due_items.return_value = [mock_todo]
    mock_todo_service.get_active_guardrail_todo_count.return_value = 3

    # 2. Setup Spending mock returns
    # Category totals for month_spent + top overspent categories calculation
    mock_transaction_service.get_category_totals.return_value = {
        101: Decimal("120.00"),  # budget 100 -> overspend 20
        102: Decimal("300.00"),  # budget 200 -> overspend 100
        103: Decimal("50.00"),  # budget 100 -> overspend 0 (no overspend)
        104: Decimal("90.00"),  # no budget -> skipped
    }

    budget1 = MagicMock(category_id=101, amount=Decimal("100.00"))
    budget2 = MagicMock(category_id=102, amount=Decimal("200.00"))
    budget3 = MagicMock(category_id=103, amount=Decimal("100.00"))

    mock_budget_service.list_budgets.return_value = ([budget1, budget2, budget3], 3)
    mock_budget_service.get_month_budget_status.return_value = _budget_status()

    # 3. Setup Investing mock returns
    mock_investing_summary = MagicMock(
        portfolio_value=Decimal("50000.00"),
        invested_value=Decimal("42000.00"),
        total_gain_loss=Decimal("8000.00"),
        total_gain_loss_pct=Decimal("19.05"),
        daily_change=Decimal("-150.25"),
        daily_change_pct=Decimal("-0.30"),
        snapshot_date=datetime(2026, 5, 26, tzinfo=UTC).date(),
        previous_snapshot_date=datetime(2026, 5, 25, tzinfo=UTC).date(),
        valuation_status="current",
        holdings_count=8,
        cash_total=Decimal("1000.00"),
    )
    mock_investing_service.summary.return_value = mock_investing_summary

    # Run service method
    summary = await service.get_summary(workspace_id)

    # Asserts
    assert isinstance(summary, DashboardSummary)

    # Todos Summary
    assert summary.todos.status == "available"
    assert summary.todos.open_count == 10
    assert summary.todos.overdue_count == 2
    assert summary.todos.active_guardrail_todo_count == 3
    assert len(summary.todos.next_due_items) == 1
    assert summary.todos.next_due_items[0]["title"] == "Review Budget"

    # Spending Summary
    assert summary.spending.status == "available"
    assert summary.spending.month_spent == Decimal("560.00")

    # Check top overspent categories sorting and filtration
    # Category 102 overspend = 100, ratio = 1.5
    # Category 101 overspend = 20, ratio = 1.2
    # Others have no overspend or no budget
    assert len(summary.spending.top_overspent_categories) == 2
    assert summary.spending.top_overspent_categories[0]["category_id"] == 102
    assert summary.spending.top_overspent_categories[0]["overspend"] == Decimal("100.00")
    assert summary.spending.top_overspent_categories[1]["category_id"] == 101
    assert summary.spending.top_overspent_categories[1]["overspend"] == Decimal("20.00")

    # Investing Summary
    assert summary.investing.status == "available"
    assert summary.investing.portfolio_value == Decimal("50000.00")
    assert summary.investing.invested_value == Decimal("42000.00")
    assert summary.investing.total_gain_loss == Decimal("8000.00")
    assert summary.investing.daily_change == Decimal("-150.25")
    assert summary.investing.cash_total == Decimal("1000.00")
    assert summary.investing.holdings_count == 8


@pytest.mark.asyncio
async def test_get_summary_graceful_failures(
    service,
    mock_todo_service,
    mock_transaction_service,
    mock_budget_service,
    mock_investing_service,
):
    workspace_id = 1

    # Case A: Todo service fails, others succeed
    mock_todo_service.get_summary_counts.side_effect = RuntimeError("Todo Service Failed")
    mock_transaction_service.get_category_totals.return_value = {}
    mock_budget_service.list_budgets.return_value = ([], 0)
    mock_budget_service.get_month_budget_status.return_value = _budget_status()
    mock_investing_service.summary.return_value = MagicMock(
        portfolio_value=Decimal("1.0"),
        invested_value=Decimal("1.0"),
        total_gain_loss=Decimal("0.0"),
        total_gain_loss_pct=Decimal("0.0"),
        daily_change=Decimal("0.0"),
        daily_change_pct=Decimal("0.0"),
        snapshot_date=datetime(2026, 5, 26, tzinfo=UTC).date(),
        previous_snapshot_date=datetime(2026, 5, 25, tzinfo=UTC).date(),
        valuation_status="current",
        holdings_count=1,
        cash_total=Decimal("0.0"),
    )

    summary = await service.get_summary(workspace_id)
    assert summary.todos.status == "unavailable"
    assert summary.spending.status == "available"
    assert summary.investing.status == "available"

    # Case B: Spending service fails, others succeed
    mock_todo_service.get_summary_counts.side_effect = None
    mock_todo_service.get_summary_counts.return_value = (0, 0)
    mock_todo_service.get_next_due_items.return_value = []
    mock_todo_service.get_active_guardrail_todo_count.return_value = 0

    mock_transaction_service.get_category_totals.side_effect = RuntimeError(
        "DB error on transactions"
    )

    summary = await service.get_summary(workspace_id)
    assert summary.todos.status == "available"
    assert summary.spending.status == "unavailable"
    assert summary.investing.status == "available"

    # Case C: Investing service fails, others succeed
    mock_transaction_service.get_category_totals.side_effect = None
    mock_investing_service.summary.side_effect = Exception("Investing service down")

    summary = await service.get_summary(workspace_id)
    assert summary.todos.status == "available"
    assert summary.spending.status == "available"
    assert summary.investing.status == "unavailable"


@pytest.mark.asyncio
async def test_spotlight_includes_category_budgets_and_the_uncovered_note(
    service, mock_transaction_service, mock_budget_service, mock_investing_service
):
    """spec-115: the card said "No group budgets set" while a category budget existed."""
    mock_transaction_service.get_category_totals.return_value = {}
    mock_budget_service.list_budgets.return_value = ([], 0)
    entertainment = _budget_line(name="Entertainment", used_pct=48.3, limit="120", kind="category")
    food = _budget_line(name="Food", used_pct=95.0, limit="300", kind="group")
    gym = _budget_line(name="Gym", used_pct=10.0, limit="80", kind="category")
    status = _budget_status(entertainment, food, gym)
    status.uncovered_spend = Decimal("692.05")
    mock_budget_service.get_month_budget_status.return_value = status

    summary = await service.get_summary(1)

    spotlight = summary.spending.budget_spotlight
    assert [item.category_group_name or item.category_name for item in spotlight] == [
        "Food",
        "Entertainment",
    ]  # top two by used %
    assert spotlight[0].category_id is None and spotlight[0].category_group_id is not None
    assert spotlight[1].category_group_id is None and spotlight[1].category_id is not None
    assert summary.spending.budgets_tracked == 3
    assert summary.spending.uncovered_spend == Decimal("692.05")


# ---------------------------------------------------------------------------
# spec-113 §3: Today reads the month's budget answer from the one dashboard call
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_summary_carries_the_month_budget_status(
    service, mock_transaction_service, mock_budget_service
):
    mock_transaction_service.get_category_totals.return_value = {}
    mock_budget_service.list_budgets.return_value = ([], 0)
    food = _budget_line(name="Food", used_pct=90.0, limit="120", kind="category")
    status = _budget_status(food)
    status.covered_spend = Decimal("108.00")
    status.covered_limit = Decimal("120.00")
    status.uncovered_spend = Decimal("692.05")
    status.used_pct = 90.0
    status.total_spend = Decimal("800.05")
    mock_budget_service.get_month_budget_status.return_value = status

    summary = await service.get_summary(1)

    assert summary.month_budget is not None
    assert summary.month_budget.covered_limit == Decimal("120.00")
    assert summary.month_budget.covered_spend == Decimal("108.00")
    assert summary.month_budget.uncovered_spend == Decimal("692.05")
    assert summary.month_budget.total_spend == Decimal("800.05")
    assert summary.month_budget.used_pct == 90.0
    assert len(summary.month_budget.lines) == 1
    # Same numbers as the spending section: one answer, not two computations.
    assert summary.spending.uncovered_spend == summary.month_budget.uncovered_spend


@pytest.mark.asyncio
async def test_month_budget_is_json_strings_for_money_so_the_cache_round_trips(
    service, mock_transaction_service, mock_budget_service
):
    mock_transaction_service.get_category_totals.return_value = {}
    mock_budget_service.list_budgets.return_value = ([], 0)
    status = _budget_status()
    status.uncovered_spend = Decimal("692.05")
    mock_budget_service.get_month_budget_status.return_value = status

    payload = (await service.get_summary(1)).model_dump(mode="json")

    assert payload["month_budget"]["uncovered_spend"] == "692.05"
    assert DashboardSummary.model_validate(payload).month_budget.uncovered_spend == Decimal(
        "692.05"
    )


@pytest.mark.asyncio
async def test_month_budget_is_none_when_the_spending_section_fails(
    service, mock_transaction_service, mock_budget_service
):
    mock_transaction_service.get_category_totals.side_effect = RuntimeError("DB error")

    summary = await service.get_summary(1)

    assert summary.spending.status == "unavailable"
    assert summary.month_budget is None


def test_a_summary_cached_before_month_budget_existed_still_validates():
    """The Redis entry outlives a deploy by up to its TTL; it has no month_budget key."""
    old = {
        "todos": {"status": "available"},
        "spending": {"status": "available"},
        "investing": {"status": "available"},
        "system": {"generated_at": "2026-11-28T10:00:00Z"},
    }

    assert DashboardSummary.model_validate(old).month_budget is None
