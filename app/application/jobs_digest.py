import asyncio
from datetime import UTC, date, datetime, timedelta

import structlog
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.insights import generate_workspace_insights
from app.application.jobs_common import (
    BUDGET_GUARDRAILS_LOCK_KEY,
    WORKSPACE_EVALUATION_TIMEOUT_SECONDS,
    _job_attr,
    _release_session_advisory_lock,
    _resolve_owner_workspace_and_user,
    run_workspace_job,
)
from app.application.workflows import (
    MorningBriefingWorkflow,
    build_job_failure_digest_email,
    build_job_health_heartbeat_email,
    cleanup_expired_exports,
    cleanup_expired_sessions,
    cleanup_import_previews,
    collect_job_health_heartbeat_summary,
    collect_unnotified_job_failures,
    deliver_pending_email_notifications,
    deliver_pending_push_notifications,
    evaluate_workspace_budget_guardrails,
    evaluate_workspace_kpi_breaches,
    mark_job_failures_notified,
    process_workspace_medication_reminders,
    process_workspace_todo_reminders,
    purge_resolved_job_failures,
)
from app.auth.repository import UserRepository
from app.config import settings
from app.core.constants import (
    ADVISORY_LOCK_DASHBOARD_INSIGHTS,
    ADVISORY_LOCK_EMAIL_DELIVERY,
    ADVISORY_LOCK_EXPORT_CLEANUP,
    ADVISORY_LOCK_IMPORT_PREVIEW_CLEANUP,
    ADVISORY_LOCK_JOB_FAILURE_DIGEST,
    ADVISORY_LOCK_JOB_HEALTH_HEARTBEAT,
    ADVISORY_LOCK_KPI_GUARDRAILS,
    ADVISORY_LOCK_MEDICATION_REMINDER,
    ADVISORY_LOCK_MONTHLY_SUMMARY,
    ADVISORY_LOCK_MORNING_BRIEFING,
    ADVISORY_LOCK_PUSH_DELIVERY,
    ADVISORY_LOCK_SESSION_CLEANUP,
    ADVISORY_LOCK_TODO_REMINDER,
    ADVISORY_LOCK_WEEKLY_SUMMARY,
)
from app.core.database import postgres
from app.finance.repository import (
    AccountRepository,
    FinanceSettingRepository,
    FxRateRepository,
)
from app.health.measurements.service import MeasurementService
from app.health.repository import (
    MedicationEventRepository,
    MedicationRepository,
)
from app.health.service import HealthService
from app.imports.repository import ImportRepository
from app.investing.performance_service import PerformanceService
from app.investing.repository import (
    CashBalanceRepository,
    HoldingPriceRepository,
    HoldingRepository,
    InstrumentRepository,
    InvestingOrderRepository,
    LotRepository,
    PortfolioSnapshotRepository,
    ReferenceSecurityRepository,
)
from app.investing.tax_service import TaxService
from app.investing.tax_whatif_service import TaxWhatIfService
from app.notifications.email import send_email
from app.notifications.repository import NotificationRepository
from app.notifications.service import NotificationService
from app.observability.posthog_client import capture_exception
from app.platform.models import Workspace, WorkspaceMembership, WorkspaceRole
from app.spending.repository import (
    BudgetRepository,
    CategoryGroupRepository,
    CategoryRepository,
    RecurringTransactionRepository,
    TransactionRepository,
)
from app.spending.service import BudgetService, RecurringTransactionService
from app.summaries.repository import (
    MonthlySummaryRepository,
    WeeklySummaryRepository,
    WorkspaceSummarySettingRepository,
)
from app.summaries.service import MonthlySummaryService, WeeklySummaryService
from app.todo.repository import TodoRepository
from app.todo.service import TodoService

logger = structlog.get_logger(__name__)


async def budget_guardrails_job(workspace_id: int | None = None) -> None:
    """
    Cron-triggered job that evaluates budget guardrails across all active
    workspaces (Spec 009).

    Execution model:
      1. Acquire a Postgres advisory transaction lock to prevent concurrent
         execution during rolling deploys.
      2. Fetch the list of active workspaces.
      3. Iterate workspaces, evaluating each in its own isolated DB transaction.
         One workspace failure is logged and skipped; others continue.
      4. Each workspace evaluation has a bounded timeout to avoid unbounded
         drain on application shutdown.
    """
    await run_workspace_job(
        job_name="budget_guardrails_job",
        lock_key=BUDGET_GUARDRAILS_LOCK_KEY,
        workspace_id=workspace_id,
        process_workspace=lambda s, ws: _job_attr(
            "evaluate_workspace_budget_guardrails", evaluate_workspace_budget_guardrails
        )(s, ws),
    )


# Advisory lock key — separate from budget_guardrails to allow concurrent runs
KPI_GUARDRAILS_LOCK_KEY = ADVISORY_LOCK_KPI_GUARDRAILS


async def kpi_guardrails_job(workspace_id: int | None = None) -> None:
    """Cron-triggered job that evaluates custom financial KPI targets across
    all active workspaces (spec-077), writing `Notification` rows
    (category="kpi") directly on breach — rides the same cadence as
    budget_guardrails_job but its own advisory lock key so the two can run
    concurrently."""
    await run_workspace_job(
        job_name="kpi_guardrails_job",
        lock_key=KPI_GUARDRAILS_LOCK_KEY,
        workspace_id=workspace_id,
        process_workspace=lambda s, ws: evaluate_workspace_kpi_breaches(s, ws),
    )


# Advisory lock key — see app.core.constants for the full registry
DASHBOARD_INSIGHTS_LOCK_KEY = ADVISORY_LOCK_DASHBOARD_INSIGHTS


async def dashboard_insights_job(workspace_id: int | None = None) -> None:
    """Cron-triggered job that runs the three dashboard-insight detectors
    (spending anomaly, budget pace, new recurring charge — spec-058) across
    all active workspaces, writing `Notification` rows (category="insight")."""
    await run_workspace_job(
        job_name="dashboard_insights_job",
        lock_key=DASHBOARD_INSIGHTS_LOCK_KEY,
        workspace_id=workspace_id,
        process_workspace=lambda s, ws: generate_workspace_insights(s, ws),
    )


WEEKLY_SUMMARY_LOCK_KEY = ADVISORY_LOCK_WEEKLY_SUMMARY

WEEKLY_SUMMARY_ROLE_ORDER = {
    WorkspaceRole.OWNER: 0,
    WorkspaceRole.ADMIN: 1,
    WorkspaceRole.MEMBER: 2,
    WorkspaceRole.VIEWER: 3,
}


async def weekly_summary_job(
    workspace_id: int | None = None,
    week_start: date | None = None,
    respect_cadence: bool = False,
    ignore_lock: bool = False,
) -> None:
    """
    Generates weekly summaries for active workspaces. The real scheduler
    ticks this hourly with `respect_cadence=True`, so each tick only
    generates for workspaces whose `workspace_summary_settings` row
    (spec-076 — per-workspace day-of-week + hour) matches the current UTC
    day/hour; a workspace with no row defaults to Monday hour 1, preserving
    the pre-spec-076 global Monday 01:30 UTC schedule.

    `respect_cadence` defaults to False so CLI/manual/test invocations keep
    the pre-spec-076 behavior of always processing every targeted workspace
    regardless of the clock — cadence gating is a scheduler-tick concern,
    not something an explicit "run this now" call should silently skip.
    """
    start_time = datetime.now(UTC)
    _job_attr("logger", logger).info("weekly_summary_job_start", job_name="weekly_summary_job")

    async with postgres.async_session_maker() as session:
        has_lock = True
        if not ignore_lock:
            lock_res = await session.execute(
                select(func.pg_try_advisory_lock(WEEKLY_SUMMARY_LOCK_KEY))
            )
            has_lock = bool(lock_res.scalar())
        if not has_lock:
            await session.rollback()
            _job_attr("logger", logger).info(
                "weekly_summary_job_skipped_lock_held",
                job_name="weekly_summary_job",
            )
            return

        try:
            # Fetch plain rows, not ORM objects: a later per-workspace rollback
            # expires every object loaded on this session, and touching an
            # expired attribute afterwards would raise (async lazy-load).
            if workspace_id is not None:
                ids_res = await session.execute(
                    select(Workspace.id).where(Workspace.id == workspace_id, Workspace.is_active)
                )
            else:
                ids_res = await session.execute(select(Workspace.id).where(Workspace.is_active))
            workspace_ids = list(ids_res.scalars().all())
            if workspace_id is not None and not workspace_ids:
                _job_attr("logger", logger).warning(
                    "weekly_summary_job_workspace_not_found_or_inactive",
                    workspace_id=workspace_id,
                )
            if respect_cadence and workspace_id is None and workspace_ids:
                cadence_repo = WorkspaceSummarySettingRepository(session)
                workspace_ids = await cadence_repo.list_due(
                    workspace_ids, start_time.weekday(), start_time.hour
                )
            # user ids per workspace, sorted owner → admin → member → viewer
            user_ids_by_workspace: dict[int, list[int]] = {}
            if workspace_ids:
                memberships_res = await session.execute(
                    select(
                        WorkspaceMembership.workspace_id,
                        WorkspaceMembership.user_id,
                        WorkspaceMembership.role,
                    ).where(WorkspaceMembership.workspace_id.in_(workspace_ids))
                )
                rows_by_workspace: dict[int, list[tuple[int, object]]] = {}
                for ws_id, user_id, role in memberships_res.all():
                    rows_by_workspace.setdefault(ws_id, []).append((user_id, role))
                for ws_id, rows in rows_by_workspace.items():
                    rows.sort(key=lambda row: WEEKLY_SUMMARY_ROLE_ORDER.get(row[1], 99))
                    user_ids_by_workspace[ws_id] = [user_id for user_id, _role in rows]
            # End the read transaction; the session-level advisory lock survives.
            await session.commit()

            # Calculate week_start as the Monday of the previous week
            if week_start is None:
                today = start_time.date()
                days_since_monday = today.weekday()
                last_monday = today - timedelta(days=days_since_monday + 7)
            else:
                last_monday = week_start

            for workspace_id in workspace_ids:
                ws_start = datetime.now(UTC)
                try:
                    member_user_ids = user_ids_by_workspace.get(workspace_id, [])
                    if not member_user_ids:
                        continue

                    async with session.begin():
                        summary_repo = WeeklySummaryRepository(session)
                        notification_repo = NotificationRepository(session)
                        notification_service = _job_attr(
                            "NotificationService", NotificationService
                        )(notification_repo)
                        service = WeeklySummaryService(summary_repo, session, notification_service)

                        primary_user_id = member_user_ids[0]
                        await asyncio.wait_for(
                            service.generate_for_workspace_week(
                                workspace_id, primary_user_id, last_monday
                            ),
                            timeout=WORKSPACE_EVALUATION_TIMEOUT_SECONDS,
                        )

                        for member_user_id in member_user_ids[1:]:
                            await notification_service.notify(
                                workspace_id=workspace_id,
                                user_id=member_user_id,
                                category="system",
                                severity="info",
                                title=f"Weekly summary ready: {last_monday.isoformat()}",
                                module="application",
                            )

                    duration_ms = (datetime.now(UTC) - ws_start).total_seconds() * 1000
                    _job_attr("logger", logger).info(
                        "weekly_summary_workspace_success",
                        job_name="weekly_summary_job",
                        workspace_id=workspace_id,
                        duration_ms=duration_ms,
                        status="success",
                    )
                except TimeoutError:
                    duration_ms = (datetime.now(UTC) - ws_start).total_seconds() * 1000
                    _job_attr("logger", logger).error(
                        "weekly_summary_workspace_timeout",
                        job_name="weekly_summary_job",
                        workspace_id=workspace_id,
                        duration_ms=duration_ms,
                        status="timeout",
                    )
                except Exception as exc:
                    duration_ms = (datetime.now(UTC) - ws_start).total_seconds() * 1000
                    _job_attr("logger", logger).error(
                        "weekly_summary_workspace_failed",
                        job_name="weekly_summary_job",
                        workspace_id=workspace_id,
                        duration_ms=duration_ms,
                        status="failed",
                        exc_info=True,
                    )
                    capture_exception(exc, job_name="weekly_summary_job")

            total_ms = (datetime.now(UTC) - start_time).total_seconds() * 1000
            _job_attr("logger", logger).info(
                "weekly_summary_job_completed",
                job_name="weekly_summary_job",
                duration_ms=total_ms,
                workspace_count=len(workspace_ids),
            )
        finally:
            if not ignore_lock and has_lock:
                await _release_session_advisory_lock(
                    session, WEEKLY_SUMMARY_LOCK_KEY, "weekly_summary_job"
                )


MONTHLY_SUMMARY_LOCK_KEY = ADVISORY_LOCK_MONTHLY_SUMMARY


async def monthly_summary_job(
    workspace_id: int | None = None,
    month_start: date | None = None,
    ignore_lock: bool = False,
) -> None:
    """Generates monthly financial close summaries for active workspaces.

    Runs on the 1st of each calendar month at 01:00 UTC for the previous
    calendar month.
    """
    start_time = datetime.now(UTC)
    _job_attr("logger", logger).info("monthly_summary_job_start", job_name="monthly_summary_job")

    async with postgres.async_session_maker() as session:
        has_lock = True
        if not ignore_lock:
            lock_res = await session.execute(
                select(func.pg_try_advisory_lock(MONTHLY_SUMMARY_LOCK_KEY))
            )
            has_lock = bool(lock_res.scalar())
        if not has_lock:
            await session.rollback()
            _job_attr("logger", logger).info(
                "monthly_summary_job_skipped_lock_held",
                job_name="monthly_summary_job",
            )
            return

        try:
            if workspace_id is not None:
                ids_res = await session.execute(
                    select(Workspace.id).where(Workspace.id == workspace_id, Workspace.is_active)
                )
            else:
                ids_res = await session.execute(select(Workspace.id).where(Workspace.is_active))
            workspace_ids = list(ids_res.scalars().all())
            if workspace_id is not None and not workspace_ids:
                _job_attr("logger", logger).warning(
                    "monthly_summary_job_workspace_not_found_or_inactive",
                    workspace_id=workspace_id,
                )

            user_ids_by_workspace: dict[int, list[int]] = {}
            if workspace_ids:
                memberships_res = await session.execute(
                    select(
                        WorkspaceMembership.workspace_id,
                        WorkspaceMembership.user_id,
                        WorkspaceMembership.role,
                    ).where(WorkspaceMembership.workspace_id.in_(workspace_ids))
                )
                rows_by_workspace: dict[int, list[tuple[int, object]]] = {}
                for ws_id, user_id, role in memberships_res.all():
                    rows_by_workspace.setdefault(ws_id, []).append((user_id, role))
                for ws_id, rows in rows_by_workspace.items():
                    rows.sort(key=lambda row: WEEKLY_SUMMARY_ROLE_ORDER.get(row[1], 99))
                    user_ids_by_workspace[ws_id] = [user_id for user_id, _role in rows]

            await session.commit()

            if month_start is None:
                today = start_time.date()
                first_of_this_month = today.replace(day=1)
                last_month_end = first_of_this_month - timedelta(days=1)
                target_month_start = last_month_end.replace(day=1)
            else:
                target_month_start = month_start.replace(day=1)

            month_label = target_month_start.strftime("%B %Y")

            for target_workspace_id in workspace_ids:
                ws_start = datetime.now(UTC)
                try:
                    member_user_ids = user_ids_by_workspace.get(target_workspace_id, [])
                    if not member_user_ids:
                        continue

                    async with session.begin():
                        summary_repo = MonthlySummaryRepository(session)
                        notification_repo = NotificationRepository(session)
                        notification_service = _job_attr(
                            "NotificationService", NotificationService
                        )(notification_repo)
                        service = _job_attr("MonthlySummaryService", MonthlySummaryService)(
                            summary_repo, session, notification_service
                        )

                        primary_user_id = member_user_ids[0]
                        await asyncio.wait_for(
                            service.generate_for_workspace_month(
                                target_workspace_id, primary_user_id, target_month_start
                            ),
                            timeout=WORKSPACE_EVALUATION_TIMEOUT_SECONDS,
                        )

                        for member_user_id in member_user_ids[1:]:
                            await notification_service.notify(
                                workspace_id=target_workspace_id,
                                user_id=member_user_id,
                                category="system",
                                severity="info",
                                title=f"Monthly summary ready: {month_label}",
                                module="application",
                            )

                    duration_ms = (datetime.now(UTC) - ws_start).total_seconds() * 1000
                    _job_attr("logger", logger).info(
                        "monthly_summary_workspace_success",
                        job_name="monthly_summary_job",
                        workspace_id=target_workspace_id,
                        duration_ms=duration_ms,
                        status="success",
                    )
                except Exception as exc:
                    duration_ms = (datetime.now(UTC) - ws_start).total_seconds() * 1000
                    _job_attr("logger", logger).error(
                        "monthly_summary_workspace_failed",
                        job_name="monthly_summary_job",
                        workspace_id=target_workspace_id,
                        duration_ms=duration_ms,
                        status="failed",
                        exc_info=True,
                    )
                    capture_exception(exc, job_name="monthly_summary_job")

            total_ms = (datetime.now(UTC) - start_time).total_seconds() * 1000
            _job_attr("logger", logger).info(
                "monthly_summary_job_completed",
                job_name="monthly_summary_job",
                duration_ms=total_ms,
                workspace_count=len(workspace_ids),
            )
        finally:
            if not ignore_lock and has_lock:
                await _release_session_advisory_lock(
                    session, MONTHLY_SUMMARY_LOCK_KEY, "monthly_summary_job"
                )


EXPORT_CLEANUP_LOCK_KEY = ADVISORY_LOCK_EXPORT_CLEANUP


JOB_FAILURE_DIGEST_LOCK_KEY = ADVISORY_LOCK_JOB_FAILURE_DIGEST
JOB_HEALTH_HEARTBEAT_LOCK_KEY = ADVISORY_LOCK_JOB_HEALTH_HEARTBEAT


async def job_failure_digest_job() -> None:
    """Daily digest of job/workspace units that failed since the last digest
    (spec-088 Layer C1). Silence (no unnotified rows) means no email -- never
    an "all clear" spam message."""
    if not settings.JOB_FAILURE_DIGEST_ENABLED:
        _job_attr("logger", logger).info(
            "job_failure_digest_job_disabled", job_name="job_failure_digest_job"
        )
        return

    start_time = datetime.now(UTC)
    _job_attr("logger", logger).info(
        "job_failure_digest_job_start", job_name="job_failure_digest_job"
    )

    async with postgres.async_session_maker() as session, session.begin():
        lock_res = await session.execute(
            select(func.pg_try_advisory_xact_lock(JOB_FAILURE_DIGEST_LOCK_KEY))
        )
        if not lock_res.scalar():
            _job_attr("logger", logger).info(
                "job_failure_digest_job_skipped_lock_held", job_name="job_failure_digest_job"
            )
            return

        rows = await collect_unnotified_job_failures(session)
        if not rows:
            _job_attr("logger", logger).info(
                "job_failure_digest_job_no_new_failures", job_name="job_failure_digest_job"
            )
            return

        subject, html = build_job_failure_digest_email(rows)

        if settings.OWNER_ALERT_EMAIL:
            result = await _job_attr("send_email", send_email)(
                to=settings.OWNER_ALERT_EMAIL, subject=subject, html=html
            )
            if not result.success:
                _job_attr("logger", logger).warning(
                    "job_failure_digest_job_email_failed",
                    job_name="job_failure_digest_job",
                    skipped=result.skipped,
                    error=result.error_detail,
                )
        else:
            _job_attr("logger", logger).info(
                "job_failure_digest_job_email_skipped_no_owner_email",
                job_name="job_failure_digest_job",
            )

        owner = await _resolve_owner_workspace_and_user(session)
        if owner is not None:
            owner_workspace_id, owner_user_id = owner
            notification_repo = NotificationRepository(session)
            notification_service = _job_attr("NotificationService", NotificationService)(
                notification_repo
            )
            await notification_service.notify(
                workspace_id=owner_workspace_id,
                user_id=owner_user_id,
                category="system",
                severity="warning",
                title=f"{len(rows)} job failure(s) need attention",
                body=subject,
                module="application",
            )

        await mark_job_failures_notified(session, [row.id for row in rows if row.id is not None])

    total_ms = (datetime.now(UTC) - start_time).total_seconds() * 1000
    _job_attr("logger", logger).info(
        "job_failure_digest_job_completed",
        job_name="job_failure_digest_job",
        duration_ms=total_ms,
        failure_count=len(rows),
    )


async def job_health_heartbeat_job() -> None:
    """Weekly "the monitoring itself is alive" proof (spec-088 Layer C2).
    Sends even at zero failures -- its absence is the signal something in the
    pipeline (cron/email/app) is broken, not a claim that everything's fine."""
    if not settings.JOB_HEALTH_HEARTBEAT_ENABLED:
        _job_attr("logger", logger).info(
            "job_health_heartbeat_job_disabled", job_name="job_health_heartbeat_job"
        )
        return
    if not settings.OWNER_ALERT_EMAIL:
        _job_attr("logger", logger).info(
            "job_health_heartbeat_job_skipped_no_owner_email",
            job_name="job_health_heartbeat_job",
        )
        return

    start_time = datetime.now(UTC)
    _job_attr("logger", logger).info(
        "job_health_heartbeat_job_start", job_name="job_health_heartbeat_job"
    )

    async with postgres.async_session_maker() as session, session.begin():
        lock_res = await session.execute(
            select(func.pg_try_advisory_xact_lock(JOB_HEALTH_HEARTBEAT_LOCK_KEY))
        )
        if not lock_res.scalar():
            _job_attr("logger", logger).info(
                "job_health_heartbeat_job_skipped_lock_held", job_name="job_health_heartbeat_job"
            )
            return

        since = start_time - timedelta(days=7)
        summary = await collect_job_health_heartbeat_summary(session, since)
        subject, html = build_job_health_heartbeat_email(summary)
        result = await _job_attr("send_email", send_email)(
            to=settings.OWNER_ALERT_EMAIL, subject=subject, html=html
        )
        if not result.success:
            _job_attr("logger", logger).warning(
                "job_health_heartbeat_job_email_failed",
                job_name="job_health_heartbeat_job",
                skipped=result.skipped,
                error=result.error_detail,
            )

    total_ms = (datetime.now(UTC) - start_time).total_seconds() * 1000
    _job_attr("logger", logger).info(
        "job_health_heartbeat_job_completed",
        job_name="job_health_heartbeat_job",
        duration_ms=total_ms,
        total_failures=summary.total,
    )


async def export_cleanup_job() -> None:
    """
    Cron-triggered job that purges/marks expired exports (Spec 006).
    """
    start_time = datetime.now(UTC)
    _job_attr("logger", logger).info("export_cleanup_job_start", job_name="export_cleanup_job")

    async with postgres.async_session_maker() as session, session.begin():
        lock_res = await session.execute(
            select(func.pg_try_advisory_xact_lock(EXPORT_CLEANUP_LOCK_KEY))
        )
        has_lock = lock_res.scalar()
        if not has_lock:
            _job_attr("logger", logger).info(
                "export_cleanup_job_skipped_lock_held",
                job_name="export_cleanup_job",
            )
            return

        try:
            cleaned_count = await cleanup_expired_exports(session)
            purged_job_failures = await purge_resolved_job_failures(session)  # spec-088 retention

            total_ms = (datetime.now(UTC) - start_time).total_seconds() * 1000
            _job_attr("logger", logger).info(
                "export_cleanup_job_completed",
                job_name="export_cleanup_job",
                duration_ms=total_ms,
                cleaned_count=cleaned_count,
                purged_job_failures=purged_job_failures,
            )
        except Exception as exc:
            total_ms = (datetime.now(UTC) - start_time).total_seconds() * 1000
            _job_attr("logger", logger).error(
                "export_cleanup_job_failed",
                job_name="export_cleanup_job",
                duration_ms=total_ms,
                status="failed",
                exc_info=True,
            )
            capture_exception(exc, job_name="export_cleanup_job")
            raise


SESSION_CLEANUP_LOCK_KEY = ADVISORY_LOCK_SESSION_CLEANUP
IMPORT_PREVIEW_CLEANUP_LOCK_KEY = ADVISORY_LOCK_IMPORT_PREVIEW_CLEANUP


async def session_cleanup_job() -> None:
    """
    Cron-triggered job that purges expired and revoked authentication sessions (Spec 003).
    """
    start_time = datetime.now(UTC)
    _job_attr("logger", logger).info("session_cleanup_job_start", job_name="session_cleanup_job")

    async with postgres.async_session_maker() as session, session.begin():
        lock_res = await session.execute(
            select(func.pg_try_advisory_xact_lock(SESSION_CLEANUP_LOCK_KEY))
        )
        has_lock = lock_res.scalar()
        if not has_lock:
            _job_attr("logger", logger).info(
                "session_cleanup_job_skipped_lock_held",
                job_name="session_cleanup_job",
            )
            return

        try:
            cleaned_count = await cleanup_expired_sessions(session)

            total_ms = (datetime.now(UTC) - start_time).total_seconds() * 1000
            _job_attr("logger", logger).info(
                "session_cleanup_job_completed",
                job_name="session_cleanup_job",
                duration_ms=total_ms,
                cleaned_count=cleaned_count,
            )
        except Exception as exc:
            total_ms = (datetime.now(UTC) - start_time).total_seconds() * 1000
            _job_attr("logger", logger).error(
                "session_cleanup_job_failed",
                job_name="session_cleanup_job",
                duration_ms=total_ms,
                status="failed",
                exc_info=True,
            )
            capture_exception(exc, job_name="session_cleanup_job")
            raise


async def import_preview_cleanup_job() -> None:
    """
    Cron-triggered job that purges stale import preview rows (Spec 020).
    """
    start_time = datetime.now(UTC)
    _job_attr("logger", logger).info(
        "import_preview_cleanup_job_start", job_name="import_preview_cleanup_job"
    )

    async with postgres.async_session_maker() as session, session.begin():
        lock_res = await session.execute(
            select(func.pg_try_advisory_xact_lock(IMPORT_PREVIEW_CLEANUP_LOCK_KEY))
        )
        has_lock = lock_res.scalar()
        if not has_lock:
            _job_attr("logger", logger).info(
                "import_preview_cleanup_job_skipped_lock_held",
                job_name="import_preview_cleanup_job",
            )
            return

        try:
            cleaned_count = await cleanup_import_previews(session)

            total_ms = (datetime.now(UTC) - start_time).total_seconds() * 1000
            _job_attr("logger", logger).info(
                "import_preview_cleanup_job_completed",
                job_name="import_preview_cleanup_job",
                duration_ms=total_ms,
                cleaned_count=cleaned_count,
            )
        except Exception as exc:
            total_ms = (datetime.now(UTC) - start_time).total_seconds() * 1000
            _job_attr("logger", logger).error(
                "import_preview_cleanup_job_failed",
                job_name="import_preview_cleanup_job",
                duration_ms=total_ms,
                status="failed",
                exc_info=True,
            )
            capture_exception(exc, job_name="import_preview_cleanup_job")
            raise


# Advisory lock key — see app.core.constants for the full registry
PUSH_DELIVERY_LOCK_KEY = ADVISORY_LOCK_PUSH_DELIVERY


async def push_delivery_job() -> None:
    """Cron-triggered job that drains pending push-channel NotificationDelivery
    rows (spec-052). Global, not per-workspace — a delivery queue has no
    natural workspace-iteration shape, so this follows fx_rate_ingestion_job's
    single-lock/single-session pattern rather than run_workspace_job."""
    if (
        not settings.VAPID_PRIVATE_KEY
        or not settings.VAPID_PUBLIC_KEY
        or not settings.VAPID_SUBJECT
    ):
        return

    start_time = datetime.now(UTC)
    _job_attr("logger", logger).info("push_delivery_job_start", job_name="push_delivery_job")

    async with postgres.async_session_maker() as session, session.begin():
        lock_res = await session.execute(
            select(func.pg_try_advisory_xact_lock(PUSH_DELIVERY_LOCK_KEY))
        )
        has_lock = lock_res.scalar()
        if not has_lock:
            _job_attr("logger", logger).info(
                "push_delivery_job_skipped_lock_held", job_name="push_delivery_job"
            )
            return

        try:
            counts = await deliver_pending_push_notifications(session)

            total_ms = (datetime.now(UTC) - start_time).total_seconds() * 1000
            _job_attr("logger", logger).info(
                "push_delivery_job_completed",
                job_name="push_delivery_job",
                duration_ms=total_ms,
                **counts,
            )
        except Exception as exc:
            total_ms = (datetime.now(UTC) - start_time).total_seconds() * 1000
            _job_attr("logger", logger).error(
                "push_delivery_job_failed",
                job_name="push_delivery_job",
                duration_ms=total_ms,
                status="failed",
                exc_info=True,
            )
            capture_exception(exc, job_name="push_delivery_job")
            raise


# Advisory lock key — see app.core.constants for the full registry
EMAIL_DELIVERY_LOCK_KEY = ADVISORY_LOCK_EMAIL_DELIVERY


async def email_delivery_job() -> None:
    """Cron-triggered job that drains pending email-channel NotificationDelivery
    rows (spec-081), mirroring push_delivery_job. Gated on both
    ``EMAIL_ENABLED`` (explicit master switch) and ``RESEND_API_KEY`` —
    while inert, pending rows simply accumulate until both are configured."""
    if not settings.EMAIL_ENABLED or not settings.RESEND_API_KEY:
        return

    start_time = datetime.now(UTC)
    _job_attr("logger", logger).info("email_delivery_job_start", job_name="email_delivery_job")

    async with postgres.async_session_maker() as session, session.begin():
        lock_res = await session.execute(
            select(func.pg_try_advisory_xact_lock(EMAIL_DELIVERY_LOCK_KEY))
        )
        has_lock = lock_res.scalar()
        if not has_lock:
            _job_attr("logger", logger).info(
                "email_delivery_job_skipped_lock_held", job_name="email_delivery_job"
            )
            return

        try:
            counts = await deliver_pending_email_notifications(
                session, limit=settings.EMAIL_DELIVERY_BATCH_CAP
            )

            total_ms = (datetime.now(UTC) - start_time).total_seconds() * 1000
            _job_attr("logger", logger).info(
                "email_delivery_job_completed",
                job_name="email_delivery_job",
                duration_ms=total_ms,
                **counts,
            )
        except Exception as exc:
            total_ms = (datetime.now(UTC) - start_time).total_seconds() * 1000
            _job_attr("logger", logger).error(
                "email_delivery_job_failed",
                job_name="email_delivery_job",
                duration_ms=total_ms,
                status="failed",
                exc_info=True,
            )
            capture_exception(exc, job_name="email_delivery_job")
            raise


# Advisory lock key — see app.core.constants for the full registry
TODO_REMINDER_LOCK_KEY = ADVISORY_LOCK_TODO_REMINDER


async def todo_reminder_job(workspace_id: int | None = None) -> None:
    """Cron-triggered job that creates due-reminder Notifications for
    incomplete todos (spec-052) — the first real notification source that
    makes push delivery worth having. Idempotent via Todo.reminded_at."""
    window_end = datetime.now(UTC) + timedelta(minutes=settings.TODO_REMINDER_INTERVAL_MINUTES)

    await run_workspace_job(
        job_name="todo_reminder_job",
        lock_key=TODO_REMINDER_LOCK_KEY,
        workspace_id=workspace_id,
        process_workspace=lambda s, ws: process_workspace_todo_reminders(s, ws, window_end),
    )


# Advisory lock key — see app.core.constants for the full registry
MEDICATION_REMINDER_LOCK_KEY = ADVISORY_LOCK_MEDICATION_REMINDER


async def medication_reminder_job(workspace_id: int | None = None) -> None:
    """Cron-triggered job that creates due-reminder Notifications for
    medication dose slots (spec-069) — clone of todo_reminder_job. Idempotent
    via Medication.last_reminded_slot."""
    now = datetime.now(UTC)
    window_end = now + timedelta(minutes=settings.HEALTH_REMINDER_INTERVAL_MINUTES)

    await run_workspace_job(
        job_name="medication_reminder_job",
        lock_key=MEDICATION_REMINDER_LOCK_KEY,
        workspace_id=workspace_id,
        process_workspace=lambda s, ws: process_workspace_medication_reminders(
            s, ws, now, window_end
        ),
    )


MORNING_BRIEFING_LOCK_KEY = ADVISORY_LOCK_MORNING_BRIEFING

_BRIEFING_SEVERITY_RANK = {"critical": 0, "warning": 1, "info": 2}


async def morning_briefing_job(workspace_id: int | None = None) -> None:
    """Cron-triggered job that composes each workspace's morning briefing
    (spec-067) and, if at least one line is actionable (spec-115), writes ONE
    ``Notification`` (category="briefing", severity = the most severe
    actionable line, body = the top 3 actionable line texts). Info-only and
    all-clear workspaces get nothing — calm by default. Push delivery for this category defaults ON for users with an
    active push subscription even absent an explicit preference row (see
    ``NotificationService.notify``'s "briefing" special case)."""

    async def _process_workspace(session: AsyncSession, workspace: Workspace) -> None:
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
            _job_attr("logger", logger).warning(
                "morning_briefing_no_members", workspace_id=workspace.id
            )
            return

        category_repo = CategoryRepository(session)
        category_group_repo = CategoryGroupRepository(session)
        budget_repo = BudgetRepository(session)
        finance_setting_repo = FinanceSettingRepository(session)
        fx_rate_repo = FxRateRepository(session)
        account_repo = AccountRepository(session)
        instrument_repo = InstrumentRepository(session)
        holding_repo = HoldingRepository(session)
        cash_repo = CashBalanceRepository(session)
        holding_price_repo = HoldingPriceRepository(session)
        snapshot_repo = PortfolioSnapshotRepository(session)
        notification_repo = NotificationRepository(session)
        notification_service = _job_attr("NotificationService", NotificationService)(
            notification_repo
        )

        workflow = MorningBriefingWorkflow(
            todo_service=TodoService(TodoRepository(session)),
            budget_service=BudgetService(budget_repo, category_repo, category_group_repo),
            investing_performance_service=PerformanceService(
                holding_repo,
                cash_repo,
                holding_price_repo,
                snapshot_repo,
                finance_setting_repo,
                fx_rate_repo,
                instrument_repo,
                account_repo,
            ),
            recurring_transaction_service=RecurringTransactionService(
                RecurringTransactionRepository(session),
                TransactionRepository(session),
                category_repo,
                account_repo,
                finance_setting_repo,
            ),
            notification_service=notification_service,
            import_repo=ImportRepository(session),
            weekly_summary_repo=WeeklySummaryRepository(session),
            finance_setting_repo=finance_setting_repo,
            health_service=HealthService(
                MedicationRepository(session),
                MedicationEventRepository(session),
                MeasurementService.from_session(session),
            ),
            user_repo=UserRepository(session),
            tax_whatif_service=TaxWhatIfService(
                TaxService(
                    session=session,
                    order_repository=InvestingOrderRepository(session),
                    reference_repository=ReferenceSecurityRepository(session),
                    account_repository=account_repo,
                    instrument_repository=instrument_repo,
                    fx_rate_repository=fx_rate_repo,
                ),
                holding_repo,
                LotRepository(session),
                holding_price_repo,
            ),
        )

        briefing = await workflow.get_briefing(workspace.id, user_id)
        actionable_lines = [line for line in briefing.lines if line.actionable]
        if not actionable_lines:
            _job_attr("logger", logger).info(
                "morning_briefing_skipped_nothing_actionable", workspace_id=workspace.id
            )
            return

        top_severity = min(
            (line.severity for line in actionable_lines),
            key=lambda severity: _BRIEFING_SEVERITY_RANK.get(severity, 3),
        )
        body = " · ".join(line.text for line in actionable_lines[:3])
        await notification_service.notify(
            workspace_id=workspace.id,
            user_id=user_id,
            category="briefing",
            severity=top_severity,
            title="Morning briefing",
            body=body,
            module="application",
        )

    await run_workspace_job(
        job_name="morning_briefing_job",
        lock_key=MORNING_BRIEFING_LOCK_KEY,
        process_workspace=_process_workspace,
        workspace_id=workspace_id,
    )
