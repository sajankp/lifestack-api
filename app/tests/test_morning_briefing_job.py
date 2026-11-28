"""Integration tests for morning_briefing_job (spec-067)."""

from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
import structlog.testing
from sqlalchemy import select

from app.application.jobs import MORNING_BRIEFING_LOCK_KEY, morning_briefing_job
from app.auth.models import User
from app.core.database import postgres
from app.notifications.models import Notification
from app.platform.models import Workspace, WorkspaceMembership
from app.todo.models import Todo


async def _seed_workspace(session, workspace_id: int, user_id: int, email: str, username: str):
    session.add(
        User(id=user_id, email=email, username=username, hashed_password="hashed_password_here")
    )
    session.add(Workspace(id=workspace_id, name=f"ws-{workspace_id}"))
    await session.flush()
    session.add(WorkspaceMembership(workspace_id=workspace_id, user_id=user_id, role="owner"))
    await session.flush()


@pytest.mark.asyncio
async def test_morning_briefing_job_writes_notification_when_not_all_clear(
    override_database_url,
):
    async with postgres.async_session_maker() as session, session.begin():
        await _seed_workspace(session, 601, 1, "briefing_job1@example.com", "briefing_job1")
        session.add(
            Todo(
                workspace_id=601,
                user_id=1,
                title="Overdue job todo",
                priority="high",
                due_date=datetime.now(UTC) - timedelta(days=1),
                completed=False,
            )
        )

    await morning_briefing_job(workspace_id=601)

    async with postgres.async_session_maker() as session:
        result = await session.execute(
            select(Notification).where(
                Notification.workspace_id == 601, Notification.category == "briefing"
            )
        )
        notifications = result.scalars().all()

    assert len(notifications) == 1
    assert notifications[0].severity == "critical"
    assert notifications[0].title == "Morning briefing"
    assert "Overdue job todo" in (notifications[0].body or "")


@pytest.mark.asyncio
async def test_morning_briefing_job_skips_all_clear_workspace(override_database_url):
    async with postgres.async_session_maker() as session, session.begin():
        await _seed_workspace(session, 602, 2, "briefing_job2@example.com", "briefing_job2")

    await morning_briefing_job(workspace_id=602)

    async with postgres.async_session_maker() as session:
        result = await session.execute(
            select(Notification).where(
                Notification.workspace_id == 602, Notification.category == "briefing"
            )
        )
        assert result.scalars().all() == []


@pytest.mark.asyncio
async def test_morning_briefing_job_skips_when_lock_held(
    override_database_url, test_database_engine
):
    """A second concurrent instance must skip, not double-write the
    briefing notification (same regression class as investment_closing_prices_job)."""
    async with postgres.async_session_maker() as session, session.begin():
        await _seed_workspace(session, 603, 3, "briefing_job3@example.com", "briefing_job3")
        session.add(
            Todo(
                workspace_id=603,
                user_id=3,
                title="Overdue lock test todo",
                priority="high",
                due_date=datetime.now(UTC) - timedelta(days=1),
                completed=False,
            )
        )

    other_connection = await test_database_engine.connect()
    try:
        lock_res = await other_connection.execute(
            sa.select(sa.func.pg_try_advisory_lock(MORNING_BRIEFING_LOCK_KEY))
        )
        assert lock_res.scalar() is True, (
            "setup: failed to acquire the lock on the other connection"
        )

        await morning_briefing_job(workspace_id=603)

        async with postgres.async_session_maker() as session:
            result = await session.execute(
                select(Notification).where(
                    Notification.workspace_id == 603, Notification.category == "briefing"
                )
            )
            assert result.scalars().all() == [], "job should have skipped while the lock was held"
    finally:
        await other_connection.execute(
            sa.select(sa.func.pg_advisory_unlock(MORNING_BRIEFING_LOCK_KEY))
        )
        await other_connection.commit()
        await other_connection.close()


@pytest.mark.asyncio
async def test_morning_briefing_job_skips_info_only_briefing_and_logs_why(
    override_database_url,
):
    """spec-115 §2.2: an info-only briefing writes no notification (so no push) but leaves a
    log line, so a quiet day can be told apart from a broken job."""
    async with postgres.async_session_maker() as session, session.begin():
        await _seed_workspace(session, 604, 4, "briefing_job4@example.com", "briefing_job4")
        session.add(
            Notification(
                workspace_id=604,
                user_id=4,
                category="insight",
                severity="info",
                title="Spending is up this week",
                module="application",
            )
        )

    with structlog.testing.capture_logs() as logs:
        await morning_briefing_job(workspace_id=604)

    async with postgres.async_session_maker() as session:
        result = await session.execute(
            select(Notification).where(
                Notification.workspace_id == 604, Notification.category == "briefing"
            )
        )
        assert result.scalars().all() == []
    skipped = [log for log in logs if log["event"] == "morning_briefing_skipped_nothing_actionable"]
    assert len(skipped) == 1
    assert skipped[0]["workspace_id"] == 604
    assert skipped[0]["log_level"] == "info"


@pytest.mark.asyncio
async def test_morning_briefing_job_body_has_only_actionable_lines(override_database_url):
    async with postgres.async_session_maker() as session, session.begin():
        await _seed_workspace(session, 605, 5, "briefing_job5@example.com", "briefing_job5")
        session.add(
            Todo(
                workspace_id=605,
                user_id=5,
                title="Overdue body todo",
                priority="high",
                due_date=datetime.now(UTC) - timedelta(days=1),
                completed=False,
            )
        )
        session.add(
            Notification(
                workspace_id=605,
                user_id=5,
                category="insight",
                severity="critical",  # sorts ahead of the todo, but is not actionable
                title="Spending is up this week",
                module="application",
            )
        )

    await morning_briefing_job(workspace_id=605)

    async with postgres.async_session_maker() as session:
        result = await session.execute(
            select(Notification).where(
                Notification.workspace_id == 605, Notification.category == "briefing"
            )
        )
        (briefing,) = result.scalars().all()
    assert "Overdue body todo" in (briefing.body or "")
    assert "Spending is up" not in (briefing.body or "")
