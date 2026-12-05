import asyncio
import html as html_lib
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
import structlog
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.models import User
from app.auth.repository import AuthSessionRepository
from app.config import settings
from app.core.job_failures import JobFailure
from app.core.retry import TRANSIENT_JOB_EXCEPTIONS, retry_async
from app.exports.models import ExportRecord, ExportStatus
from app.exports.repository import ExportRepository
from app.exports.service import ExportService
from app.finance.repository import (
    CurrencyRepository,
    FxRateRepository,
)
from app.finance.schemas import FxRateUpsert
from app.finance.service import FxRateService
from app.health.repository import MedicationEventRepository, MedicationRepository
from app.health.schedule import (
    get_dose_slots_in_window,
    interval_next_due_date,
    slot_datetimes_on,
)
from app.imports.models import ImportBatch, ImportPreviewRow
from app.notifications.email import send_email
from app.notifications.push import send_web_push
from app.notifications.repository import NotificationRepository, PushSubscriptionRepository
from app.notifications.service import NotificationService
from app.platform.models import Workspace
from app.todo.repository import TodoRepository

logger = structlog.get_logger(__name__)


def _wf_attr(name: str, default):
    facade = sys.modules.get("app.application.workflows")
    return getattr(facade, name, default) if facade is not None else default


async def ingest_fx_rates(session: AsyncSession) -> None:
    """
    Ingest daily FX rates from ExchangeRate-API (https://www.exchangerate-api.com).
    Uses USD as the base currency.
    If the API key is not configured or the call fails, raises an exception cleanly.
    """
    if not settings.EXCHANGERATE_API_KEY:
        raise ValueError("EXCHANGERATE_API_KEY environment variable is not configured.")

    logger.info("ingesting_fx_rates_start", base_currency="USD")

    url = f"https://v6.exchangerate-api.com/v6/{settings.EXCHANGERATE_API_KEY}/latest/USD"

    async def _fetch() -> dict:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            return resp.json()

    # spec-088: retry only the network call. The DB upserts below are cheap,
    # idempotent date-keyed writes and stay outside the retry loop.
    data = await retry_async(
        _fetch,
        attempts=settings.JOB_RETRY_MAX_ATTEMPTS,
        base_delay_seconds=settings.JOB_RETRY_BASE_DELAY_SECONDS,
        transient_exceptions=TRANSIENT_JOB_EXCEPTIONS,
    )

    if not isinstance(data, dict) or data.get("result") != "success":
        error_type = (
            data.get("error-type", "unknown")
            if isinstance(data, dict)
            else "invalid response format"
        )
        raise ValueError(f"ExchangeRate-API request failed: {error_type}")

    conversion_rates = data.get("conversion_rates")
    if not isinstance(conversion_rates, dict):
        raise ValueError("ExchangeRate-API response is missing conversion_rates")

    for code in ["USD", "GBP", "INR"]:
        if code not in conversion_rates:
            raise KeyError(
                f"Expected currency code '{code}' missing from ExchangeRate-API conversion rates."
            )

    # Base rates relative to USD
    usd_to_gbp = Decimal(str(conversion_rates["GBP"]))
    usd_to_inr = Decimal(str(conversion_rates["INR"]))
    if usd_to_gbp <= 0 or usd_to_inr <= 0:
        raise ValueError("ExchangeRate-API returned non-positive conversion rates.")

    # Derived rates
    raw_rates = [
        # USD -> GBP
        ("USD", "GBP", usd_to_gbp),
        # GBP -> USD
        ("GBP", "USD", Decimal("1.0") / usd_to_gbp),
        # USD -> INR
        ("USD", "INR", usd_to_inr),
        # INR -> USD
        ("INR", "USD", Decimal("1.0") / usd_to_inr),
        # GBP -> INR
        ("GBP", "INR", usd_to_inr / usd_to_gbp),
        # INR -> GBP
        ("INR", "GBP", usd_to_gbp / usd_to_inr),
    ]

    rates_to_upsert = []
    for base, quote, rate in raw_rates:
        quantized_rate = rate.quantize(Decimal("1.0000000000"))
        if quantized_rate <= 0:
            raise ValueError(
                f"Derived rate for {base}/{quote} quantized to non-positive value: {quantized_rate}"
            )
        rates_to_upsert.append((base, quote, quantized_rate))

    currency_repo = CurrencyRepository(session)
    fx_repo = FxRateRepository(session)
    fx_service = FxRateService(fx_repo, currency_repo)

    now = datetime.now(UTC)
    as_of_unix = data.get("time_last_update_unix")
    try:
        as_of = datetime.fromtimestamp(float(as_of_unix), UTC) if as_of_unix is not None else now
    except (ValueError, TypeError):
        as_of = now

    for base, quote, rate in rates_to_upsert:
        payload = FxRateUpsert(
            base_currency_code=base,
            quote_currency_code=quote,
            rate=rate,
            as_of=as_of,
            fetched_at=now,
            source="exchangerate-api",
        )
        await fx_service.upsert(payload)

    logger.info("ingesting_fx_rates_success", count=len(rates_to_upsert))


async def cleanup_expired_exports(session: AsyncSession) -> int:
    """Identify and clean up expired exports based on EXPORT_TTL_DAYS."""

    if not settings.EXPORT_CLEANUP_ENABLED:
        logger.info("export_cleanup_disabled")
        return 0

    cutoff = datetime.now(UTC) - timedelta(days=settings.EXPORT_TTL_DAYS)

    # Query exports to clean up: ready/failed exports older than EXPORT_TTL_DAYS,
    # or pending exports older than EXPORT_TTL_DAYS
    query = select(ExportRecord).where(
        (
            ExportRecord.status.in_([ExportStatus.ready, ExportStatus.failed])
            & (ExportRecord.completed_at < cutoff)
        )
        | ((ExportRecord.status == ExportStatus.pending) & (ExportRecord.created_at < cutoff))
    )
    result = await session.execute(query)
    expired_records = result.scalars().all()

    if not expired_records:
        return 0

    repo = ExportRepository(session)
    service = ExportService(repo)

    cleaned_count = 0
    for record in expired_records:
        try:
            if settings.EXPORT_CLEANUP_DELETE_RECORDS:
                await service.delete_export(record.workspace_id, record.public_id)
            else:
                if settings.EXPORT_CLEANUP_DELETE_FILES and record.storage_key:
                    storage_key = record.storage_key
                    if storage_key.startswith("local://"):
                        filepath = Path(storage_key[8:])
                        try:
                            if await asyncio.to_thread(filepath.exists):
                                await asyncio.to_thread(filepath.unlink)
                        except Exception as e:
                            logger.warning(
                                "failed_to_delete_local_file_cleanup",
                                error=str(e),
                                storage_key=storage_key,
                            )
                    elif storage_key.startswith("s3://"):
                        parts = storage_key[5:].split("/", 1)
                        if len(parts) == 2:
                            bucket, key = parts
                            try:
                                client, _ = service._get_s3_client()
                                await asyncio.to_thread(
                                    client.delete_object, Bucket=bucket, Key=key
                                )
                            except Exception as e:
                                logger.warning(
                                    "failed_to_delete_s3_object_cleanup",
                                    error=str(e),
                                    storage_key=storage_key,
                                )
                    elif not storage_key.startswith("db://"):
                        filepath = Path(storage_key)
                        try:
                            if filepath.is_absolute() and await asyncio.to_thread(filepath.exists):
                                await asyncio.to_thread(filepath.unlink)
                        except Exception as e:
                            logger.warning(
                                "failed_to_delete_local_file_cleanup",
                                error=str(e),
                                storage_key=storage_key,
                            )

                record.status = ExportStatus.expired
                record.artifact_blob = None
                record.storage_key = None
                await repo.save(record, refresh=False)

            cleaned_count += 1
        except Exception as e:
            logger.error(
                "failed_to_clean_expired_export", export_id=record.id, error=str(e), exc_info=True
            )

    await session.flush()
    return cleaned_count


async def cleanup_expired_sessions(session: AsyncSession) -> int:
    """Purge expired and revoked auth sessions."""
    repo = AuthSessionRepository(session)
    return await repo.delete_expired_and_revoked_sessions()


async def cleanup_import_previews(session: AsyncSession) -> int:
    """Delete import preview rows older than IMPORT_PREVIEW_TTL_HOURS."""
    cutoff = datetime.now(UTC) - timedelta(hours=settings.IMPORT_PREVIEW_TTL_HOURS)
    subquery = select(ImportBatch.id).where(ImportBatch.created_at < cutoff)
    statement = delete(ImportPreviewRow).where(ImportPreviewRow.import_batch_id.in_(subquery))
    result = await session.execute(statement)
    return result.rowcount or 0


async def process_workspace_todo_reminders(
    session: AsyncSession, workspace: Workspace, window_end: datetime
) -> int:
    """Create a due-reminder Notification for each incomplete todo whose
    due_date falls within the look-ahead window and hasn't been reminded yet
    (spec-052). Push delivery then happens for free via NotificationService.notify's
    existing enqueue step. Returns the number of reminders created."""
    if workspace.id is None:
        return 0

    todo_repo = TodoRepository(session)
    todos = await todo_repo.get_due_for_reminder(workspace.id, window_end)
    if not todos:
        return 0

    notification_repo = NotificationRepository(session)
    notification_service = NotificationService(notification_repo)

    # Multiple due todos commonly share a user; batch-fetch every distinct
    # user's preference/subscription status in two queries total instead of
    # one (or two) per todo (N+1).
    distinct_user_ids = {todo.user_id for todo in todos}
    preference_cache = await notification_repo.get_preferences_for_users(
        workspace.id, distinct_user_ids, "todo_reminder"
    )
    users_needing_push = {
        user_id
        for user_id in distinct_user_ids
        if (pref := preference_cache.get(user_id)) and pref.channel_push
    }
    users_with_push = await notification_repo.users_with_active_push_subscription(
        workspace.id, users_needing_push
    )
    subscription_cache = {user_id: user_id in users_with_push for user_id in users_needing_push}

    reminded = 0
    for todo in todos:
        notification = await notification_service.notify(
            workspace_id=workspace.id,
            user_id=todo.user_id,
            category="todo_reminder",
            severity="info",
            title=f"Reminder: {todo.title}",
            body=todo.description or None,
            module="todo",
            entity_type="todo",
            entity_public_id=todo.public_id,
            preference=preference_cache.get(todo.user_id),
            has_push_subscription=subscription_cache.get(todo.user_id),
        )
        if notification is not None:
            todo.reminded_at = datetime.now(UTC)
            session.add(todo)
            reminded += 1
    if reminded:
        await session.flush()
    return reminded


async def process_workspace_medication_reminders(
    session: AsyncSession, workspace: Workspace, now: datetime, window_end: datetime
) -> int:
    """Create exactly one due-reminder Notification per dose slot for active
    medications with reminders_enabled (spec-069 §C) — clone of
    process_workspace_todo_reminders. Idempotent via
    Medication.last_reminded_slot (the reminded_at pattern, keyed to the
    slot datetime rather than a boolean)."""
    if workspace.id is None:
        return 0

    medication_repo = MedicationRepository(session)
    medications = await medication_repo.get_active_with_reminders(workspace.id)
    if not medications:
        return 0

    notification_repo = NotificationRepository(session)
    notification_service = NotificationService(notification_repo)

    # spec-092: interval_from_last_dose meds have a single history-derived next
    # due slot rather than a fixed grid — fetch their latest events once.
    event_repo = MedicationEventRepository(session)
    interval_ids = [med.id for med in medications if med.schedule_mode == "interval_from_last_dose"]
    latest_events = await event_repo.get_latest_events_for_medications(interval_ids)

    distinct_user_ids = {med.user_id for med in medications}
    preference_cache = await notification_repo.get_preferences_for_users(
        workspace.id, distinct_user_ids, "medication_reminder"
    )
    users_needing_push = {
        user_id
        for user_id in distinct_user_ids
        if (pref := preference_cache.get(user_id)) and pref.channel_push
    }
    users_with_push = await notification_repo.users_with_active_push_subscription(
        workspace.id, users_needing_push
    )
    subscription_cache = {user_id: user_id in users_with_push for user_id in users_needing_push}

    reminded = 0
    for med in medications:
        try:
            tz = ZoneInfo(med.timezone)
        except (TypeError, ValueError, ZoneInfoNotFoundError):
            tz = UTC
        if med.schedule_mode == "interval_from_last_dose":
            due = interval_next_due_date(med, latest_events.get(med.id), tz)
            window_slots = (
                [s for s in slot_datetimes_on(med, due) if now <= s <= window_end]
                if due is not None
                else []
            )
        else:
            window_slots = get_dose_slots_in_window(med, now, window_end)
        due_slots = sorted(
            slot
            for slot in window_slots
            if med.last_reminded_slot is None or slot > med.last_reminded_slot
        )
        for slot in due_slots:
            local_time = slot.astimezone(tz).strftime("%H:%M")
            body = f"{med.dose_text} — {local_time}" if med.dose_text else local_time
            notification = await notification_service.notify(
                workspace_id=workspace.id,
                user_id=med.user_id,
                category="medication_reminder",
                severity="info",
                title=med.name,
                body=body,
                module="health",
                entity_type="medication",
                entity_public_id=med.public_id,
                preference=preference_cache.get(med.user_id),
                has_push_subscription=subscription_cache.get(med.user_id),
            )
            if notification is not None:
                med.last_reminded_slot = slot
                session.add(med)
                reminded += 1
    if reminded:
        await session.flush()
    return reminded


async def deliver_pending_push_notifications(session: AsyncSession, limit: int = 100) -> dict:
    """Drain the pending push-delivery queue (spec-052): one Notification can
    fan out to every active subscription of its user; the single delivery
    row's status folds all per-subscription outcomes together (`sent` if any
    endpoint accepted, `failed` with detail if all failed). A 404/410 from a
    push service means that subscription no longer exists — deactivate it and
    continue, never fail the whole run over one dead endpoint."""
    notification_repo = NotificationRepository(session)
    subscription_repo = PushSubscriptionRepository(session)

    pending = await notification_repo.list_pending_push_deliveries(limit)
    recipient_pairs = {
        (notification.workspace_id, notification.user_id) for _, notification in pending
    }
    subscriptions_by_recipient = await subscription_repo.list_active_for_users(recipient_pairs)
    sent_count = 0
    failed_count = 0

    for delivery, notification in pending:
        try:
            subscriptions = subscriptions_by_recipient.get(
                (notification.workspace_id, notification.user_id), []
            )
            if not subscriptions:
                await notification_repo.mark_delivery(
                    delivery, "failed", "no active push subscriptions"
                )
                failed_count += 1
                continue

            payload = {
                "title": notification.title,
                "body": notification.body,
                "entity_type": notification.entity_type,
                "entity_public_id": str(notification.entity_public_id)
                if notification.entity_public_id
                else None,
            }

            any_success = False
            last_error: str | None = None
            for subscription in subscriptions:
                result = await asyncio.to_thread(
                    _wf_attr("send_web_push", send_web_push),
                    subscription.endpoint,
                    subscription.p256dh,
                    subscription.auth,
                    payload,
                )
                if result.success:
                    any_success = True
                    await subscription_repo.mark_success(subscription)
                else:
                    last_error = result.error_detail
                    await subscription_repo.mark_failure(subscription, deactivate=result.gone)

            if any_success:
                await notification_repo.mark_delivery(delivery, "sent")
                sent_count += 1
            else:
                await notification_repo.mark_delivery(delivery, "failed", last_error)
                failed_count += 1
        except Exception:
            logger.error(
                "push_delivery_row_failed",
                notification_id=notification.id,
                delivery_id=delivery.id,
                exc_info=True,
            )
            await notification_repo.mark_delivery(delivery, "failed", "internal error")
            failed_count += 1

    if pending:
        await session.flush()
    return {"sent": sent_count, "failed": failed_count}


async def deliver_pending_email_notifications(session: AsyncSession, limit: int = 100) -> dict:
    """Drain the pending email-delivery queue (spec-081), mirroring
    ``deliver_pending_push_notifications``. ``limit`` doubles as the
    defensive per-run cap on Resend free-tier volume (100/day) — the caller
    passes ``settings.EMAIL_DELIVERY_BATCH_CAP``, not the push default."""
    notification_repo = NotificationRepository(session)

    pending = await notification_repo.list_pending_email_deliveries(limit)
    sent_count = 0
    failed_count = 0
    skipped_count = 0

    if not pending:
        return {"sent": sent_count, "failed": failed_count, "skipped": skipped_count}

    # Batch-fetch all users in one IN query to avoid an N+1 per row.
    user_ids = {notification.user_id for _, notification in pending}
    users_res = await session.execute(select(User).where(User.id.in_(user_ids)))
    users_map = {u.id: u for u in users_res.scalars().all()}

    async with httpx.AsyncClient() as client:
        for delivery, notification in pending:
            try:
                user = users_map.get(notification.user_id)
                if not user:
                    await notification_repo.mark_delivery(delivery, "failed", "user not found")
                    await session.flush()  # persist per-row to avoid double-send on crash
                    failed_count += 1
                    continue

                escaped_title = html_lib.escape(notification.title)
                html_content = f"<p><strong>{escaped_title}</strong></p>"
                if notification.body:
                    escaped_body = html_lib.escape(notification.body)
                    html_content += f"<p>{escaped_body}</p>"

                result = await _wf_attr("send_email", send_email)(
                    user.email, notification.title, html_content, client=client
                )
                if result.skipped:
                    await notification_repo.mark_delivery(delivery, "skipped")
                    skipped_count += 1
                elif result.success:
                    await notification_repo.mark_delivery(delivery, "sent")
                    sent_count += 1
                else:
                    await notification_repo.mark_delivery(delivery, "failed", result.error_detail)
                    failed_count += 1
                await session.flush()  # persist per-row to avoid double-send on crash
            except Exception:
                logger.error(
                    "email_delivery_row_failed",
                    notification_id=notification.id,
                    delivery_id=delivery.id,
                    exc_info=True,
                )
                await notification_repo.mark_delivery(delivery, "failed", "internal error")
                await session.flush()  # persist per-row to avoid double-send on crash
                failed_count += 1

    return {"sent": sent_count, "failed": failed_count, "skipped": skipped_count}


# ---------------------------------------------------------------------------
# Job failure digest + health heartbeat (spec-088 Layer C)
# ---------------------------------------------------------------------------


async def collect_unnotified_job_failures(session: AsyncSession) -> list[JobFailure]:
    """job_failures rows the daily digest hasn't reported yet, oldest first."""
    result = await session.execute(
        select(JobFailure).where(JobFailure.notified_at.is_(None)).order_by(JobFailure.created_at)
    )
    return list(result.scalars().all())


async def mark_job_failures_notified(session: AsyncSession, failure_ids: list[int]) -> None:
    if not failure_ids:
        return
    await session.execute(
        update(JobFailure)
        .where(JobFailure.id.in_(failure_ids))
        .values(notified_at=datetime.now(UTC))
    )


def build_job_failure_digest_email(rows: list[JobFailure]) -> tuple[str, str]:
    """(subject, html) for the daily failure digest -- one email listing every
    row reported for the first time, never one email per failure."""
    subject = f"[Lifestack] {len(rows)} job failure(s) need attention"
    items = "".join(
        "<li><b>{job}</b> (workspace {workspace}) — {error_type}: {message} "
        "(attempts={attempts}, first failed {first_failed_at})</li>".format(
            job=html_lib.escape(row.job_name),
            workspace=row.workspace_id if row.workspace_id is not None else "global",
            error_type=html_lib.escape(row.error_type),
            message=html_lib.escape(row.error_message),
            attempts=row.attempts,
            first_failed_at=row.first_failed_at.isoformat(),
        )
        for row in rows
    )
    html = f"<p>{len(rows)} job failure(s) since the last digest:</p><ul>{items}</ul>"
    return subject, html


@dataclass
class JobHealthHeartbeatSummary:
    since: datetime
    total: int = 0
    resolved: int = 0
    open: int = 0
    by_job: dict[str, dict[str, int]] = field(default_factory=dict)


async def collect_job_health_heartbeat_summary(
    session: AsyncSession, since: datetime
) -> JobHealthHeartbeatSummary:
    """Rollup of job_failures created in [since, now) for the weekly heartbeat:
    total / resolved / still-open, broken out by job_name. Aggregated in the
    database via GROUP BY rather than loading every row into memory to count
    them."""
    stmt = (
        select(
            JobFailure.job_name,
            func.count(JobFailure.id).label("total"),
            func.count(JobFailure.id).filter(JobFailure.resolved_at.is_not(None)).label("resolved"),
        )
        .where(JobFailure.created_at >= since)
        .group_by(JobFailure.job_name)
    )
    summary = JobHealthHeartbeatSummary(since=since)
    for job_name, total, resolved in await session.execute(stmt):
        open_count = total - resolved
        summary.by_job[job_name] = {"total": total, "resolved": resolved, "open": open_count}
        summary.total += total
        summary.resolved += resolved
        summary.open += open_count
    return summary


JOB_FAILURE_RETENTION_DAYS = 90


async def purge_resolved_job_failures(session: AsyncSession) -> int:
    """Delete job_failures rows resolved more than 90 days ago (spec-088
    Retention). Keyed on resolved_at, not created_at, so a failure open for a
    long time before resolving still keeps its post-resolution history for at
    least 90 days. Open rows (resolved_at IS NULL) are never auto-purged."""
    cutoff = datetime.now(UTC) - timedelta(days=JOB_FAILURE_RETENTION_DAYS)
    result = await session.execute(
        delete(JobFailure)
        .where(JobFailure.resolved_at.is_not(None), JobFailure.resolved_at < cutoff)
        .returning(JobFailure.id)
    )
    return len(result.all())


def build_job_health_heartbeat_email(summary: JobHealthHeartbeatSummary) -> tuple[str, str]:
    """(subject, html) for the weekly heartbeat -- sent even at zero failures,
    since its absence (not its content) is the "monitoring itself is dead" signal."""
    subject = "[Lifestack] Weekly job health heartbeat"
    if summary.total == 0:
        body = "<p>No job failures in the last 7 days. Monitoring is alive.</p>"
    else:
        rows_html = "".join(
            "<li>{job}: {total} total, {resolved} auto-recovered, {open} still open</li>".format(
                job=html_lib.escape(job), **stats
            )
            for job, stats in summary.by_job.items()
        )
        body = (
            f"<p>{summary.total} job failure(s) in the last 7 days "
            f"({summary.resolved} auto-recovered, {summary.open} still open):</p>"
            f"<ul>{rows_html}</ul>"
        )
    html = (
        body + "<p>This is a periodic heartbeat: you get it whether or not there were "
        "failures, so its absence is itself the signal something's wrong "
        "(cron, email, or the app itself).</p>"
    )
    return subject, html
