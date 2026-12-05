"""Backward-compatible re-export barrel for spending services."""

from datetime import datetime

from app.spending.budget_service import BudgetService
from app.spending.category_service import (
    DEFAULT_CATEGORIES,
    CategoryGroupService,
    CategoryService,
    TagService,
    add_months,
    merge_budget_intervals,
)
from app.spending.kpi_service import DEFAULT_KPIS, KpiService
from app.spending.recurring_service import RecurringTransactionService
from app.spending.transaction_service import (
    TransactionService,
    resolve_account_id,
    resolve_create_account_id,
)

__all__ = [
    "DEFAULT_CATEGORIES",
    "DEFAULT_KPIS",
    "BudgetService",
    "CategoryGroupService",
    "CategoryService",
    "KpiService",
    "RecurringTransactionService",
    "TagService",
    "TransactionService",
    "add_months",
    "datetime",
    "merge_budget_intervals",
    "resolve_account_id",
    "resolve_create_account_id",
]
