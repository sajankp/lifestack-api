import calendar
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import structlog

from app.auth.repository import UserRepository
from app.auth.schemas import UserCreate
from app.auth.service import AuthService
from app.dashboard.schemas import (
    BriefingLine,
    BriefingResponse,
    BriefingSource,
    DashboardSummary,
    InvestingSummary,
    SpendingSummary,
    SystemSummary,
    TodosSummary,
)
from app.finance.repository import (
    FinanceSettingRepository,
)
from app.health.service import HealthService
from app.imports.repository import ImportRepository
from app.investing.performance_service import PerformanceService
from app.investing.tax_whatif_service import TaxWhatIfService
from app.investing.tax_whatif_views import tax_dates_response
from app.notifications.service import NotificationService
from app.platform.service import WorkspaceService
from app.spending.models import (
    TransactionType,
)
from app.spending.schemas import BudgetSpotlightItem
from app.spending.service import (
    BudgetService,
    CategoryService,
    RecurringTransactionService,
    TransactionService,
)
from app.summaries.repository import WeeklySummaryRepository
from app.todo.service import TodoService

logger = structlog.get_logger(__name__)


class UserRegistrationWorkflow:
    def __init__(
        self,
        auth_service: AuthService,
        workspace_service: WorkspaceService,
        category_service: CategoryService,
    ):
        self.auth_service = auth_service
        self.workspace_service = workspace_service
        self.category_service = category_service

    async def register_user_with_workspace(self, user_in: UserCreate) -> bool:
        """Register a user, provision their default workspace, and seed system spending categories."""
        user = await self.auth_service.register_user(user_in)

        # Provision default workspace
        workspace = await self.workspace_service.ensure_default_workspace(
            user_id=user.id, username=user.username
        )

        # Atomically seed default spending categories for the new workspace
        await self.category_service.provision_default_categories(workspace.id)  # type: ignore[arg-type]

        return True


class DashboardSummaryWorkflow:
    def __init__(
        self,
        todo_service: TodoService,
        transaction_service: TransactionService,
        budget_service: BudgetService,
        investing_performance_service: PerformanceService,
    ):
        self.todo_service = todo_service
        self.transaction_service = transaction_service
        self.budget_service = budget_service
        self.investing_performance_service = investing_performance_service

    async def get_summary(self, workspace_id: int) -> DashboardSummary:
        now = datetime.now(UTC)

        todos_res = TodosSummary()
        try:
            open_count, overdue_count = await self.todo_service.get_summary_counts(
                workspace_id, now
            )
            next_due_items = await self.todo_service.get_next_due_items(workspace_id, now, limit=5)
            active_guardrail_todo_count = await self.todo_service.get_active_guardrail_todo_count(
                workspace_id
            )
            todos_res = TodosSummary(
                status="available",
                open_count=open_count,
                overdue_count=overdue_count,
                next_due_items=[
                    {
                        "public_id": str(todo.public_id),
                        "title": todo.title,
                        "due_date": todo.due_date.isoformat() if todo.due_date else None,
                        "priority": todo.priority,
                    }
                    for todo in next_due_items
                ],
                active_guardrail_todo_count=active_guardrail_todo_count,
            )
        except Exception:
            logger.exception("dashboard_todos_fetch_failed", workspace_id=workspace_id)
            todos_res = TodosSummary(status="unavailable")

        spending_res = SpendingSummary()
        month_budget = None
        try:
            start_of_month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            category_totals = await self.transaction_service.get_category_totals(
                workspace_id=workspace_id,
                from_date=start_of_month,
                to_date=now,
                type_filter=TransactionType.expense,
            )
            budgets, _ = await self.budget_service.list_budgets(
                workspace_id=workspace_id,
                month_start=start_of_month.date(),
                limit=5000,
                offset=0,
            )
            month_spent = sum(category_totals.values(), Decimal("0"))
            budget_amount_by_category = {
                budget.category_id: budget.amount
                for budget in budgets
                if budget.category_id is not None
            }
            top_overspent_categories = []
            for category_id, spent in category_totals.items():
                budget_amount = budget_amount_by_category.get(category_id)
                if not budget_amount or budget_amount <= 0:
                    continue
                overspend = spent - budget_amount
                if overspend <= 0:
                    continue
                ratio = spent / budget_amount
                top_overspent_categories.append({
                    "category_id": category_id,
                    "spent": spent,
                    "budget": budget_amount,
                    "overspend": overspend,
                    "ratio": ratio,
                })
            top_overspent_categories.sort(key=lambda item: item["overspend"], reverse=True)

            budget_status = await self.budget_service.get_month_budget_status(
                workspace_id, start_of_month.date()
            )

            # Category and group budgets alike, most-used first (spec-115 §2.1).
            spotlight_items = []
            for line in budget_status.lines:
                if line.limit == Decimal("0"):
                    continue
                spotlight_items.append(
                    BudgetSpotlightItem(
                        category_group_id=line.category_group_id,
                        category_group_name=line.category_group_name,
                        category_id=line.category_id,
                        category_name=line.category_name,
                        budget_amount=line.limit,
                        actual_amount=line.spent,
                        utilization_pct=line.used_pct or 0.0,
                        remaining=line.remaining,
                        status=line.status,
                        daily_amount_left=line.daily_left,
                    )
                )

            spotlight_items.sort(key=lambda x: x.utilization_pct, reverse=True)

            month_budget = budget_status
            spending_res = SpendingSummary(
                status="available",
                month_spent=month_spent,
                budget_spotlight=spotlight_items[:2],
                budgets_tracked=len(budget_status.lines),
                uncovered_spend=budget_status.uncovered_spend,
                top_overspent_categories=top_overspent_categories[:5],
            )
        except Exception:
            logger.exception("dashboard_spending_fetch_failed", workspace_id=workspace_id)
            spending_res = SpendingSummary(status="unavailable")

        investing_res = InvestingSummary()
        try:
            performance = await self.investing_performance_service.summary(workspace_id)
            investing_res = InvestingSummary(
                status="available",
                portfolio_value=performance.portfolio_value,
                invested_value=performance.invested_value,
                total_gain_loss=performance.total_gain_loss,
                total_gain_loss_pct=performance.total_gain_loss_pct,
                daily_change=performance.daily_change,
                daily_change_pct=performance.daily_change_pct,
                snapshot_date=performance.snapshot_date,
                previous_snapshot_date=performance.previous_snapshot_date,
                valuation_status=performance.valuation_status,
                holdings_count=performance.holdings_count,
                cash_total=performance.cash_total,
            )
        except Exception:
            logger.exception("dashboard_investing_fetch_failed", workspace_id=workspace_id)
            investing_res = InvestingSummary(status="unavailable")

        return DashboardSummary(
            todos=todos_res,
            spending=spending_res,
            investing=investing_res,
            system=SystemSummary(generated_at=now),
            month_budget=month_budget,
        )


# ---------------------------------------------------------------------------
# Morning Briefing Workflow (spec-067)
# ---------------------------------------------------------------------------

_BRIEFING_MAX_LINES = 10
_BRIEFING_FRESH_INSIGHT_HOURS = 48
_BRIEFING_WEEKLY_SUMMARY_FRESH_HOURS = 48
_BRIEFING_BUDGET_WARNING_PCT = 85.0
_BRIEFING_BUDGET_CRITICAL_PCT = 100.0
_BRIEFING_SEVERITY_RANK = {"critical": 0, "warning": 1, "info": 2}

# Line-type domain order (spec-067 table) — the fixed tiebreak used once two
# lines share the same severity. Health (spec-069) sits after todos, before
# budget lines — "health is the day's 'life' half" (spec-069 §C).
_DOMAIN_OVERDUE_TODOS = 0
_DOMAIN_DUE_TODAY_TODOS = 1
_DOMAIN_HEALTH = 2
_DOMAIN_BUDGET_GUARDRAILS = 3
_DOMAIN_RECURRING_DUE = 4
_DOMAIN_NET_WORTH = 5
_DOMAIN_PENDING_REVIEW = 6
_DOMAIN_WEEKLY_SUMMARY = 7
_DOMAIN_FRESH_INSIGHTS = 8
_DOMAIN_TAX_DATES = 9
# Tax dates (advance tax, LRS 180-day mark, long-term date, ELSS unlock) join the briefing this
# close to the day, so nothing is nagged about weeks ahead (spec-113 §5.4).
_TAX_DATES_WINDOW_DAYS = 7

_INSIGHT_ENTITY_ROUTES = {
    "spending_category_anomaly": "/money/spending",
    "spending_budget_pace": "/money/budget",
    "spending_category_recurring": "/money/budget",
}


class MorningBriefingWorkflow:
    """Composes the deterministic morning briefing (spec-067): one ordered,
    severity-ranked list over existing read models, zero LLM involvement.
    Each line type is built independently and degrades to omission on
    failure — the same per-section isolation as ``DashboardSummaryWorkflow``
    — so one failing domain never blanks the whole briefing."""

    def __init__(
        self,
        todo_service: TodoService,
        budget_service: BudgetService,
        investing_performance_service: PerformanceService,
        recurring_transaction_service: RecurringTransactionService,
        notification_service: NotificationService,
        import_repo: ImportRepository,
        weekly_summary_repo: WeeklySummaryRepository,
        finance_setting_repo: FinanceSettingRepository,
        health_service: HealthService | None = None,
        user_repo: UserRepository | None = None,
        tax_whatif_service: TaxWhatIfService | None = None,
    ):
        self.todo_service = todo_service
        self.budget_service = budget_service
        self.investing_performance_service = investing_performance_service
        self.recurring_transaction_service = recurring_transaction_service
        self.notification_service = notification_service
        self.import_repo = import_repo
        self.weekly_summary_repo = weekly_summary_repo
        self.finance_setting_repo = finance_setting_repo
        self.health_service = health_service
        self.user_repo = user_repo
        self.tax_whatif_service = tax_whatif_service

    async def get_briefing(self, workspace_id: int, user_id: int) -> BriefingResponse:
        now = datetime.now(UTC)

        # Get user's timezone for snapshot date calculation
        user_tz = "UTC"
        if self.user_repo is not None:
            user = await self.user_repo.get_by_id(user_id)
            if user and user.timezone:
                user_tz = user.timezone

        raw_lines: list[tuple[int, BriefingLine]] = []

        builders = [
            (_DOMAIN_OVERDUE_TODOS, self._overdue_todo_lines(workspace_id, now)),
            (_DOMAIN_DUE_TODAY_TODOS, self._due_today_todo_lines(workspace_id, now)),
            (_DOMAIN_HEALTH, self._health_lines(workspace_id, now)),
            (_DOMAIN_BUDGET_GUARDRAILS, self._budget_guardrail_lines(workspace_id, now)),
            (_DOMAIN_RECURRING_DUE, self._recurring_due_lines(workspace_id, now)),
            (_DOMAIN_NET_WORTH, self._net_worth_lines(workspace_id, user_tz)),
            (_DOMAIN_PENDING_REVIEW, self._pending_review_lines(workspace_id)),
            (_DOMAIN_WEEKLY_SUMMARY, self._weekly_summary_lines(workspace_id, now)),
            (_DOMAIN_FRESH_INSIGHTS, self._fresh_insight_lines(workspace_id, user_id, now)),
            (_DOMAIN_TAX_DATES, self._tax_date_lines(workspace_id, user_tz)),
        ]
        for domain_order, coro in builders:
            try:
                lines = await coro
            except Exception:
                logger.exception(
                    "morning_briefing_line_failed", workspace_id=workspace_id, domain=domain_order
                )
                continue
            for line in lines:
                raw_lines.append((domain_order, line))

        def _sort_key(item: tuple[int, BriefingLine]):
            domain_order, line = item
            pid = line.source.entity_public_id
            return (
                _BRIEFING_SEVERITY_RANK.get(line.severity, 3),
                domain_order,
                0 if pid else 1,
                pid or "",
                line.source.route,
                line.text,
            )

        raw_lines.sort(key=_sort_key)
        lines = [line for _, line in raw_lines]

        if len(lines) > _BRIEFING_MAX_LINES:
            overflow_count = len(lines) - (_BRIEFING_MAX_LINES - 1)
            hidden_actionable = any(line.actionable for line in lines[_BRIEFING_MAX_LINES - 1 :])
            lines = lines[: _BRIEFING_MAX_LINES - 1]
            lines.append(
                BriefingLine(
                    severity="info",
                    # The note stands in for what it hides: it must not turn a day with an
                    # actionable item into "all clear".
                    actionable=hidden_actionable,
                    text=f"...and {overflow_count} more item{'s' if overflow_count != 1 else ''}",
                    source=BriefingSource(route="/notifications"),
                )
            )

        reporting_currency = "USD"
        try:
            setting = await self.finance_setting_repo.get_by_workspace(workspace_id)
            if setting and setting.reporting_currency_code:
                reporting_currency = setting.reporting_currency_code
        except Exception:
            logger.exception("morning_briefing_currency_lookup_failed", workspace_id=workspace_id)

        return BriefingResponse(
            generated_at=now,
            all_clear=not any(line.actionable for line in lines),
            reporting_currency=reporting_currency,
            lines=lines,
        )

    async def _overdue_todo_lines(self, workspace_id: int, now: datetime) -> list[BriefingLine]:
        _open_count, overdue_count = await self.todo_service.get_summary_counts(workspace_id, now)
        if overdue_count <= 0:
            return []
        top_items = await self.todo_service.get_overdue_items(workspace_id, now, limit=1)
        top = top_items[0] if top_items else None
        plural = "s" if overdue_count != 1 else ""
        text = (
            f'{overdue_count} overdue task{plural} — top: "{top.title}"'
            if top
            else (f"{overdue_count} overdue task{plural}")
        )
        return [
            BriefingLine(
                severity="critical",
                actionable=True,
                text=text,
                source=BriefingSource(
                    entity_type="todo",
                    entity_public_id=str(top.public_id) if top else None,
                    route="/todo",
                ),
            )
        ]

    async def _due_today_todo_lines(self, workspace_id: int, now: datetime) -> list[BriefingLine]:
        upcoming = await self.todo_service.get_next_due_items(workspace_id, now, limit=20)
        today = now.date()
        due_today = [item for item in upcoming if item.due_date and item.due_date.date() == today]
        if not due_today:
            return []
        top = due_today[0]
        plural = "s" if len(due_today) != 1 else ""
        return [
            BriefingLine(
                severity="warning",
                actionable=True,
                text=f'{len(due_today)} task{plural} due today — next: "{top.title}"',
                source=BriefingSource(
                    entity_type="todo", entity_public_id=str(top.public_id), route="/todo"
                ),
            )
        ]

    async def _health_lines(self, workspace_id: int, now: datetime) -> list[BriefingLine]:
        """Two Health Memory line types (spec-069 §C): (a) doses due today /
        missed yesterday, (b) weight weekly move. Facts only — no advice, per
        the trust boundary. No-op when health_service isn't wired (feature
        can be toggled off without touching the workflow signature)."""
        if self.health_service is None:
            return []
        today = now.date()
        yesterday = today - timedelta(days=1)
        today_slots = await self.health_service.get_schedule(workspace_id, today)
        yesterday_slots = await self.health_service.get_schedule(workspace_id, yesterday)
        missed_yesterday = sum(1 for s in yesterday_slots if s.status == "missed")

        # "Due today" means still outstanding — a dose already logged as taken or
        # skipped is resolved and must drop off the briefing (a taken dose kept
        # showing "due today" for the rest of the day). pending/missed remain, as
        # a missed dose can still be logged late.
        due_today = sum(1 for s in today_slots if s.status not in ("taken", "skipped"))

        lines: list[BriefingLine] = []
        if due_today or missed_yesterday:
            parts = []
            if due_today:
                plural = "s" if due_today != 1 else ""
                parts.append(f"{due_today} dose{plural} due today")
            if missed_yesterday:
                plural = "s" if missed_yesterday != 1 else ""
                parts.append(f"{missed_yesterday} missed yesterday")
            lines.append(
                BriefingLine(
                    severity="warning" if missed_yesterday else "info",
                    actionable=True,
                    text=", ".join(parts),
                    source=BriefingSource(route="/health"),
                )
            )

        trend = await self.health_service.get_weight_trend(workspace_id, days=30)
        week_ago = now - timedelta(days=7)
        recent_entries = [e for e in trend.entries if e.measured_at >= week_ago]
        if len(recent_entries) >= 2 and trend.delta_7d_kg is not None:
            sign = "+" if trend.delta_7d_kg >= 0 else ""
            lines.append(
                BriefingLine(
                    severity="info",
                    text=f"weight {sign}{trend.delta_7d_kg:.1f} kg this week",
                    source=BriefingSource(route="/health"),
                )
            )
        return lines

    async def _budget_guardrail_lines(self, workspace_id: int, now: datetime) -> list[BriefingLine]:
        today = now.date()
        status = await self.budget_service.get_month_budget_status(
            workspace_id, today.replace(day=1), as_of=today
        )
        _, days_in_month = calendar.monthrange(today.year, today.month)
        days_remaining = max(1, days_in_month - today.day + 1)

        lines: list[BriefingLine] = []
        for item in status.lines:
            if item.limit == Decimal("0"):
                continue
            utilization_pct = item.used_pct or 0.0
            if utilization_pct < _BRIEFING_BUDGET_WARNING_PCT:
                continue
            severity = "critical" if utilization_pct >= _BRIEFING_BUDGET_CRITICAL_PCT else "warning"
            day_word = "day" if days_remaining == 1 else "days"
            is_group = item.kind == "group"
            entity_id = item.category_group_id if is_group else item.category_id
            lines.append(
                BriefingLine(
                    severity=severity,
                    actionable=True,
                    text=(
                        f"{item.category_group_name if is_group else item.category_name} "
                        f"budget at {utilization_pct:.0f}% with {days_remaining} {day_word} left"
                    ),
                    source=BriefingSource(
                        entity_type="budget_group" if is_group else "budget_category",
                        entity_public_id=str(entity_id) if entity_id else None,
                        route="/money/budget",
                    ),
                )
            )
        return lines

    async def _recurring_due_lines(self, workspace_id: int, now: datetime) -> list[BriefingLine]:
        today = now.date()
        tomorrow = today + timedelta(days=1)
        lines: list[BriefingLine] = []

        due_transactions = await self.recurring_transaction_service.get_due_between(
            workspace_id, today, tomorrow
        )
        for rule, category_name in due_transactions:
            due_word = "today" if rule.next_due_date == today else "tomorrow"
            label = rule.description or category_name
            lines.append(
                BriefingLine(
                    severity="info",
                    actionable=True,
                    text=f"Recurring {rule.type} due {due_word}: {label} ({rule.amount:.2f})",
                    source=BriefingSource(
                        entity_type="recurring_transaction",
                        entity_public_id=str(rule.public_id),
                        route="/money/budget",
                    ),
                )
            )

        due_todo_rules = await self.todo_service.get_recurring_rules_due_between(
            workspace_id, today, tomorrow
        )
        for rule in due_todo_rules:
            due_word = "today" if rule.next_due_date == today else "tomorrow"
            lines.append(
                BriefingLine(
                    severity="info",
                    actionable=True,
                    text=f'Recurring todo due {due_word}: "{rule.title}"',
                    source=BriefingSource(
                        entity_type="recurring_todo_rule",
                        entity_public_id=str(rule.public_id),
                        route="/todo?tab=recurring",
                    ),
                )
            )
        return lines

    async def _net_worth_lines(self, workspace_id: int, user_tz: str = "UTC") -> list[BriefingLine]:
        as_of = datetime.now(UTC)
        performance = await self.investing_performance_service.summary(workspace_id, user_tz)
        if performance.daily_change is None:
            return []
        degraded = performance.valuation_status in ("partial", "conversion_required")
        sign = "+" if performance.daily_change >= 0 else ""
        pct_text = (
            f" ({sign}{performance.daily_change_pct:.2f}%)"
            if performance.daily_change_pct is not None
            else ""
        )
        time_text = as_of.strftime("%H:%M UTC")
        text = f"Portfolio {sign}{performance.daily_change:.2f}{pct_text} today (as of {time_text})"
        if degraded:
            text += f" — valuation {performance.valuation_status}"
        return [
            BriefingLine(
                severity="warning" if degraded else "info",
                text=text,
                source=BriefingSource(route="/portfolio"),
            )
        ]

    async def _tax_date_lines(self, workspace_id: int, user_tz: str) -> list[BriefingLine]:
        """Tax dates due within a week, each an actionable line (spec-113 §5.4).

        The briefing also loads on Today, so this asks the service for the cheap path: lots and
        orders only, and the year's estimate (a FIFO replay) only when an advance-tax instalment
        is itself within the window.
        """
        if self.tax_whatif_service is None:
            return []
        report = await self.tax_whatif_service.tax_dates(
            workspace_id,
            horizon_days=_TAX_DATES_WINDOW_DAYS,
            timezone_name=user_tz,
            advance_within_days=_TAX_DATES_WINDOW_DAYS,
        )
        lines: list[BriefingLine] = []
        for item in tax_dates_response(report)["dates"]:
            days = item["days_until"]
            if not 0 <= days <= _TAX_DATES_WINDOW_DAYS:
                continue
            when = "today" if days == 0 else "tomorrow" if days == 1 else f"in {days} days"
            severity = "info"
            if item["kind"] == "advance_tax":
                outstanding = Decimal(item["outstanding_inr"])
                if outstanding <= 0:
                    continue
                severity = "warning"
                text = f"Advance tax due {when}: about ₹{outstanding:,.2f} (estimate)"
            elif item["kind"] == "lrs_repatriation":
                severity = "warning"
                amount = Decimal(item["unreinvested_native"])
                text = (
                    f"Foreign sale proceeds: {item['currency']} {amount:,.2f} to reinvest or "
                    f"bring back {when}"
                )
            elif item["kind"] == "long_term":
                text = f"{item['symbol']} turns long-term {when}"
            else:
                text = f"{item['symbol']} unlocks {when}"
            lines.append(
                BriefingLine(
                    severity=severity,
                    actionable=True,
                    text=text,
                    source=BriefingSource(route="/portfolio/tax"),
                )
            )
        return lines

    async def _pending_review_lines(self, workspace_id: int) -> list[BriefingLine]:
        batches, total = await self.import_repo.list_pending_review(workspace_id, limit=1)
        if total <= 0:
            return []
        plural = "s" if total != 1 else ""
        top = batches[0] if batches else None
        return [
            BriefingLine(
                severity="warning",
                actionable=True,
                text=f"{total} import{plural} awaiting commit",
                source=BriefingSource(
                    entity_type="import_batch",
                    entity_public_id=str(top.public_id) if top else None,
                    route="/settings/data",
                ),
            )
        ]

    async def _weekly_summary_lines(self, workspace_id: int, now: datetime) -> list[BriefingLine]:
        latest = await self.weekly_summary_repo.latest(workspace_id)
        if latest is None:
            return []
        # Already opened it? Drop the line — reading is the natural dismissal
        # (spec-080), instead of nagging for the full freshness window.
        if latest.read_at is not None:
            return []
        age = now - latest.generated_at
        if age > timedelta(hours=_BRIEFING_WEEKLY_SUMMARY_FRESH_HOURS):
            return []
        return [
            BriefingLine(
                severity="info",
                text=f"Weekly summary for week of {latest.week_start.isoformat()} is ready",
                source=BriefingSource(
                    entity_type="weekly_summary",
                    entity_public_id=str(latest.public_id),
                    route="/",
                ),
            )
        ]

    async def _fresh_insight_lines(
        self, workspace_id: int, user_id: int, now: datetime
    ) -> list[BriefingLine]:
        since = now - timedelta(hours=_BRIEFING_FRESH_INSIGHT_HOURS)
        notifications = await self.notification_service.list_recent_unread(
            workspace_id, user_id, "insight", since, limit=5
        )
        lines = []
        for notification in notifications:
            severity = (
                notification.severity
                if notification.severity
                in (
                    "critical",
                    "warning",
                    "info",
                )
                else "info"
            )
            route = _INSIGHT_ENTITY_ROUTES.get(notification.entity_type or "", "/notifications")
            lines.append(
                BriefingLine(
                    severity=severity,
                    text=notification.title,
                    source=BriefingSource(
                        entity_type=notification.entity_type,
                        entity_public_id=str(notification.entity_public_id)
                        if notification.entity_public_id
                        else None,
                        route=route,
                    ),
                )
            )
        return lines
