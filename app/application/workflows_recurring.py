from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import structlog
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.audit import AuditLogger, snapshot_columns
from app.core.recurrence import advance_due_date
from app.finance.repository import (
    AccountRepository,
    FinanceSettingRepository,
)
from app.notifications.models import Notification
from app.notifications.repository import NotificationRepository
from app.notifications.service import NotificationService
from app.platform.models import Workspace, WorkspaceMembership
from app.spending.models import (
    RecurringTransaction,
    SpendingBudget,
    SpendingCategory,
    SpendingTransaction,
    TransactionType,
)
from app.spending.repository import (
    CategoryGroupRepository,
    CategoryRepository,
    KpiRepository,
)
from app.spending.repository import TransactionRepository as SpendingTransactionRepository
from app.spending.service import (
    KpiService,
)
from app.todo.models import PriorityEnum, RecurringTodoRule, Todo
from app.todo.repository import TodoRepository
from app.todo.service import _TODO_AUDIT_FIELDS, TodoService

logger = structlog.get_logger(__name__)


def _snapshot_todo(todo: Todo) -> dict:
    data = snapshot_columns(todo, _TODO_AUDIT_FIELDS)
    # Convert date field to ISO format for JSON serialization
    if data.get("due_date") is not None:
        data["due_date"] = data["due_date"].isoformat()
    return data


async def evaluate_workspace_budget_guardrails(session: AsyncSession, workspace: Workspace) -> None:
    """
    Evaluate budget guardrail thresholds for a single workspace.

    For each budget in the current month:
    - If spend >= WARNING_THRESHOLD: upsert a system todo (idempotent).
    - If spend >= CRITICAL_THRESHOLD: escalate to critical priority.
    - If spend drops back below threshold: auto-resolve the system todo.
    - All actions are written to the audit log within the same transaction.
    """
    logger.info("evaluating_budget_guardrails", workspace_id=workspace.id)

    # 1. Resolve workspace owner for assigning system todos
    members_res = await session.execute(
        select(WorkspaceMembership.user_id)
        .where(WorkspaceMembership.workspace_id == workspace.id)
        .order_by(
            (WorkspaceMembership.role == "owner").desc(), WorkspaceMembership.created_at.asc()
        )
        .limit(1)
    )
    user_id = members_res.scalar()
    if not user_id:
        logger.warning("no_members_in_workspace", workspace_id=workspace.id)
        return

    # 2. Determine current month date bounds
    today = datetime.now(UTC).date()
    month_start = today.replace(day=1)
    if month_start.month == 12:
        next_month_start = month_start.replace(year=month_start.year + 1, month=1)
    else:
        next_month_start = month_start.replace(month=month_start.month + 1)

    current_month_dt = datetime(month_start.year, month_start.month, 1, tzinfo=UTC)
    next_month_dt = datetime(next_month_start.year, next_month_start.month, 1, tzinfo=UTC)

    # 3. Fetch budgets for current month
    budgets_res = await session.execute(
        select(SpendingBudget).where(
            SpendingBudget.workspace_id == workspace.id,
            SpendingBudget.start_month <= month_start,
            or_(
                SpendingBudget.end_month.is_(None),
                SpendingBudget.end_month >= month_start,
            ),
        )
    )
    budgets = budgets_res.scalars().all()
    if not budgets:
        logger.info("no_budgets_for_workspace", workspace_id=workspace.id, month=str(month_start))
        return

    # 4. Build category lookup map
    cats_res = await session.execute(
        select(SpendingCategory).where(SpendingCategory.workspace_id == workspace.id)
    )
    cats = {c.id: c for c in cats_res.scalars().all()}

    # 5. Aggregate expense spend per category for the current month in SQL
    tx_sum_query = (
        select(SpendingTransaction.category_id, func.sum(SpendingTransaction.amount))
        .where(
            SpendingTransaction.workspace_id == workspace.id,
            SpendingTransaction.type == TransactionType.expense,
            SpendingTransaction.occurred_at >= current_month_dt,
            SpendingTransaction.occurred_at < next_month_dt,
        )
        .group_by(SpendingTransaction.category_id)
    )
    tx_sum_res = await session.execute(tx_sum_query)
    spend_per_category = {cat_id: float(total or 0.0) for cat_id, total in tx_sum_res.all()}

    # 6. Pre-fetch all relevant system todos for this workspace to avoid N+1 queries
    todos_res = await session.execute(
        select(Todo).where(
            Todo.workspace_id == workspace.id,
            Todo.system_key.like("budget:guardrail:%"),
        )
    )
    todos_map = {todo.system_key: todo for todo in todos_res.scalars().all()}

    audit_logger = AuditLogger(session)
    todo_service = TodoService(TodoRepository(session))

    # 7. Evaluate each budget against thresholds
    for budget in budgets:
        category = cats.get(budget.category_id)
        if not category:
            continue

        budget_amount = float(budget.amount)
        if budget_amount <= 0:
            continue

        actual_spend = spend_per_category.get(budget.category_id, 0.0)
        ratio = actual_spend / budget_amount
        system_key = f"budget:guardrail:{budget.category_id}"

        todo = todos_map.get(system_key)

        is_warning = ratio >= settings.BUDGET_WARNING_THRESHOLD
        is_critical = ratio >= settings.BUDGET_CRITICAL_THRESHOLD

        if is_warning:
            severity = "critical" if is_critical else "warning"
            title = f"[Budget] {severity.capitalize()}: {category.name}"
            desc = (
                f"Your spend for {category.name} is {actual_spend:.2f} "
                f"of your {budget_amount:.2f} budget ({ratio * 100:.1f}%)."
            )
            priority = PriorityEnum.high if is_critical else PriorityEnum.medium

            todo, change = await todo_service.ensure_system_task(
                workspace_id=workspace.id,  # type: ignore[arg-type]
                user_id=user_id,  # type: ignore[arg-type]
                system_key=system_key,
                title=title,
                description=desc,
                priority=priority,
                existing_todo=todo,
                audit_logger=audit_logger,
                audit_module="application",
                audit_action="budget_guardrail_triggered",
            )
            todos_map[system_key] = todo
            if change == "updated":
                logger.info(
                    "budget_guardrail_todo_updated",
                    workspace_id=workspace.id,
                    category=category.name,
                    severity=severity,
                    ratio=f"{ratio:.1%}",
                )
            elif change == "created":
                logger.info(
                    "budget_guardrail_todo_created",
                    workspace_id=workspace.id,
                    category=category.name,
                    severity=severity,
                    ratio=f"{ratio:.1%}",
                )
        else:
            # Spend dropped below threshold — auto-resolve the guardrail todo
            if todo and not todo.completed:
                before_snap = _snapshot_todo(todo)
                todo.completed = True
                todo.updated_at = datetime.now(UTC)
                session.add(todo)
                await session.flush()
                after_snap = _snapshot_todo(todo)
                changed_fields = [k for k in before_snap if before_snap[k] != after_snap[k]]
                await audit_logger.log(
                    workspace_id=workspace.id,
                    actor_id=user_id,
                    action="budget_guardrail_triggered",
                    module="application",
                    entity_type="todo",
                    entity_id=todo.id,  # type: ignore[arg-type]
                    details={
                        "entity_public_id": str(todo.public_id),
                        "before": before_snap,
                        "after": after_snap,
                        "changed_fields": changed_fields,
                    },
                )
                logger.info(
                    "budget_guardrail_todo_auto_resolved",
                    workspace_id=workspace.id,
                    category=category.name,
                )


async def evaluate_workspace_kpi_breaches(session: AsyncSession, workspace: Workspace) -> None:
    """Evaluate every active custom financial KPI for a workspace and notify
    on target breaches (spec-077).

    Unlike budget guardrails (which drive a system Todo, resolved generically
    by ``todo_reminder_job``), spec-077 names ``Notification(category="kpi")``
    directly — mirrors ``app.application.insights``'s detector shape:
    dedup via an existence check on ``Notification.entity_public_id`` scoped
    to the KPI's current window, rather than a stored breach-state row, since
    KPI values are always recomputed and never persisted (spec-077: "no new
    stored aggregates")."""
    if workspace.id is None:
        return

    members_res = await session.execute(
        select(WorkspaceMembership.user_id)
        .where(WorkspaceMembership.workspace_id == workspace.id)
        .order_by(
            (WorkspaceMembership.role == "owner").desc(), WorkspaceMembership.created_at.asc()
        )
        .limit(1)
    )
    user_id = members_res.scalar()
    if not user_id:
        logger.warning("kpi_guardrails_no_members", workspace_id=workspace.id)
        return

    kpi_service = KpiService(
        KpiRepository(session),
        CategoryRepository(session),
        CategoryGroupRepository(session),
        AccountRepository(session),
        SpendingTransactionRepository(session),
    )
    notification_service = NotificationService(NotificationRepository(session))

    for kpi, current_value, is_breached in await kpi_service.evaluate_active_kpis(workspace.id):
        if not is_breached:
            continue

        _, _, window_start, _ = kpi_service._window_bounds(  # noqa: SLF001 — same-module evaluator
            kpi.evaluation_window, datetime.now(UTC).date()
        )
        window_start_dt = datetime.combine(window_start, datetime.min.time(), tzinfo=UTC)

        already_notified = await session.execute(
            select(Notification.id).where(
                Notification.workspace_id == workspace.id,
                Notification.user_id == user_id,
                Notification.category == "kpi",
                Notification.entity_type == "financial_kpi",
                Notification.entity_public_id == kpi.public_id,
                Notification.created_at >= window_start_dt,
            )
        )
        if already_notified.scalar() is not None:
            continue

        direction_text = "at most" if kpi.target_direction == "lte" else "at least"
        await notification_service.notify(
            workspace_id=workspace.id,
            user_id=user_id,
            category="kpi",
            severity="warning",
            title=f"KPI breached: {kpi.name}",
            body=(
                f"{kpi.name} is {current_value:.2f} {kpi.currency_code} this "
                f"{kpi.evaluation_window.replace('_', ' ')}, target is {direction_text} "
                f"{kpi.target_value:.2f} {kpi.currency_code}."
            ),
            module="spending",
            entity_type="financial_kpi",
            entity_public_id=kpi.public_id,
        )
        logger.info(
            "kpi_breach_notified",
            workspace_id=workspace.id,
            kpi_id=str(kpi.public_id),
            current_value=str(current_value),
        )


# ---------------------------------------------------------------------------
# Recurring Transactions Workflow (Spec 013)
# ---------------------------------------------------------------------------


def _resolve_generation_account_id(
    recurrence: RecurringTransaction,
    active_account_ids: set[int],
    default_account_id: int | None,
    workspace_id: int,
) -> int | None:
    """Resolve the account a generated transaction should post against.

    The recurrence's own account_id is normally already valid (spec-054/084
    enforce it at create/update time), but an account can be deactivated
    after being linked to a rule, so re-check here (defense in depth, same
    concern _resolve_create_account_id already handles for the default-
    account case) and fall back to the workspace's current default. Legacy
    rules created before spec-084 have account_id = NULL and keep generating
    NULL-account transactions unless/until the workspace has a default.

    Takes pre-fetched active_account_ids/default_account_id (one query per
    workspace, not per recurrence) to avoid an N+1 query pattern.
    """
    if recurrence.account_id is not None and recurrence.account_id in active_account_ids:
        return recurrence.account_id

    if default_account_id is not None:
        return default_account_id

    if recurrence.account_id is not None:
        logger.warning(
            "recurring_generation_account_unresolved",
            workspace_id=workspace_id,
            recurrence_id=recurrence.id,
        )
    return None


async def process_workspace_recurring_transactions(
    session: AsyncSession, workspace: Workspace
) -> int:
    """
    Generate spending transactions for all due recurring rules in a workspace.

    For each active recurring transaction whose next_due_date <= today:
    - Generate a SpendingTransaction (with recurring_transaction_id linked).
    - Advance next_due_date by frequency * interval.
    - Repeat until next_due_date > today (catch-up mode).
    - Cap catch-up at settings.RECURRING_TXN_CATCHUP_LIMIT_DAYS to prevent runaway.
    - If the new next_due_date > end_date, deactivate the rule.
    - Emit an audit event per generated transaction.

    Returns the total number of transactions generated across all recurrences.
    """
    today = datetime.now(UTC).date()
    catchup_limit_days = settings.RECURRING_TXN_CATCHUP_LIMIT_DAYS
    catchup_boundary = today - timedelta(days=catchup_limit_days)

    logger.info("processing_recurring_transactions", workspace_id=workspace.id, today=str(today))

    # Fetch the workspace owner for the audit actor_id
    members_res = await session.execute(
        select(WorkspaceMembership.user_id)
        .where(WorkspaceMembership.workspace_id == workspace.id)
        .order_by(
            (WorkspaceMembership.role == "owner").desc(), WorkspaceMembership.created_at.asc()
        )
        .limit(1)
    )
    user_id = members_res.scalar()
    if not user_id:
        logger.warning("no_members_in_workspace_recurring", workspace_id=workspace.id)
        return 0

    # Fetch all due recurring rules for this workspace
    due_recurrences_res = await session.execute(
        select(RecurringTransaction).where(
            RecurringTransaction.workspace_id == workspace.id,
            RecurringTransaction.is_active == True,  # noqa: E712
            RecurringTransaction.next_due_date <= today,
        )
    )
    due_recurrences = due_recurrences_res.scalars().all()

    if not due_recurrences:
        logger.info("no_due_recurrences", workspace_id=workspace.id)
        return 0

    # Pre-fetch once per workspace (not per recurrence) to avoid an N+1
    # query pattern in the loop below.
    account_repo = AccountRepository(session)
    workspace_accounts = await account_repo.list_workspace_account_rows(
        workspace.id, limit=10000, offset=0
    )
    active_account_ids = {a.id for a in workspace_accounts if a.is_active}  # type: ignore[misc]

    default_account_id: int | None = None
    setting_repo = FinanceSettingRepository(session)
    setting = await setting_repo.get_by_workspace(workspace.id)
    if (
        setting
        and setting.default_spending_account_id is not None
        and setting.default_spending_account_id in active_account_ids
    ):
        default_account_id = setting.default_spending_account_id

    audit_logger = AuditLogger(session)
    total_generated = 0
    catchup_warned = False
    generated_txs: list[tuple[SpendingTransaction, RecurringTransaction]] = []

    for recurrence in due_recurrences:
        # Safety: if due date predates boundary, fast-forward preserving cadence alignment.
        if recurrence.next_due_date < catchup_boundary:
            # The scheduler was down for too long; log warning and fast-forward
            if not catchup_warned:
                logger.warning(
                    "recurring_catchup_cap_applied",
                    workspace_id=workspace.id,
                    recurrence_id=recurrence.id,
                    days_overdue=(today - recurrence.next_due_date).days,
                    cap_days=catchup_limit_days,
                )
                catchup_warned = True
            while recurrence.next_due_date < catchup_boundary:
                next_due = advance_due_date(
                    recurrence.next_due_date,
                    recurrence.frequency,
                    recurrence.interval,
                    anchor_day=recurrence.anchor_date.day,
                    monthly_mode=recurrence.monthly_mode,
                    by_weekday=recurrence.by_weekday,
                    by_ordinal=recurrence.by_ordinal,
                )
                if next_due <= recurrence.next_due_date:
                    logger.error(
                        "recurring_catchup_advance_failed",
                        workspace_id=workspace.id,
                        recurrence_id=recurrence.id,
                        prev_due=str(recurrence.next_due_date),
                        next_due=str(next_due),
                    )
                    break
                recurrence.next_due_date = next_due

        generated_count = 0
        effective_account_id = _resolve_generation_account_id(
            recurrence, active_account_ids, default_account_id, workspace.id
        )

        # Inner catch-up loop — generate one transaction per missed period
        while recurrence.next_due_date <= today:
            # Respect end_date: skip if already past it
            if recurrence.end_date and recurrence.next_due_date > recurrence.end_date:
                recurrence.is_active = False
                break

            # Generate the spending transaction
            occurred_at = datetime.combine(recurrence.next_due_date, datetime.min.time()).replace(
                tzinfo=UTC
            )
            tx = SpendingTransaction(
                workspace_id=workspace.id,
                user_id=user_id,
                category_id=recurrence.category_id,
                account_id=effective_account_id,
                amount=recurrence.amount,
                type=recurrence.type,
                description=recurrence.description,
                occurred_at=occurred_at,
                recurring_transaction_id=recurrence.id,
            )
            session.add(tx)
            generated_txs.append((tx, recurrence))

            # Advance to next occurrence
            prev_due = recurrence.next_due_date
            recurrence.next_due_date = advance_due_date(
                recurrence.next_due_date,
                recurrence.frequency,
                recurrence.interval,
                anchor_day=recurrence.anchor_date.day,
                monthly_mode=recurrence.monthly_mode,
                by_weekday=recurrence.by_weekday,
                by_ordinal=recurrence.by_ordinal,
            )
            if recurrence.next_due_date <= prev_due:
                logger.error(
                    "recurring_transaction_advance_failed",
                    workspace_id=workspace.id,
                    recurrence_id=recurrence.id,
                    prev_due=str(prev_due),
                    next_due=str(recurrence.next_due_date),
                )
                break
            recurrence.last_generated_at = datetime.now(UTC)
            generated_count += 1
            total_generated += 1

            # Deactivate if past end_date after advancing
            if recurrence.end_date and recurrence.next_due_date > recurrence.end_date:
                recurrence.is_active = False
                logger.info(
                    "recurring_transaction_exhausted",
                    workspace_id=workspace.id,
                    recurrence_id=recurrence.id,
                )
                break

        session.add(recurrence)

        if generated_count > 0:
            logger.info(
                "recurring_transactions_generated",
                workspace_id=workspace.id,
                recurrence_id=recurrence.id,
                count=generated_count,
            )
        elif generated_count == 0 and not recurrence.is_active:
            # Was already past end_date when we picked it up
            session.add(recurrence)

    await session.flush()
    for tx, recurrence in generated_txs:
        # Audit generated transactions after a single batch flush so tx IDs exist.
        after_snap = {
            "amount": str(tx.amount),
            "type": tx.type,
            "occurred_at": tx.occurred_at.isoformat(),
            "description": tx.description,
            "recurring_transaction_id": recurrence.id,
            "recurring_public_id": str(recurrence.public_id),
        }
        await audit_logger.log(
            workspace_id=workspace.id,
            actor_id=user_id,
            action="recurring_transaction_generated",
            module="application",
            entity_type="spending_transaction",
            entity_id=tx.id,  # type: ignore[arg-type]
            details={
                "entity_public_id": str(tx.public_id),
                "before": None,
                "after": after_snap,
                "changed_fields": list(after_snap.keys()),
            },
        )
    return total_generated


async def process_workspace_recurring_todos(session: AsyncSession, workspace: Workspace) -> int:
    """Generate due todos from recurring todo rules for one workspace."""
    today = datetime.now(UTC).date()
    catchup_limit_days = settings.RECURRING_TODO_CATCHUP_LIMIT_DAYS
    catchup_boundary = today - timedelta(days=catchup_limit_days)
    logger.info("processing_recurring_todos", workspace_id=workspace.id, today=str(today))

    members_res = await session.execute(
        select(WorkspaceMembership.user_id)
        .where(WorkspaceMembership.workspace_id == workspace.id)
        .order_by(
            (WorkspaceMembership.role == "owner").desc(), WorkspaceMembership.created_at.asc()
        )
        .limit(1)
    )
    user_id = members_res.scalar()
    if not user_id:
        logger.warning("no_members_in_workspace_recurring_todos", workspace_id=workspace.id)
        return 0

    rules_res = await session.execute(
        select(RecurringTodoRule).where(
            RecurringTodoRule.workspace_id == workspace.id,
            RecurringTodoRule.is_active == True,  # noqa: E712
            RecurringTodoRule.next_due_date <= today,
        )
    )
    rules = rules_res.scalars().all()
    if not rules:
        return 0

    generated = 0
    for rule in rules:
        if rule.next_due_date < catchup_boundary:
            while rule.next_due_date < catchup_boundary:
                next_due = advance_due_date(
                    rule.next_due_date,
                    rule.frequency,
                    rule.interval,
                    anchor_day=rule.anchor_date.day,
                    monthly_mode=rule.monthly_mode,
                    by_weekday=rule.by_weekday,
                    by_ordinal=rule.by_ordinal,
                )
                if next_due <= rule.next_due_date:
                    logger.error(
                        "recurring_todo_catchup_advance_failed",
                        workspace_id=workspace.id,
                        rule_id=rule.id,
                        prev_due=str(rule.next_due_date),
                        next_due=str(next_due),
                    )
                    break
                rule.next_due_date = next_due
        while rule.is_active and rule.next_due_date <= today:
            if rule.end_date and rule.next_due_date > rule.end_date:
                rule.is_active = False
                break
            try:
                rule_timezone = ZoneInfo(rule.timezone or "UTC")
            except ZoneInfoNotFoundError:
                logger.warning(
                    "recurring_todo_invalid_timezone",
                    workspace_id=workspace.id,
                    rule_id=rule.id,
                    timezone=rule.timezone,
                )
                rule_timezone = UTC
            due_dt = datetime.combine(
                rule.next_due_date,
                rule.due_time or time.min,
                tzinfo=rule_timezone,
            ).astimezone(UTC)
            session.add(
                Todo(
                    workspace_id=workspace.id,
                    user_id=user_id,
                    title=rule.title,
                    description=rule.description,
                    due_date=due_dt,
                    priority=rule.priority,
                    completed=False,
                )
            )
            generated += 1
            prev_due = rule.next_due_date
            rule.next_due_date = advance_due_date(
                rule.next_due_date,
                rule.frequency,
                rule.interval,
                anchor_day=rule.anchor_date.day,
                monthly_mode=rule.monthly_mode,
                by_weekday=rule.by_weekday,
                by_ordinal=rule.by_ordinal,
            )
            if rule.next_due_date <= prev_due:
                logger.error(
                    "recurring_todo_advance_failed",
                    workspace_id=workspace.id,
                    rule_id=rule.id,
                    prev_due=str(prev_due),
                    next_due=str(rule.next_due_date),
                )
                break
            rule.last_generated_at = datetime.now(UTC)
            if rule.end_date and rule.next_due_date > rule.end_date:
                rule.is_active = False
            session.add(rule)

    await session.flush()
    return generated
