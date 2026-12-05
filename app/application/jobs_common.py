import asyncio
import sys
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

import structlog
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.models import User
from app.config import settings
from app.core.constants import (
    ADVISORY_LOCK_BUDGET_GUARDRAILS,
)
from app.core.database import postgres
from app.core.job_failures import record_job_failure, resolve_job_failures
from app.core.retry import TRANSIENT_JOB_EXCEPTIONS, RetryPolicy, retry_async
from app.observability.posthog_client import capture_exception
from app.observability.scheduler_metrics import (
    track_job,
)
from app.platform.models import Workspace, WorkspaceMembership

logger = structlog.get_logger(__name__)


def _job_attr(name: str, default):
    facade = sys.modules.get("app.application.jobs")
    return getattr(facade, name, default) if facade is not None else default


# Advisory lock key — see app.core.constants for the full registry
BUDGET_GUARDRAILS_LOCK_KEY = ADVISORY_LOCK_BUDGET_GUARDRAILS

# Maximum seconds allowed for a single workspace evaluation before it is
# abandoned. Prevents a stuck workspace from blocking scheduler shutdown.
WORKSPACE_EVALUATION_TIMEOUT_SECONDS = 300.0


def _default_retry_policy() -> RetryPolicy:
    """Retry policy for the three opted-in, idempotent jobs (spec-088). Built
    fresh per call so a settings override (e.g. in tests) is picked up."""
    return RetryPolicy(
        attempts=settings.JOB_RETRY_MAX_ATTEMPTS,
        base_delay_seconds=settings.JOB_RETRY_BASE_DELAY_SECONDS,
        transient_exceptions=TRANSIENT_JOB_EXCEPTIONS,
    )


async def run_workspace_job(
    *,
    job_name: str,
    lock_key: int,
    process_workspace: Callable[[AsyncSession, Workspace], Awaitable[None]],
    timeout_seconds: float = WORKSPACE_EVALUATION_TIMEOUT_SECONDS,
    workspace_id: int | None = None,
    retry: RetryPolicy | None = None,
    record_failures: bool = False,
) -> None:
    """Run ``process_workspace`` for each active workspace under an advisory
    lock, isolating failures per workspace.

    Holds exactly ONE pooled connection for the whole run: a *session-level*
    advisory lock (``pg_try_advisory_lock``) is taken on the same session that
    does the per-workspace work, and each workspace runs in its own
    timeout-bounded transaction on that session (session-level locks survive
    ``COMMIT``, unlike ``pg_try_advisory_xact_lock``). The previous shape —
    an outer lock-holder session kept open while a second per-workspace
    session was checked out inside the loop — could deadlock a constrained
    pool under concurrent job runs (see PR #104 review): lock-holder
    connections exhaust the pool, then every inner checkout waits on a
    connection no blocked outer holder will release.

    One workspace's failure is rolled back, logged, and skipped; others
    continue. A workspace *timeout* cancels a query mid-flight, which may
    invalidate the shared connection — remaining workspaces then fail fast
    and the server releases the advisory lock on disconnect, so the next
    scheduled run recovers. Log event names (``{job_name}_start``,
    ``_skipped_lock_held``, ``_workspace_not_found_or_inactive``,
    ``_workspace_success``, ``_workspace_timeout``, ``_workspace_failed``,
    ``_completed``) match what the jobs logged before extraction — do not
    rename them without checking ``test_scheduler.py`` and any log-based
    alerting.

    ``retry`` / ``record_failures`` (spec-088, both default off = today's
    behavior): when ``retry`` is set, each attempt at a workspace's unit of
    work is its own ``session.begin()`` (reusing this same session/connection
    — no new session is ever opened, preserving the single-connection
    invariant above) so a failed attempt rolls back cleanly before the next.
    When ``record_failures`` is True, an exhausted/deterministic failure is
    written to the ``job_failures`` ledger, and a later success auto-resolves
    that workspace's open rows.
    """
    start_time = datetime.now(UTC)
    _job_attr("logger", logger).info(f"{job_name}_start", job_name=job_name)

    # Track job-level metrics
    async with track_job(job_name), postgres.async_session_maker() as session:
        lock_res = await session.execute(select(func.pg_try_advisory_lock(lock_key)))
        has_lock = lock_res.scalar()
        if not has_lock:
            await session.rollback()
            _job_attr("logger", logger).info(f"{job_name}_skipped_lock_held", job_name=job_name)
            return

        try:
            # Fetch plain ids, not ORM objects: a later per-workspace rollback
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
                    f"{job_name}_workspace_not_found_or_inactive",
                    workspace_id=workspace_id,
                )
            # End the read transaction; the session-level advisory lock survives.
            await session.commit()

            for ws_id in workspace_ids:
                ws_start = datetime.now(UTC)

                async def _attempt(ws_id: int = ws_id) -> None:
                    async with session.begin():
                        workspace = await session.get(Workspace, ws_id)
                        if workspace is None or not workspace.is_active:
                            return
                        # Track workspace-level metrics
                        async with track_job(job_name, workspace_id=ws_id):
                            await asyncio.wait_for(
                                process_workspace(session, workspace),
                                timeout=timeout_seconds,
                            )

                try:
                    if retry is not None:
                        await retry_async(
                            _attempt,
                            attempts=retry.attempts,
                            base_delay_seconds=retry.base_delay_seconds,
                            transient_exceptions=retry.transient_exceptions,
                        )
                    else:
                        await _attempt()

                    duration_ms = (datetime.now(UTC) - ws_start).total_seconds() * 1000
                    _job_attr("logger", logger).info(
                        f"{job_name}_workspace_success",
                        job_name=job_name,
                        workspace_id=ws_id,
                        duration_ms=duration_ms,
                        status="success",
                    )
                    if record_failures:
                        await resolve_job_failures(session, job_name=job_name, workspace_id=ws_id)
                except TimeoutError as exc:
                    duration_ms = (datetime.now(UTC) - ws_start).total_seconds() * 1000
                    _job_attr("logger", logger).error(
                        f"{job_name}_workspace_timeout",
                        job_name=job_name,
                        workspace_id=ws_id,
                        duration_ms=duration_ms,
                        status="timeout",
                    )
                    if record_failures:
                        attempts_used = retry.attempts if retry is not None else 1
                        await record_job_failure(
                            session,
                            job_name=job_name,
                            workspace_id=ws_id,
                            exc=exc,
                            attempts=attempts_used,
                            first_failed_at=ws_start,
                        )
                except Exception as exc:
                    duration_ms = (datetime.now(UTC) - ws_start).total_seconds() * 1000
                    _job_attr("logger", logger).error(
                        f"{job_name}_workspace_failed",
                        job_name=job_name,
                        workspace_id=ws_id,
                        duration_ms=duration_ms,
                        status="failed",
                        exc_info=True,
                    )
                    capture_exception(exc, job_name=job_name)
                    if record_failures:
                        attempts_used = (
                            retry.attempts
                            if retry is not None and isinstance(exc, retry.transient_exceptions)
                            else 1
                        )
                        await record_job_failure(
                            session,
                            job_name=job_name,
                            workspace_id=ws_id,
                            exc=exc,
                            attempts=attempts_used,
                            first_failed_at=ws_start,
                        )

            total_ms = (datetime.now(UTC) - start_time).total_seconds() * 1000
            _job_attr("logger", logger).info(
                f"{job_name}_completed",
                job_name=job_name,
                duration_ms=total_ms,
                workspace_count=len(workspace_ids),
            )
        finally:
            await _release_session_advisory_lock(session, lock_key, job_name)


async def _release_session_advisory_lock(
    session: AsyncSession, lock_key: int, job_name: str
) -> None:
    """Release a session-level advisory lock, tolerating a dead connection.

    If a cancelled query invalidated the connection, the unlock fails here but
    Postgres already released the lock server-side when the connection dropped.
    """
    try:
        await session.execute(select(func.pg_advisory_unlock(lock_key)))
        await session.commit()
    except Exception:
        _job_attr("logger", logger).warning(
            f"{job_name}_lock_release_failed", job_name=job_name, exc_info=True
        )


# Advisory lock key — see app.core.constants for the full registry


async def _resolve_owner_workspace_and_user(session: AsyncSession) -> tuple[int, int] | None:
    """Resolve the owner's (workspace_id, user_id) for the in-app failure
    notification from ``OWNER_ALERT_EMAIL`` -- the User row matching that
    address, then their earliest-joined active workspace membership. This
    setting already names the owner unambiguously wherever alerting is
    configured, so there's no need to guess via "first active workspace";
    unset/unmatched ⇒ no owner to notify (email and in-app both skipped)."""
    if not settings.OWNER_ALERT_EMAIL:
        return None

    stmt = (
        select(WorkspaceMembership.workspace_id, WorkspaceMembership.user_id)
        .join(User, User.id == WorkspaceMembership.user_id)
        .join(Workspace, Workspace.id == WorkspaceMembership.workspace_id)
        .where(User.email == settings.OWNER_ALERT_EMAIL, Workspace.is_active)
        .order_by(WorkspaceMembership.created_at.asc())
        .limit(1)
    )
    row = (await session.execute(stmt)).first()
    if row is None:
        return None
    return row.workspace_id, row.user_id
