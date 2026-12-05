"""Spending budgets, month status, and pacing."""

import calendar
import sys
import uuid
from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import func, or_, select

from app.imports.repository import ImportRepository
from app.spending.response_helpers import (
    budget_response,
    source_metadata_response,
)

if TYPE_CHECKING:
    from app.imports.models import ImportBatch

from app.core.audit import AuditLogger, snapshot_columns
from app.core.exceptions import (
    ConflictError,
    NotFoundError,
    ValidationError,
)
from app.core.pagination import DEFAULT_LIMIT
from app.finance.models import Account
from app.spending.category_service import add_months
from app.spending.models import (
    CategoryGroup,
    SpendingBudget,
    SpendingCategory,
    SpendingTransaction,
    TransactionType,
)
from app.spending.repository import (
    BudgetRepository,
    CategoryGroupRepository,
    CategoryRepository,
)
from app.spending.schemas import (
    BudgetCreate,
    BudgetPerformanceItem,
    BudgetPerformanceResponse,
    BudgetPerformanceTotals,
    BudgetResponse,
    BudgetUpdate,
    CategoryPacingItem,
    MonthBudgetLine,
    MonthBudgetStatus,
    SpendPacingResponse,
)

_BUDGET_AUDIT_FIELDS = (
    "category_id",
    "category_group_id",
    "amount",
    "start_month",
    "end_month",
)


def _snapshot_budget(budget: SpendingBudget) -> dict:
    data = snapshot_columns(budget, _BUDGET_AUDIT_FIELDS)
    # Convert Decimal and date fields for JSON serialization
    if data.get("amount") is not None:
        data["amount"] = str(data["amount"])
    if data.get("start_month") is not None:
        data["start_month"] = data["start_month"].isoformat()
    if data.get("end_month") is not None:
        data["end_month"] = data["end_month"].isoformat()
    return data


def _spending_datetime() -> type[datetime]:
    """Resolve `datetime` via the `app.spending.service` facade for test patches."""
    facade = sys.modules.get("app.spending.service")
    return getattr(facade, "datetime", datetime) if facade is not None else datetime


class BudgetService:
    def __init__(
        self,
        budget_repo: BudgetRepository,
        category_repo: CategoryRepository,
        group_repo: CategoryGroupRepository | None = None,
    ):
        self.budget_repo = budget_repo
        self.category_repo = category_repo
        self.group_repo = group_repo

    async def _build_category_cache(self, workspace_id: int) -> dict[int, uuid.UUID]:
        cats, _ = await self.category_repo.get_all(workspace_id, limit=10000, offset=0)
        return {c.id: c.public_id for c in cats}

    async def _build_group_cache(self, workspace_id: int) -> dict[int, uuid.UUID]:
        if self.group_repo is None:
            return {}
        groups, _ = await self.group_repo.get_all(workspace_id, limit=10000, offset=0)
        return {g.id: g.public_id for g in groups}

    async def _build_import_batch_cache(
        self, workspace_id: int, budgets: Sequence[SpendingBudget]
    ) -> dict[int, "ImportBatch"]:
        import_batch_ids = {b.source_import_id for b in budgets if b.source_import_id is not None}
        if not import_batch_ids:
            return {}
        import_repo = ImportRepository(self.budget_repo.session)
        return await import_repo.get_by_ids(workspace_id, import_batch_ids)

    async def list_budgets_with_details(
        self,
        workspace_id: int,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
        month_start: date | None = None,
    ) -> tuple[list[BudgetResponse], int]:
        budgets, total = await self.list_budgets(
            workspace_id, limit=limit, offset=offset, month_start=month_start
        )
        cat_cache = await self._build_category_cache(workspace_id)
        group_cache = await self._build_group_cache(workspace_id)
        import_cache = await self._build_import_batch_cache(workspace_id, budgets)
        detailed = []
        for b in budgets:
            cat_uuid = cat_cache.get(b.category_id) if b.category_id else None
            group_uuid = group_cache.get(b.category_group_id) if b.category_group_id else None

            data = b.model_dump()
            data["category_id"] = cat_uuid
            data["category_group_id"] = group_uuid
            data["source_metadata"] = source_metadata_response(
                b.source_type, b.source_ref, import_cache.get(b.source_import_id)
            )
            detailed.append(BudgetResponse.model_validate(data))
        return detailed, total

    async def create_budget_with_details(
        self,
        workspace_id: int,
        budget_in: BudgetCreate,
        actor_id: int,
        audit_logger: AuditLogger | None = None,
    ) -> BudgetResponse:
        budget = await self.create_budget(
            workspace_id, budget_in, actor_id=actor_id, audit_logger=audit_logger
        )
        cat_uuid = None
        group_uuid = None
        if budget.category_id:
            category = await self.category_repo.get_by_id(workspace_id, budget.category_id)
            cat_uuid = category.public_id if category else None
        if budget.category_group_id and self.group_repo:
            group = await self.group_repo.get_by_id(workspace_id, budget.category_group_id)
            group_uuid = group.public_id if group else None

        return (
            budget_response(budget, cat_uuid)
            if budget.category_id
            else BudgetResponse.model_validate({
                **budget.model_dump(),
                "category_id": None,
                "category_group_id": group_uuid,
                "source_metadata": source_metadata_response(
                    budget.source_type, budget.source_ref, None
                ),
            })
        )

    async def update_budget_with_details(
        self,
        workspace_id: int,
        budget_id: uuid.UUID,
        budget_in: BudgetUpdate,
        actor_id: int,
        audit_logger: AuditLogger | None = None,
    ) -> BudgetResponse:
        budget = await self.update_budget(
            workspace_id, budget_id, budget_in, actor_id=actor_id, audit_logger=audit_logger
        )
        cat_uuid = None
        group_uuid = None
        if budget.category_id:
            category = await self.category_repo.get_by_id(workspace_id, budget.category_id)
            cat_uuid = category.public_id if category else None
        if budget.category_group_id and self.group_repo:
            group = await self.group_repo.get_by_id(workspace_id, budget.category_group_id)
            group_uuid = group.public_id if group else None

        return (
            budget_response(budget, cat_uuid)
            if budget.category_id
            else BudgetResponse.model_validate({
                **budget.model_dump(),
                "category_id": None,
                "category_group_id": group_uuid,
                "source_metadata": source_metadata_response(
                    budget.source_type, budget.source_ref, None
                ),
            })
        )

    async def _resolve_category(
        self, workspace_id: int, category_public_id: uuid.UUID
    ) -> SpendingCategory:
        category = await self.category_repo.get_by_public_id(workspace_id, category_public_id)
        if not category:
            raise NotFoundError(
                detail=(
                    f"Category with id {category_public_id} not found in this workspace. "
                    "Cross-workspace category references are not permitted."
                )
            )
        return category

    async def _resolve_group(self, workspace_id: int, group_public_id: uuid.UUID) -> CategoryGroup:
        if self.group_repo is None:
            raise ValidationError(detail="Group repository is not available")
        group = await self.group_repo.get_by_public_id(workspace_id, group_public_id)
        if not group:
            raise NotFoundError(
                detail=f"Category group with id {group_public_id} not found in this workspace."
            )
        return group

    async def list_budgets(
        self,
        workspace_id: int,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
        month_start: date | None = None,
    ) -> tuple[Sequence[SpendingBudget], int]:
        return await self.budget_repo.get_all(workspace_id, limit, offset, month_start=month_start)

    async def get_month_total_budget(self, workspace_id: int, month_start: date) -> Decimal:
        return await self.budget_repo.get_month_total(workspace_id, month_start)

    async def get_budget(self, workspace_id: int, public_id: uuid.UUID) -> SpendingBudget:
        budget = await self.budget_repo.get_by_public_id(workspace_id, public_id)
        if not budget:
            raise NotFoundError(detail=f"Budget with id {public_id} not found in this workspace")
        return budget

    async def create_budget(
        self,
        workspace_id: int,
        budget_in: BudgetCreate,
        actor_id: int | None = None,
        audit_logger: AuditLogger | None = None,
    ) -> SpendingBudget:
        category_id = None
        category_group_id = None
        if budget_in.category_id is not None:
            category = await self._resolve_category(workspace_id, budget_in.category_id)
            category_id = category.id
        elif budget_in.category_group_id is not None:
            group = await self._resolve_group(workspace_id, budget_in.category_group_id)
            category_group_id = group.id

        overlapping = await self.budget_repo.get_overlapping_budgets(
            workspace_id,
            category_id,
            category_group_id,
            budget_in.start_month,
            budget_in.end_month,
        )
        if overlapping:
            exact_match = any(
                b.category_id == category_id
                and b.category_group_id == category_group_id
                and b.start_month == budget_in.start_month
                and b.end_month == budget_in.end_month
                for b in overlapping
            )
            if exact_match:
                raise ConflictError(
                    detail="A budget for this scope already exists. Use PATCH to update it."
                )
            raise ConflictError(detail="A budget for this scope overlaps with the requested range.")

        budget = SpendingBudget(
            workspace_id=workspace_id,
            category_id=category_id,
            category_group_id=category_group_id,
            amount=budget_in.amount,
            start_month=budget_in.start_month,
            end_month=budget_in.end_month,
        )
        budget = await self.budget_repo.create(budget)

        if audit_logger and actor_id is not None:
            after_snap = _snapshot_budget(budget)
            await audit_logger.log(
                workspace_id=workspace_id,
                actor_id=actor_id,
                action="create",
                module="spending",
                entity_type="spending_budget",
                entity_id=budget.id,
                details={
                    "entity_public_id": str(budget.public_id),
                    "before": None,
                    "after": after_snap,
                    "changed_fields": list(after_snap.keys()),
                },
            )
        return budget

    async def update_budget(
        self,
        workspace_id: int,
        public_id: uuid.UUID,
        budget_in: BudgetUpdate,
        actor_id: int | None = None,
        audit_logger: AuditLogger | None = None,
    ) -> SpendingBudget:
        budget = await self.get_budget(workspace_id, public_id)
        before_snap = _snapshot_budget(budget)

        # Enforce range containment overlap checks
        new_end = budget.end_month
        if budget_in.end_month is not None:
            new_end = budget_in.end_month

        if new_end is not None and new_end < budget.start_month:
            raise ValidationError(detail="end_month cannot be before the budget's start_month")

        overlapping = await self.budget_repo.get_overlapping_budgets(
            workspace_id,
            budget.category_id,
            budget.category_group_id,
            budget.start_month,
            new_end,
            exclude_id=budget.id,
        )
        if overlapping:
            raise ConflictError(detail="A budget for this scope overlaps with the requested range.")

        if budget_in.amount is not None:
            budget.amount = budget_in.amount
        if budget_in.end_month is not None:
            budget.end_month = budget_in.end_month

        budget.updated_at = datetime.now(UTC)
        budget = await self.budget_repo.save(budget)

        if audit_logger and actor_id is not None:
            after_snap = _snapshot_budget(budget)
            changed_fields = [k for k in before_snap if before_snap[k] != after_snap[k]]
            await audit_logger.log(
                workspace_id=workspace_id,
                actor_id=actor_id,
                action="update",
                module="spending",
                entity_type="spending_budget",
                entity_id=budget.id,
                details={
                    "entity_public_id": str(budget.public_id),
                    "before": before_snap,
                    "after": after_snap,
                    "changed_fields": changed_fields,
                },
            )
        return budget

    async def change_budget_amount(
        self,
        workspace_id: int,
        public_id: uuid.UUID,
        amount: Decimal,
        from_month: date,
        actor_id: int | None = None,
        audit_logger: AuditLogger | None = None,
    ) -> SpendingBudget:
        budget = await self.get_budget(workspace_id, public_id)
        if from_month <= budget.start_month:
            raise ValidationError(detail="from_month must be after the budget's start_month")
        if budget.end_month is not None and from_month > budget.end_month:
            raise ValidationError(detail="from_month cannot be after the budget's end_month")

        before_snap = _snapshot_budget(budget)
        original_end = budget.end_month

        # 1. Update old budget range
        budget.end_month = add_months(from_month, -1)
        budget.updated_at = datetime.now(UTC)
        await self.budget_repo.save(budget)

        if audit_logger and actor_id is not None:
            after_snap = _snapshot_budget(budget)
            changed_fields = [k for k in before_snap if before_snap[k] != after_snap[k]]
            await audit_logger.log(
                workspace_id=workspace_id,
                actor_id=actor_id,
                action="update",
                module="spending",
                entity_type="spending_budget",
                entity_id=budget.id,
                details={
                    "entity_public_id": str(budget.public_id),
                    "before": before_snap,
                    "after": after_snap,
                    "changed_fields": changed_fields,
                },
            )

        # 2. Create successor budget
        successor = SpendingBudget(
            workspace_id=workspace_id,
            category_id=budget.category_id,
            category_group_id=budget.category_group_id,
            amount=amount,
            start_month=from_month,
            end_month=original_end,
            source_type="manual",
        )
        await self.budget_repo.create(successor)

        if audit_logger and actor_id is not None:
            after_snap_succ = _snapshot_budget(successor)
            await audit_logger.log(
                workspace_id=workspace_id,
                actor_id=actor_id,
                action="create",
                module="spending",
                entity_type="spending_budget",
                entity_id=successor.id,
                details={
                    "entity_public_id": str(successor.public_id),
                    "before": None,
                    "after": after_snap_succ,
                    "changed_fields": list(after_snap_succ.keys()),
                },
            )

        return successor

    async def get_budget_performance(
        self,
        workspace_id: int,
        from_month: date,
        to_month: date,
        as_of: date | None = None,
    ) -> BudgetPerformanceResponse:
        """Per-category/group budget vs. actual. ``as_of`` caps spend at the end of that day
        (month-to-date views); budgets still compare against the full monthly limit."""
        from_month = from_month.replace(day=1)
        to_month = to_month.replace(day=1)
        if from_month > to_month:
            raise ValidationError(detail="from_month cannot be after to_month")
        if (to_month.year - from_month.year) * 12 + (to_month.month - from_month.month) >= 24:
            raise ValidationError(detail="Date range cannot exceed 24 months")

        start_dt = datetime(from_month.year, from_month.month, 1, tzinfo=UTC)
        if to_month.month == 12:
            end_dt = datetime(to_month.year + 1, 1, 1, tzinfo=UTC)
        else:
            end_dt = datetime(to_month.year, to_month.month + 1, 1, tzinfo=UTC)
        if as_of is not None:
            end_dt = min(end_dt, datetime.combine(as_of + timedelta(days=1), time.min, tzinfo=UTC))

        # Months in range
        months_in_range = []
        curr = from_month
        while curr <= to_month:
            months_in_range.append(curr)
            curr = add_months(curr, 1)

        # Fetch categories, groups, budgets, transactions
        cats, _ = await self.category_repo.get_all(workspace_id, limit=10000)
        group_repo_active = self.group_repo
        if group_repo_active:
            groups, _ = await group_repo_active.get_all(workspace_id, limit=10000)
        else:
            groups = []

        all_budgets, _ = await self.budget_repo.get_all(workspace_id, limit=10000)

        tx_stmt = select(SpendingTransaction).where(
            SpendingTransaction.workspace_id == workspace_id,
            SpendingTransaction.type == TransactionType.expense.value,
            SpendingTransaction.occurred_at >= start_dt,
            SpendingTransaction.occurred_at < end_dt,
        )
        txs = (await self.budget_repo.session.execute(tx_stmt)).scalars().all()

        # 1. Categories Performance
        categories_items = []
        for cat in cats:
            cat_txs = [t for t in txs if t.category_id == cat.id]
            actual_amount = sum(t.amount for t in cat_txs)

            # Sum covering budgets for each month in range
            budget_amount = Decimal("0")
            has_budget = False
            for m in months_in_range:
                covering = [
                    b
                    for b in all_budgets
                    if b.category_id == cat.id
                    and b.start_month <= m
                    and (b.end_month is None or b.end_month >= m)
                ]
                if covering:
                    budget_amount += covering[0].amount
                    has_budget = True

            if not has_budget:
                budget_amount_val = None
                utilization_pct = None
                remaining = None
                status = "exceeded" if actual_amount > 0 else "on_track"
            else:
                budget_amount_val = budget_amount
                utilization_pct = (
                    float((actual_amount / budget_amount) * 100) if budget_amount > 0 else None
                )
                remaining = budget_amount - actual_amount
                if utilization_pct is None or utilization_pct < 90.0:
                    status = "on_track"
                elif utilization_pct <= 100.0:
                    status = "warning"
                else:
                    status = "exceeded"

            categories_items.append(
                BudgetPerformanceItem(
                    category_id=cat.public_id,
                    category_name=cat.name,
                    budget_amount=budget_amount_val,
                    actual_amount=actual_amount,
                    utilization_pct=utilization_pct,
                    remaining=remaining,
                    status=status,
                )
            )

        # 2. Groups Performance
        groups_items = []
        for g in groups:
            member_cat_ids = [c.id for c in cats if c.category_group_id == g.id]
            group_txs = [t for t in txs if t.category_id in member_cat_ids]
            actual_amount = sum(t.amount for t in group_txs)

            # Sum covering budgets for each month in range
            budget_amount = Decimal("0")
            has_budget = False
            for m in months_in_range:
                covering = [
                    b
                    for b in all_budgets
                    if b.category_group_id == g.id
                    and b.start_month <= m
                    and (b.end_month is None or b.end_month >= m)
                ]
                if covering:
                    budget_amount += covering[0].amount
                    has_budget = True

            if not has_budget:
                budget_amount_val = None
                utilization_pct = None
                remaining = None
                status = "exceeded" if actual_amount > 0 else "on_track"
            else:
                budget_amount_val = budget_amount
                utilization_pct = (
                    float((actual_amount / budget_amount) * 100) if budget_amount > 0 else None
                )
                remaining = budget_amount - actual_amount
                if utilization_pct is None or utilization_pct < 90.0:
                    status = "on_track"
                elif utilization_pct <= 100.0:
                    status = "warning"
                else:
                    status = "exceeded"

            groups_items.append(
                BudgetPerformanceItem(
                    category_group_id=g.public_id,
                    category_group_name=g.name,
                    budget_amount=budget_amount_val,
                    actual_amount=actual_amount,
                    utilization_pct=utilization_pct,
                    remaining=remaining,
                    status=status,
                )
            )

        # Totals
        cat_budget_total = sum(
            item.budget_amount for item in categories_items if item.budget_amount is not None
        )
        cat_actual_total = sum(item.actual_amount for item in categories_items)
        cat_overall_utilization = (
            float((cat_actual_total / cat_budget_total) * 100) if cat_budget_total > 0 else None
        )

        group_budget_total = sum(
            item.budget_amount for item in groups_items if item.budget_amount is not None
        )
        group_actual_total = sum(item.actual_amount for item in groups_items)
        group_overall_utilization = (
            float((group_actual_total / group_budget_total) * 100)
            if group_budget_total > 0
            else None
        )

        return BudgetPerformanceResponse(
            from_month=from_month.strftime("%Y-%m"),
            to_month=to_month.strftime("%Y-%m"),
            categories=categories_items,
            totals=BudgetPerformanceTotals(
                total_budgeted=cat_budget_total,
                total_actual=cat_actual_total,
                overall_utilization_pct=cat_overall_utilization,
            ),
            groups=groups_items,
            group_totals=BudgetPerformanceTotals(
                total_budgeted=group_budget_total,
                total_actual=group_actual_total,
                overall_utilization_pct=group_overall_utilization,
            ),
        )

    async def get_month_budget_status(
        self, workspace_id: int, month: date, as_of: date | None = None
    ) -> MonthBudgetStatus:
        """The one budget rule (spec-115 §2.1): every consumer answers "am I on budget?" from here.

        *Covered* spend is spend in a category that has its own budget or whose group has a group
        budget. *Covered limit* is the sum of group budgets plus category budgets whose group has
        no group budget, so a category budget inside a budgeted group is a sub-limit and is not
        added twice. Spend elsewhere is reported as ``uncovered_spend`` and never inflates
        ``used_pct``. ``as_of`` caps spend at that day for month-to-date views; omitted, spend is uncapped and the day
        count uses today (UTC).
        """
        month_start = month.replace(day=1)
        days_in_month = calendar.monthrange(month_start.year, month_start.month)[1]
        month_end = date(month_start.year, month_start.month, days_in_month)
        # Spend is capped only when the caller names a day. The default leaves it uncapped so a
        # transaction dated "today" in the owner's zone is not dropped when UTC is still yesterday;
        # the day count below still needs a "today", so it falls back to the UTC date.
        spend_cap = as_of
        as_of = as_of or _spending_datetime().now(UTC).date()
        if as_of < month_start:
            days_elapsed = 0
        elif as_of > month_end:
            days_elapsed = days_in_month
        else:
            days_elapsed = as_of.day
        days_remaining = max(1, days_in_month - days_elapsed + 1)

        perf = await self.get_budget_performance(
            workspace_id, month_start, month_start, as_of=spend_cap
        )
        cats, _ = await self.category_repo.get_all(workspace_id, limit=10000)
        group_id_by_public: dict[uuid.UUID, int] = {}
        if self.group_repo is not None:
            groups, _ = await self.group_repo.get_all(workspace_id, limit=10000)
            group_id_by_public = {g.public_id: g.id for g in groups}
        cat_group_by_public = {c.public_id: c.category_group_id for c in cats}

        budgeted_group_ids = {
            group_id_by_public[item.category_group_id]
            for item in perf.groups
            if item.budget_amount is not None and item.category_group_id in group_id_by_public
        }

        covered_limit = Decimal("0")
        covered_spend = Decimal("0")
        total_spend = Decimal("0")
        lines: list[MonthBudgetLine] = []

        def _line(kind: str, item: BudgetPerformanceItem) -> MonthBudgetLine:
            limit = item.budget_amount or Decimal("0")
            spent = Decimal(str(item.actual_amount))
            remaining = limit - spent
            projected = (
                (spent / Decimal(days_elapsed) * Decimal(days_in_month)).quantize(Decimal("0.01"))
                if days_elapsed > 0
                else spent
            )
            return MonthBudgetLine(
                kind=kind,  # type: ignore[arg-type]
                category_id=item.category_id,
                category_name=item.category_name,
                category_group_id=item.category_group_id,
                category_group_name=item.category_group_name,
                limit=limit,
                spent=spent,
                remaining=remaining,
                used_pct=item.utilization_pct,
                status=item.status,
                daily_left=(max(Decimal("0"), remaining) / Decimal(days_remaining)).quantize(
                    Decimal("0.01")
                ),
                projected_month_end=projected,
            )

        for item in perf.groups:
            if item.budget_amount is None:
                continue
            covered_limit += item.budget_amount
            lines.append(_line("group", item))

        for item in perf.categories:
            spent = Decimal(str(item.actual_amount))
            total_spend += spent
            group_id = cat_group_by_public.get(item.category_id)
            in_budgeted_group = group_id is not None and group_id in budgeted_group_ids
            if item.budget_amount is not None:
                lines.append(_line("category", item))
                if not in_budgeted_group:
                    covered_limit += item.budget_amount
            if item.budget_amount is not None or in_budgeted_group:
                covered_spend += spent

        lines.sort(
            key=lambda line: (
                -(line.used_pct if line.used_pct is not None else -1.0),
                line.category_group_name or line.category_name or "",
            )
        )

        # The optional overall limit covers every expense, budgeted or not (spec-113 §4.2). It is
        # its own line: not in ``lines``, ``covered_limit`` or ``breached_count``.
        overall: MonthBudgetLine | None = None
        overall_row = await self.budget_repo.get_overall_for_month(workspace_id, month_start)
        if overall_row is not None:
            limit = overall_row.amount
            remaining = limit - total_spend
            used_pct = float(total_spend / limit * 100) if limit > 0 else None
            if used_pct is None or used_pct < 90.0:
                overall_status = "on_track"
            elif used_pct <= 100.0:
                overall_status = "warning"
            else:
                overall_status = "exceeded"
            overall = MonthBudgetLine(
                kind="overall",
                limit=limit,
                spent=total_spend,
                remaining=remaining,
                used_pct=used_pct,
                status=overall_status,  # type: ignore[arg-type]
                daily_left=(max(Decimal("0"), remaining) / Decimal(days_remaining)).quantize(
                    Decimal("0.01")
                ),
                projected_month_end=(
                    (total_spend / Decimal(days_elapsed) * Decimal(days_in_month)).quantize(
                        Decimal("0.01")
                    )
                    if days_elapsed > 0
                    else total_spend
                ),
            )
        return MonthBudgetStatus(
            month=month_start.strftime("%Y-%m"),
            as_of=as_of,
            lines=lines,
            overall=overall,
            covered_spend=covered_spend,
            covered_limit=covered_limit,
            uncovered_spend=total_spend - covered_spend,
            used_pct=(float(covered_spend / covered_limit * 100) if covered_limit > 0 else None),
            breached_count=sum(1 for line in lines if line.spent > line.limit),
            total_spend=total_spend,
        )

    async def get_spend_pacing(
        self, workspace_id: int, target_month: date | None = None
    ) -> SpendPacingResponse:
        """Compute month-to-date spend pacing against budgets, category pacing items,
        and fixed vs. discretionary burn velocity.

        Heuristic note on Fixed vs. Discretionary classification:
        Expenses linked to a recurring transaction template (`recurring_transaction_id IS NOT NULL`)
        are classified as 'fixed' (survival commitments, subscriptions, rent, debt servicing).
        The remainder (`actual_spend - fixed_spend`) is classified as 'discretionary' (lifestyle spending).
        While some recurring expenses can be discretionary (e.g. streaming services) and certain one-off
        spikes may be mandatory/fixed, this heuristic serves as an effective operational proxy in v1
        prior to user-defined category/tag classification rules in future tiers.
        """
        today = _spending_datetime().now(UTC).date()
        month_date = today.replace(day=1) if target_month is None else target_month.replace(day=1)

        year = month_date.year
        month = month_date.month
        month_str = f"{year:04d}-{month:02d}"
        days_in_month = calendar.monthrange(year, month)[1]
        month_end = date(year, month, days_in_month)

        if today < month_date:
            days_elapsed = 0
        elif today > month_end:
            days_elapsed = days_in_month
        else:
            days_elapsed = today.day

        days_remaining = max(0, days_in_month - days_elapsed)
        month_progress_pct = round((days_elapsed / days_in_month) * 100, 2)

        start_dt = datetime(year, month, 1, tzinfo=UTC)
        if month == 12:
            end_dt = datetime(year + 1, 1, 1, tzinfo=UTC)
        else:
            end_dt = datetime(year, month + 1, 1, tzinfo=UTC)

        # 1. Total actual expense in month
        tx_stmt = select(func.coalesce(func.sum(SpendingTransaction.amount), 0)).where(
            SpendingTransaction.workspace_id == workspace_id,
            SpendingTransaction.type == TransactionType.expense.value,
            SpendingTransaction.occurred_at >= start_dt,
            SpendingTransaction.occurred_at < end_dt,
        )
        actual_spend = Decimal(str((await self.budget_repo.session.execute(tx_stmt)).scalar_one()))

        # 1b. Fixed (committed recurring) vs Discretionary spend
        fixed_stmt = select(func.coalesce(func.sum(SpendingTransaction.amount), 0)).where(
            SpendingTransaction.workspace_id == workspace_id,
            SpendingTransaction.type == TransactionType.expense.value,
            SpendingTransaction.occurred_at >= start_dt,
            SpendingTransaction.occurred_at < end_dt,
            SpendingTransaction.recurring_transaction_id.is_not(None),
        )
        fixed_spend = Decimal(
            str((await self.budget_repo.session.execute(fixed_stmt)).scalar_one())
        )
        discretionary_spend = max(Decimal("0.00"), actual_spend - fixed_spend)

        # Determine currency (from transactions or fallback USD)
        curr_stmt = (
            select(Account.default_currency_code)
            .select_from(SpendingTransaction)
            .join(Account, Account.id == SpendingTransaction.account_id)
            .where(
                SpendingTransaction.workspace_id == workspace_id,
                SpendingTransaction.occurred_at >= start_dt,
                SpendingTransaction.occurred_at < end_dt,
            )
            .limit(1)
        )
        currency_code = (
            await self.budget_repo.session.execute(curr_stmt)
        ).scalar_one_or_none() or "USD"

        # Daily burn rate & projected spend
        if days_elapsed > 0:
            daily_burn_rate = (actual_spend / Decimal(days_elapsed)).quantize(Decimal("0.01"))
            fixed_burn_rate = (fixed_spend / Decimal(days_elapsed)).quantize(Decimal("0.01"))
            discretionary_burn_rate = (discretionary_spend / Decimal(days_elapsed)).quantize(
                Decimal("0.01")
            )
        else:
            daily_burn_rate = Decimal("0.00")
            fixed_burn_rate = Decimal("0.00")
            discretionary_burn_rate = Decimal("0.00")
        projected_month_end_spend = (daily_burn_rate * Decimal(days_in_month)).quantize(
            Decimal("0.01")
        )

        # 2. Covered budget (spec-115): spend in categories without a budget never inflates
        # the used %, and a category budget inside a budgeted group is not counted twice.
        budget_status = await self.get_month_budget_status(workspace_id, month_date, as_of=today)
        total_budget = budget_status.covered_limit if budget_status.covered_limit > 0 else None

        target_pace_pct = month_progress_pct
        if total_budget is not None and budget_status.used_pct is not None:
            budget_consumed_pct = round(budget_status.used_pct, 2)
            pacing_delta_pct = round(budget_consumed_pct - target_pace_pct, 2)
            if pacing_delta_pct <= -5.0:
                status = "under_budget"
            elif pacing_delta_pct <= 5.0:
                status = "on_track"
            else:
                status = "over_pacing"
        else:
            budget_consumed_pct = None
            pacing_delta_pct = None
            status = "no_budget"

        # 3. Category-level pacing breakdown
        cat_tx_stmt = (
            select(
                SpendingCategory.id,
                SpendingCategory.public_id,
                SpendingCategory.name,
                SpendingCategory.color,
                SpendingCategory.icon,
                func.coalesce(func.sum(SpendingTransaction.amount), 0).label("actual"),
                func.count(SpendingTransaction.recurring_transaction_id).label("recurring_count"),
            )
            .select_from(SpendingCategory)
            .join(SpendingTransaction, SpendingTransaction.category_id == SpendingCategory.id)
            .where(
                SpendingTransaction.workspace_id == workspace_id,
                SpendingTransaction.type == TransactionType.expense.value,
                SpendingTransaction.occurred_at >= start_dt,
                SpendingTransaction.occurred_at < end_dt,
            )
            .group_by(SpendingCategory.id)
        )
        cat_tx_rows = (await self.budget_repo.session.execute(cat_tx_stmt)).all()

        cat_budget_stmt = select(
            SpendingBudget.category_id,
            SpendingBudget.amount,
        ).where(
            SpendingBudget.workspace_id == workspace_id,
            SpendingBudget.category_id.is_not(None),
            SpendingBudget.start_month <= month_date,
            or_(
                SpendingBudget.end_month.is_(None),
                SpendingBudget.end_month >= month_date,
            ),
        )
        cat_budget_rows = (await self.budget_repo.session.execute(cat_budget_stmt)).all()
        cat_budgets: dict[int, Decimal] = {
            row.category_id: Decimal(str(row.amount))
            for row in cat_budget_rows
            if row.category_id is not None
        }

        category_pacing_items: list[CategoryPacingItem] = []
        seen_cat_ids = set()

        for cat_row in cat_tx_rows:
            cat_id = cat_row.id
            seen_cat_ids.add(cat_id)
            cat_actual = Decimal(str(cat_row.actual))
            cat_is_rec = bool(cat_row.recurring_count > 0)
            if days_elapsed > 0:
                cat_daily_burn = (cat_actual / Decimal(days_elapsed)).quantize(Decimal("0.01"))
            else:
                cat_daily_burn = Decimal("0.00")
            cat_projected = (cat_daily_burn * Decimal(days_in_month)).quantize(Decimal("0.01"))

            cat_b_amt = cat_budgets.get(cat_id)
            if cat_b_amt is not None and cat_b_amt > 0:
                cat_consumed = round(float((cat_actual / cat_b_amt) * 100), 2)
                cat_delta = round(cat_consumed - target_pace_pct, 2)
                if cat_delta <= -5.0:
                    cat_status = "under_budget"
                elif cat_delta <= 5.0:
                    cat_status = "on_track"
                else:
                    cat_status = "over_pacing"
            else:
                cat_consumed = None
                cat_status = "no_budget"

            category_pacing_items.append(
                CategoryPacingItem(
                    category_id=cat_row.public_id,
                    category_name=cat_row.name,
                    category_color=cat_row.color,
                    category_icon=cat_row.icon,
                    actual_spend=cat_actual,
                    daily_burn_rate=cat_daily_burn,
                    projected_spend=cat_projected,
                    budget_amount=cat_b_amt,
                    budget_consumed_pct=cat_consumed,
                    pacing_status=cat_status,
                    is_recurring=cat_is_rec,
                )
            )

        remaining_budget_ids = set(cat_budgets.keys()) - seen_cat_ids
        if remaining_budget_ids:
            missing_cats = (
                (
                    await self.budget_repo.session.execute(
                        select(SpendingCategory).where(
                            SpendingCategory.id.in_(remaining_budget_ids)
                        )
                    )
                )
                .scalars()
                .all()
            )
            for mcat in missing_cats:
                cat_b_amt = cat_budgets.get(mcat.id)
                category_pacing_items.append(
                    CategoryPacingItem(
                        category_id=mcat.public_id,
                        category_name=mcat.name,
                        category_color=mcat.color,
                        category_icon=mcat.icon,
                        actual_spend=Decimal("0.00"),
                        daily_burn_rate=Decimal("0.00"),
                        projected_spend=Decimal("0.00"),
                        budget_amount=cat_b_amt,
                        budget_consumed_pct=0.0 if cat_b_amt and cat_b_amt > 0 else None,
                        pacing_status=(
                            "under_budget" if cat_b_amt and cat_b_amt > 0 else "no_budget"
                        ),
                        is_recurring=False,
                    )
                )

        category_pacing_items.sort(key=lambda item: item.actual_spend, reverse=True)

        return SpendPacingResponse(
            month=month_str,
            currency=currency_code,
            days_in_month=days_in_month,
            days_elapsed=days_elapsed,
            days_remaining=days_remaining,
            month_progress_pct=month_progress_pct,
            actual_spend=actual_spend,
            daily_burn_rate=daily_burn_rate,
            projected_month_end_spend=projected_month_end_spend,
            fixed_spend=fixed_spend,
            discretionary_spend=discretionary_spend,
            fixed_burn_rate=fixed_burn_rate,
            discretionary_burn_rate=discretionary_burn_rate,
            total_budget=total_budget,
            budget_consumed_pct=budget_consumed_pct,
            covered_spend=budget_status.covered_spend,
            uncovered_spend=budget_status.uncovered_spend,
            breached_count=budget_status.breached_count,
            target_pace_pct=target_pace_pct,
            pacing_delta_pct=pacing_delta_pct,
            status=status,
            categories=category_pacing_items,
        )
