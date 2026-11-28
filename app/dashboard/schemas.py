from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict

from app.spending.schemas import BudgetSpotlightItem, MonthBudgetStatus


class TodosSummary(BaseModel):
    status: str = "available"
    open_count: int = 0
    overdue_count: int = 0
    next_due_items: list[dict] = []
    active_guardrail_todo_count: int = 0


class SpendingSummary(BaseModel):
    status: str = "available"
    month_spent: Decimal = Decimal("0")
    budget_spotlight: list[BudgetSpotlightItem] = []
    # spec-115: how many budget lines exist, and spend no budget covers.
    budgets_tracked: int = 0
    uncovered_spend: Decimal = Decimal("0")
    top_overspent_categories: list[dict] = []


class InvestingSummary(BaseModel):
    status: str = "available"
    portfolio_value: Decimal | None = Decimal("0")
    invested_value: Decimal | None = Decimal("0")
    total_gain_loss: Decimal | None = Decimal("0")
    total_gain_loss_pct: Decimal | None = None
    daily_change: Decimal | None = None
    daily_change_pct: Decimal | None = None
    snapshot_date: date | None = None
    previous_snapshot_date: date | None = None
    valuation_status: str = "unavailable"
    holdings_count: int = 0
    cash_total: Decimal | None = Decimal("0")


class SystemSummary(BaseModel):
    generated_at: datetime


class DashboardSummary(BaseModel):
    todos: TodosSummary
    spending: SpendingSummary
    investing: InvestingSummary
    system: SystemSummary
    # spec-113 §3: the month's single budget answer (spent / left / not covered), so Today needs no
    # second call. None when spending is unavailable, and on an entry cached before this existed.
    month_budget: MonthBudgetStatus | None = None

    model_config = ConfigDict(from_attributes=True, json_encoders={Decimal: str})


class BriefingSource(BaseModel):
    entity_type: str | None = None
    entity_public_id: str | None = None
    route: str


class BriefingLine(BaseModel):
    severity: Literal["critical", "warning", "info"]
    text: str
    # True when the owner can act on it (spec-115 §2.2); info lines are shown but never push.
    actionable: bool = False
    source: BriefingSource


class BriefingResponse(BaseModel):
    generated_at: datetime
    all_clear: bool
    reporting_currency: str
    lines: list[BriefingLine] = []
