import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select

from app.application.jobs import weekly_summary_job
from app.auth.repository import UserRepository
from app.core.audit import AuditLog
from app.core.database import postgres
from app.finance.models import Account, AccountType, NetWorthSnapshot
from app.health.measurements.models import HealthMeasurement
from app.health.measurements.service import MeasurementService
from app.health.models import Medication, MedicationEvent
from app.investing.models import Dividend, PortfolioSnapshot
from app.notifications.models import Notification
from app.notifications.repository import NotificationRepository
from app.notifications.service import NotificationService
from app.platform.repository import WorkspaceRepository
from app.spending.models import SpendingBudget, SpendingCategory, SpendingTransaction
from app.summaries.repository import WeeklySummaryRepository
from app.summaries.service import WeeklySummaryService
from app.tests.integration.test_spending import _register_and_login
from app.todo.models import Todo


@pytest.mark.asyncio
async def test_weekly_summary_service_endpoints_and_job(client: AsyncClient):
    # Register and log in user
    creds = await _register_and_login(client, "sumtest")
    cookies = creds["cookies"]

    async_session_maker = postgres.get_session_maker(postgres.engine)
    async with async_session_maker() as session:
        user_repo = UserRepository(session)
        user = await user_repo.get_by_username(creds["username"])
        assert user is not None
        user_id = user.id

        workspace_repo = WorkspaceRepository(session)
        workspaces = await workspace_repo.list_user_workspaces(user_id)
        workspace_id = workspaces[0].id

        # Instantiate repositories & service
        summary_repo = WeeklySummaryRepository(session)
        notification_repo = NotificationRepository(session)
        notification_service = NotificationService(notification_repo)
        service = WeeklySummaryService(summary_repo, session, notification_service)

        # 1. Test generate_for_workspace_week directly
        # Let's generate for today's week
        today = date.today()
        week_start = today - timedelta(days=today.weekday())
        start_dt = datetime.combine(week_start, datetime.min.time(), tzinfo=UTC)
        end_dt = start_dt + timedelta(days=7)

        session.add_all([
            PortfolioSnapshot(
                workspace_id=workspace_id,
                snapshot_date=week_start - timedelta(days=1),
                total_value="1050.00",
                total_cost="800.00",
                holdings_value="1000.00",
                cash_value="50.00",
                currency_code="INR",
            ),
            PortfolioSnapshot(
                workspace_id=workspace_id,
                snapshot_date=week_start + timedelta(days=6),
                total_value="1280.00",
                total_cost="800.00",
                holdings_value="1200.00",
                cash_value="80.00",
                currency_code="INR",
            ),
            # Add test Todo records to verify historical reconstruction logic
            Todo(
                workspace_id=workspace_id,
                user_id=user_id,
                title="Todo 1",
                completed=True,
                created_at=start_dt - timedelta(days=5),
                updated_at=start_dt - timedelta(days=2),
                due_date=start_dt - timedelta(days=3),
            ),
            Todo(
                workspace_id=workspace_id,
                user_id=user_id,
                title="Todo 2",
                completed=True,
                created_at=start_dt - timedelta(days=2),
                updated_at=start_dt + timedelta(days=2),
                due_date=start_dt - timedelta(days=1),
            ),
            Todo(
                workspace_id=workspace_id,
                user_id=user_id,
                title="Todo 3",
                completed=False,
                created_at=start_dt - timedelta(days=3),
                updated_at=start_dt - timedelta(days=3),
                due_date=start_dt + timedelta(days=2),
            ),
            Todo(
                workspace_id=workspace_id,
                user_id=user_id,
                title="Todo 4",
                completed=True,
                created_at=start_dt + timedelta(days=1),
                updated_at=end_dt + timedelta(days=1),
                due_date=start_dt + timedelta(days=3),
            ),
            Todo(
                workspace_id=workspace_id,
                user_id=user_id,
                title="Todo 5",
                completed=True,
                created_at=start_dt + timedelta(days=2),
                updated_at=start_dt + timedelta(days=4),
                due_date=start_dt + timedelta(days=3),
            ),
        ])
        await session.flush()

        summary = await service.generate_for_workspace_week(workspace_id, user_id, week_start)
        assert summary is not None
        assert summary.workspace_id == workspace_id
        assert summary.week_start == week_start
        assert summary.investing_summary == {
            "status": "complete",
            "portfolio_value_start": "1000.00",
            "portfolio_value_end": "1200.00",
            "cash_start": "50.00",
            "cash_end": "80.00",
            "week_change": "200.00",
            "week_change_pct": "20.00",
            "currency": "INR",
            "start_snapshot_date": (week_start - timedelta(days=1)).isoformat(),
            "end_snapshot_date": (week_start + timedelta(days=6)).isoformat(),
        }
        assert summary.todo_summary["tasks_created"] == 2
        assert summary.todo_summary["tasks_completed"] == 2
        assert summary.todo_summary["tasks_overdue"] == 2
        assert summary.todo_summary["open_count_start"] == 2
        assert summary.todo_summary["open_count_end"] == 2
        assert summary.todo_summary["completion_rate_pct"] == "100.0"
        assert summary.spending_summary["status"] == "complete"
        assert summary.spending_summary["has_multiple_currencies"] is False
        summary_public_id = summary.public_id

        end_snapshot = (
            await session.execute(
                select(PortfolioSnapshot).where(
                    PortfolioSnapshot.workspace_id == workspace_id,
                    PortfolioSnapshot.snapshot_date == week_start + timedelta(days=6),
                )
            )
        ).scalar_one()
        end_snapshot.holdings_value = Decimal("1250.00")
        end_snapshot.total_value = Decimal("1330.00")
        regenerated = await service.generate_for_workspace_week(workspace_id, user_id, week_start)
        assert regenerated.public_id == summary_public_id
        assert regenerated.investing_summary["portfolio_value_end"] == "1250.00"
        await session.commit()

    # 2. Test list weekly summaries endpoint
    list_resp = await client.get("/v1/summaries/weekly", cookies=cookies)
    assert list_resp.status_code == 200
    items = list_resp.json()["items"]
    assert len(items) == 1
    assert items[0]["week_start"] == week_start.isoformat()
    summary_id = items[0]["public_id"]

    # 3. Test get weekly summary by public ID endpoint
    detail_resp = await client.get(f"/v1/summaries/weekly/{summary_id}", cookies=cookies)
    assert detail_resp.status_code == 200
    assert detail_resp.json()["public_id"] == summary_id

    # 4. Test get latest weekly summary endpoint
    latest_resp = await client.get("/v1/summaries/weekly/latest", cookies=cookies)
    assert latest_resp.status_code == 200
    assert latest_resp.json()["public_id"] == summary_id

    # 5. Test weekly_summary_job background scheduler task execution
    # Let's invoke weekly_summary_job which will trigger generation for last week
    await weekly_summary_job()

    # Let's verify that another summary was generated for the previous week
    # Calculate last week's Monday
    today = date.today()
    days_since_monday = today.weekday()
    last_monday = today - timedelta(days=days_since_monday + 7)

    list_resp = await client.get("/v1/summaries/weekly", cookies=cookies)
    assert list_resp.status_code == 200
    items = list_resp.json()["items"]
    # We expect 2 summaries now (one created manually, one from weekly_summary_job)
    assert len(items) == 2

    # Confirm last_monday summary exists in items
    week_starts = [item["week_start"] for item in items]
    assert last_monday.isoformat() in week_starts


@pytest.mark.asyncio
async def test_weekly_summary_computes_budget_breached_for_categorized_spend(
    client: AsyncClient,
):
    creds = await _register_and_login(client, "sumbudget")

    async_session_maker = postgres.get_session_maker(postgres.engine)
    async with async_session_maker() as session:
        user_repo = UserRepository(session)
        user = await user_repo.get_by_username(creds["username"])
        assert user is not None
        user_id = user.id

        workspace_repo = WorkspaceRepository(session)
        workspaces = await workspace_repo.list_user_workspaces(user_id)
        workspace_id = workspaces[0].id

        category = (
            (
                await session.execute(
                    select(SpendingCategory).where(SpendingCategory.workspace_id == workspace_id)
                )
            )
            .scalars()
            .first()
        )

        today = date.today()
        week_start = today - timedelta(days=today.weekday())
        start_dt = datetime.combine(week_start, datetime.min.time(), tzinfo=UTC)

        account = Account(
            workspace_id=workspace_id,
            name="Test Wallet",
            account_type=AccountType.wallet,
            default_currency_code="INR",
        )
        session.add(account)
        await session.flush()

        session.add(
            SpendingBudget(
                workspace_id=workspace_id,
                category_id=category.id,
                amount=Decimal("50.00"),
                start_month=week_start.replace(day=1),
            )
        )
        session.add(
            SpendingTransaction(
                workspace_id=workspace_id,
                user_id=user_id,
                account_id=account.id,
                category_id=category.id,
                amount=Decimal("75.00"),
                type="expense",
                # Last day of the week: budget fields are month-to-date as of the week end, so
                # the spend must sit in the week end's month even when the week straddles two.
                occurred_at=start_dt + timedelta(days=6, hours=1),
            )
        )
        await session.flush()

        summary_repo = WeeklySummaryRepository(session)
        notification_repo = NotificationRepository(session)
        notification_service = NotificationService(notification_repo)
        service = WeeklySummaryService(summary_repo, session, notification_service)

        summary = await service.generate_for_workspace_week(workspace_id, user_id, week_start)
        await session.commit()

    assert summary.spending_summary["status"] == "complete"
    assert summary.spending_summary["budgets_breached"] == 1
    assert summary.spending_summary["budget_utilization_pct"] == "150.0"
    assert summary.spending_summary["top_categories"][0]["amount"] == "75.00"


async def _seed_budget_week(
    client: AsyncClient,
    username: str,
    *,
    budget: str,
    week_start: date,
    spend: list[tuple[date, str, bool]],
):
    """Generate the weekly summary for ``week_start`` over a $-budgeted category.

    ``spend`` is (day, amount, budgeted_category). Unbudgeted spend goes to a second category.
    """
    creds = await _register_and_login(client, username)
    async_session_maker = postgres.get_session_maker(postgres.engine)
    async with async_session_maker() as session:
        user = await UserRepository(session).get_by_username(creds["username"])
        assert user is not None
        workspaces = await WorkspaceRepository(session).list_user_workspaces(user.id)
        workspace_id = workspaces[0].id
        categories = (
            (
                await session.execute(
                    select(SpendingCategory)
                    .where(SpendingCategory.workspace_id == workspace_id)
                    .order_by(SpendingCategory.id)
                )
            )
            .scalars()
            .all()
        )
        budgeted, unbudgeted = categories[0], categories[1]
        account = Account(
            workspace_id=workspace_id,
            name="Test Wallet",
            account_type=AccountType.wallet,
            default_currency_code="INR",
        )
        session.add(account)
        await session.flush()
        session.add(
            SpendingBudget(
                workspace_id=workspace_id,
                category_id=budgeted.id,
                amount=Decimal(budget),
                start_month=week_start.replace(day=1),
            )
        )
        for day, amount, is_budgeted in spend:
            session.add(
                SpendingTransaction(
                    workspace_id=workspace_id,
                    user_id=user.id,
                    account_id=account.id,
                    category_id=(budgeted if is_budgeted else unbudgeted).id,
                    amount=Decimal(amount),
                    type="expense",
                    occurred_at=datetime.combine(day, datetime.min.time(), tzinfo=UTC)
                    + timedelta(hours=12),
                )
            )
        await session.flush()
        service = WeeklySummaryService(
            WeeklySummaryRepository(session),
            session,
            NotificationService(NotificationRepository(session)),
        )
        summary = await service.generate_for_workspace_week(workspace_id, user.id, week_start)
        await session.commit()
    return summary


@pytest.mark.asyncio
async def test_weekly_summary_week_spend_below_monthly_budget_is_not_breached(
    client: AsyncClient,
):
    # Mon 15 Jun 2026: $300 spent in the week against a $1,000 *monthly* budget.
    summary = await _seed_budget_week(
        client,
        "sumbudgetweek",
        budget="1000.00",
        week_start=date(2026, 6, 15),
        spend=[(date(2026, 6, 16), "300.00", True)],
    )
    spending = summary.spending_summary
    assert spending["budgets_breached"] == 0
    assert spending["budget_utilization_pct"] == "30.0"
    assert spending["budget_basis"] == "month_to_date"
    assert spending["uncovered_expense"] == "0.00"


@pytest.mark.asyncio
async def test_weekly_summary_budget_fields_are_month_to_date(client: AsyncClient):
    # $900 earlier in June + $300 this week + $50 outside any budget.
    summary = await _seed_budget_week(
        client,
        "sumbudgetmtd",
        budget="1000.00",
        week_start=date(2026, 6, 15),
        spend=[
            (date(2026, 6, 2), "900.00", True),
            (date(2026, 6, 16), "300.00", True),
            (date(2026, 6, 17), "50.00", False),
        ],
    )
    spending = summary.spending_summary
    assert spending["budget_utilization_pct"] == "120.0"  # (900 + 300) / 1000, not 350 / 1000
    assert spending["budgets_breached"] == 1
    assert spending["uncovered_expense"] == "50.00"
    # The week's own figures are still the week's.
    assert spending["total_expense"] == "350.00"


@pytest.mark.asyncio
async def test_weekly_summary_health_summary_omitted_without_health_data(client: AsyncClient):
    creds = await _register_and_login(client, "sumhealthnone")

    async_session_maker = postgres.get_session_maker(postgres.engine)
    async with async_session_maker() as session:
        user_repo = UserRepository(session)
        user = await user_repo.get_by_username(creds["username"])
        user_id = user.id
        workspace_repo = WorkspaceRepository(session)
        workspace_id = (await workspace_repo.list_user_workspaces(user_id))[0].id

        today = date.today()
        week_start = today - timedelta(days=today.weekday())

        summary_repo = WeeklySummaryRepository(session)
        notification_repo = NotificationRepository(session)
        notification_service = NotificationService(notification_repo)
        service = WeeklySummaryService(summary_repo, session, notification_service)

        summary = await service.generate_for_workspace_week(workspace_id, user_id, week_start)
        await session.commit()

    assert summary.health_summary is None


@pytest.mark.asyncio
async def test_weekly_summary_computes_health_summary(client: AsyncClient):
    creds = await _register_and_login(client, "sumhealthdata")

    async_session_maker = postgres.get_session_maker(postgres.engine)
    async with async_session_maker() as session:
        user_repo = UserRepository(session)
        user = await user_repo.get_by_username(creds["username"])
        user_id = user.id
        workspace_repo = WorkspaceRepository(session)
        workspace_id = (await workspace_repo.list_user_workspaces(user_id))[0].id

        today = date.today()
        week_start = today - timedelta(days=today.weekday())
        start_dt = datetime.combine(week_start, datetime.min.time(), tzinfo=UTC)

        med = Medication(
            workspace_id=workspace_id,
            user_id=user_id,
            name="Metformin",
            frequency="daily",
            interval=1,
            anchor_date=week_start,
            timezone="UTC",
            times=["09:00"],
            is_active=True,
        )
        session.add(med)
        await session.flush()

        # Log one dose taken (day 0) — the rest of the week's slots are
        # unlogged and count as "missed" (past, no event).
        session.add(
            MedicationEvent(
                workspace_id=workspace_id,
                user_id=user_id,
                medication_id=med.id,
                scheduled_for=start_dt.replace(hour=9),
                status="taken",
            )
        )
        weight_metric = await MeasurementService.from_session(session).ensure_builtin_metrics(
            workspace_id
        )
        session.add_all([
            HealthMeasurement(
                workspace_id=workspace_id,
                user_id=user_id,
                metric_id=weight_metric.id,
                measured_on=at.date(),
                measured_at=at,
                value_num=Decimal(kg),
                unit="kg",
                source_type="manual",
            )
            for at, kg in ((start_dt, "80.0"), (start_dt + timedelta(days=2), "79.5"))
        ])
        await session.flush()

        summary_repo = WeeklySummaryRepository(session)
        notification_repo = NotificationRepository(session)
        notification_service = NotificationService(notification_repo)
        service = WeeklySummaryService(summary_repo, session, notification_service)

        summary = await service.generate_for_workspace_week(workspace_id, user_id, week_start)
        await session.commit()

    assert summary.health_summary is not None
    assert summary.health_summary["doses_scheduled"] == 7
    assert summary.health_summary["doses_taken"] == 1
    assert summary.health_summary["weight_entries_logged"] == 2
    assert summary.health_summary["weight_delta_kg"] == "-0.50"


@pytest.mark.asyncio
async def test_weekly_summary_health_summary_interval_mode_counts_by_intake(client: AsyncClient):
    """spec-092: an interval_from_last_dose med must NOT be counted on the fixed
    grid. Taken Monday (every 2 days) → the only scheduled doses that week are
    Monday (taken) and the re-anchored Wednesday due slot, i.e. 2 — not the 4
    the fixed anchor grid (Mon/Wed/Fri/Sun) would wrongly produce."""
    creds = await _register_and_login(client, "sumhealthinterval")

    async_session_maker = postgres.get_session_maker(postgres.engine)
    async with async_session_maker() as session:
        user_repo = UserRepository(session)
        user = await user_repo.get_by_username(creds["username"])
        user_id = user.id
        workspace_repo = WorkspaceRepository(session)
        workspace_id = (await workspace_repo.list_user_workspaces(user_id))[0].id

        today = date.today()
        week_start = today - timedelta(days=today.weekday())
        start_dt = datetime.combine(week_start, datetime.min.time(), tzinfo=UTC)

        med = Medication(
            workspace_id=workspace_id,
            user_id=user_id,
            name="Interval Med",
            frequency="daily",
            interval=2,
            schedule_mode="interval_from_last_dose",
            anchor_date=week_start,
            timezone="UTC",
            times=["09:00"],
            is_active=True,
        )
        session.add(med)
        await session.flush()

        # Taken Monday → next due re-anchors to Wednesday (Monday + 2 days).
        session.add(
            MedicationEvent(
                workspace_id=workspace_id,
                user_id=user_id,
                medication_id=med.id,
                scheduled_for=start_dt.replace(hour=9),
                status="taken",
                taken_at=start_dt.replace(hour=9),
            )
        )
        await session.flush()

        summary_repo = WeeklySummaryRepository(session)
        notification_repo = NotificationRepository(session)
        notification_service = NotificationService(notification_repo)
        service = WeeklySummaryService(summary_repo, session, notification_service)

        summary = await service.generate_for_workspace_week(workspace_id, user_id, week_start)
        await session.commit()

    assert summary.health_summary is not None
    assert summary.health_summary["doses_scheduled"] == 2  # Mon taken + Wed due, NOT 4
    assert summary.health_summary["doses_taken"] == 1
    assert summary.health_summary["doses_missed"] == 1  # the Wednesday slot


@pytest.mark.asyncio
async def test_mark_weekly_summary_read(client: AsyncClient):
    """spec-080: POST /read stamps read_at (idempotently), is workspace-scoped,
    and the response carries read_at."""
    creds = await _register_and_login(client, "sumread")
    cookies = creds["cookies"]

    async_session_maker = postgres.get_session_maker(postgres.engine)
    async with async_session_maker() as session:
        user_repo = UserRepository(session)
        user = await user_repo.get_by_username(creds["username"])
        workspace_repo = WorkspaceRepository(session)
        workspace_id = (await workspace_repo.list_user_workspaces(user.id))[0].id

        summary_repo = WeeklySummaryRepository(session)
        notification_service = NotificationService(NotificationRepository(session))
        service = WeeklySummaryService(summary_repo, session, notification_service)
        today = date.today()
        week_start = today - timedelta(days=today.weekday())
        summary = await service.generate_for_workspace_week(workspace_id, user.id, week_start)
        summary_id = str(summary.public_id)
        await session.commit()

    # Fresh summary starts unread.
    detail = await client.get(f"/v1/summaries/weekly/{summary_id}", cookies=cookies)
    assert detail.status_code == 200
    assert detail.json()["read_at"] is None

    # First read stamps read_at and returns it.
    resp = await client.post(f"/v1/summaries/weekly/{summary_id}/read", cookies=cookies)
    assert resp.status_code == 200, resp.text
    first_read_at = resp.json()["read_at"]
    assert first_read_at is not None

    # Idempotent: a second read does not move the timestamp.
    resp2 = await client.post(f"/v1/summaries/weekly/{summary_id}/read", cookies=cookies)
    assert resp2.status_code == 200
    assert resp2.json()["read_at"] == first_read_at

    # Unknown id is a 404, not a silent success.
    missing = await client.post(f"/v1/summaries/weekly/{uuid.uuid4()}/read", cookies=cookies)
    assert missing.status_code == 404


@pytest.mark.asyncio
async def test_weekly_summary_computes_dividend_summary(client: AsyncClient):
    """spec-076: dividend/interest income received in the period."""
    creds = await _register_and_login(client, "sumdividend")

    async_session_maker = postgres.get_session_maker(postgres.engine)
    async with async_session_maker() as session:
        user_repo = UserRepository(session)
        user = await user_repo.get_by_username(creds["username"])
        user_id = user.id
        workspace_repo = WorkspaceRepository(session)
        workspace_id = (await workspace_repo.list_user_workspaces(user_id))[0].id

        today = date.today()
        week_start = today - timedelta(days=today.weekday())

        account = Account(
            workspace_id=workspace_id,
            name="Broker",
            account_type=AccountType.brokerage,
            default_currency_code="USD",
        )
        session.add(account)
        await session.flush()

        session.add_all([
            Dividend(
                workspace_id=workspace_id,
                user_id=user_id,
                account_id=account.id,
                symbol="NVDA",
                income_type="dividend",
                gross_amount=Decimal("100.00"),
                tax_withheld=Decimal("10.00"),
                net_amount=Decimal("90.00"),
                currency="USD",
                pay_date=week_start + timedelta(days=1),
            ),
            Dividend(
                workspace_id=workspace_id,
                user_id=user_id,
                account_id=account.id,
                symbol=None,
                income_type="interest",
                gross_amount=Decimal("20.00"),
                tax_withheld=Decimal("0"),
                net_amount=Decimal("20.00"),
                currency="USD",
                pay_date=week_start + timedelta(days=2),
            ),
        ])
        await session.flush()

        summary_repo = WeeklySummaryRepository(session)
        notification_service = NotificationService(NotificationRepository(session))
        service = WeeklySummaryService(summary_repo, session, notification_service)
        summary = await service.generate_for_workspace_week(workspace_id, user_id, week_start)
        await session.commit()

    assert summary.dividend_summary["status"] == "complete"
    assert summary.dividend_summary["count"] == 2
    assert summary.dividend_summary["total_net"] == "110.00"
    assert summary.dividend_summary["currency"] == "USD"
    by_symbol = {row["symbol"]: row["net_amount"] for row in summary.dividend_summary["by_symbol"]}
    assert by_symbol == {"NVDA": "90.00", "Interest": "20.00"}
    assert any(f["type"] == "dividend_income" for f in summary.highlights["flags"])


@pytest.mark.asyncio
async def test_weekly_summary_computes_net_worth_summary(client: AsyncClient):
    """spec-076: net-worth change with as-of provenance (spec-065 snapshots)."""
    creds = await _register_and_login(client, "sumnetworth")

    async_session_maker = postgres.get_session_maker(postgres.engine)
    async with async_session_maker() as session:
        user_repo = UserRepository(session)
        user = await user_repo.get_by_username(creds["username"])
        user_id = user.id
        workspace_repo = WorkspaceRepository(session)
        workspace_id = (await workspace_repo.list_user_workspaces(user_id))[0].id

        today = date.today()
        week_start = today - timedelta(days=today.weekday())

        session.add_all([
            NetWorthSnapshot(
                workspace_id=workspace_id,
                snapshot_date=week_start - timedelta(days=1),
                reporting_currency="USD",
                total_net_worth=Decimal("1000.00"),
                source="user_provided",
            ),
            NetWorthSnapshot(
                workspace_id=workspace_id,
                snapshot_date=week_start + timedelta(days=6),
                reporting_currency="USD",
                total_net_worth=Decimal("1100.00"),
                source="user_provided",
            ),
        ])
        await session.flush()

        summary_repo = WeeklySummaryRepository(session)
        notification_service = NotificationService(NotificationRepository(session))
        service = WeeklySummaryService(summary_repo, session, notification_service)
        summary = await service.generate_for_workspace_week(workspace_id, user_id, week_start)
        await session.commit()

    assert summary.net_worth_summary == {
        "status": "complete",
        "net_worth_start": "1000.00",
        "net_worth_end": "1100.00",
        "week_change": "100.00",
        "week_change_pct": "10.00",
        "currency": "USD",
        "start_snapshot_date": (week_start - timedelta(days=1)).isoformat(),
        "end_snapshot_date": (week_start + timedelta(days=6)).isoformat(),
    }


@pytest.mark.asyncio
async def test_weekly_summary_net_worth_unavailable_without_baseline(client: AsyncClient):
    creds = await _register_and_login(client, "sumnetworthnone")

    async_session_maker = postgres.get_session_maker(postgres.engine)
    async with async_session_maker() as session:
        user_repo = UserRepository(session)
        user = await user_repo.get_by_username(creds["username"])
        user_id = user.id
        workspace_repo = WorkspaceRepository(session)
        workspace_id = (await workspace_repo.list_user_workspaces(user_id))[0].id

        today = date.today()
        week_start = today - timedelta(days=today.weekday())

        summary_repo = WeeklySummaryRepository(session)
        notification_service = NotificationService(NotificationRepository(session))
        service = WeeklySummaryService(summary_repo, session, notification_service)
        summary = await service.generate_for_workspace_week(workspace_id, user_id, week_start)
        await session.commit()

    assert summary.net_worth_summary["status"] == "unavailable"
    assert summary.net_worth_summary["net_worth_start"] is None


@pytest.mark.asyncio
async def test_weekly_summary_net_worth_zero_baseline_stays_a_real_complete_summary(
    client: AsyncClient,
):
    """A zero-value boundary is a legitimate data point — a user's first
    tracked net worth, or a genuine drop to zero — not necessarily a
    placeholder. Treating it as "unavailable" would hide a real "first
    investment" or "wiped out" week. Only week_change_pct is undefined
    (division by zero); status and week_change must still be real."""
    creds = await _register_and_login(client, "sumnetworthzero")

    async_session_maker = postgres.get_session_maker(postgres.engine)
    async with async_session_maker() as session:
        user_repo = UserRepository(session)
        user = await user_repo.get_by_username(creds["username"])
        user_id = user.id
        workspace_repo = WorkspaceRepository(session)
        workspace_id = (await workspace_repo.list_user_workspaces(user_id))[0].id

        today = date.today()
        week_start = today - timedelta(days=today.weekday())

        session.add_all([
            NetWorthSnapshot(
                workspace_id=workspace_id,
                snapshot_date=week_start - timedelta(days=1),
                reporting_currency="USD",
                total_net_worth=Decimal("0.00"),
                source="user_provided",
            ),
            NetWorthSnapshot(
                workspace_id=workspace_id,
                snapshot_date=week_start + timedelta(days=6),
                reporting_currency="USD",
                total_net_worth=Decimal("1100.00"),
                source="user_provided",
            ),
        ])
        await session.flush()

        summary_repo = WeeklySummaryRepository(session)
        notification_service = NotificationService(NotificationRepository(session))
        service = WeeklySummaryService(summary_repo, session, notification_service)
        summary = await service.generate_for_workspace_week(workspace_id, user_id, week_start)
        await session.commit()

    assert summary.net_worth_summary["status"] == "complete"
    assert summary.net_worth_summary["net_worth_start"] == "0.00"
    assert summary.net_worth_summary["net_worth_end"] == "1100.00"
    assert summary.net_worth_summary["week_change"] == "1100.00"
    assert summary.net_worth_summary["week_change_pct"] is None


@pytest.mark.asyncio
async def test_weekly_summary_investing_zero_baseline_stays_a_real_complete_summary(
    client: AsyncClient,
):
    """Same as the net-worth case above: a zero holdings_value boundary can be
    a genuine first-investment or full-liquidation week and must not be
    suppressed as "unavailable"."""
    creds = await _register_and_login(client, "suminvestingzero")

    async_session_maker = postgres.get_session_maker(postgres.engine)
    async with async_session_maker() as session:
        user_repo = UserRepository(session)
        user = await user_repo.get_by_username(creds["username"])
        user_id = user.id
        workspace_repo = WorkspaceRepository(session)
        workspace_id = (await workspace_repo.list_user_workspaces(user_id))[0].id

        today = date.today()
        week_start = today - timedelta(days=today.weekday())

        session.add_all([
            PortfolioSnapshot(
                workspace_id=workspace_id,
                snapshot_date=week_start - timedelta(days=1),
                total_value="0.00",
                total_cost="0.00",
                holdings_value="0.00",
                cash_value="0.00",
                currency_code="USD",
            ),
            PortfolioSnapshot(
                workspace_id=workspace_id,
                snapshot_date=week_start + timedelta(days=6),
                total_value="1280.00",
                total_cost="800.00",
                holdings_value="1200.00",
                cash_value="80.00",
                currency_code="USD",
            ),
        ])
        await session.flush()

        summary_repo = WeeklySummaryRepository(session)
        notification_service = NotificationService(NotificationRepository(session))
        service = WeeklySummaryService(summary_repo, session, notification_service)
        summary = await service.generate_for_workspace_week(workspace_id, user_id, week_start)
        await session.commit()

    assert summary.investing_summary["status"] == "complete"
    assert summary.investing_summary["portfolio_value_start"] == "0.00"
    assert summary.investing_summary["portfolio_value_end"] == "1200.00"
    assert summary.investing_summary["week_change"] == "1200.00"
    assert summary.investing_summary["week_change_pct"] is None


@pytest.mark.asyncio
async def test_weekly_summary_flags_reverted_import_overlapping_boundary_snapshot(
    client: AsyncClient,
):
    """spec-086 Layers 2-3: a weekly summary whose net-worth boundary
    snapshot dates overlap a since-reverted import's live window must flag
    that the figure may reflect data that was later reverted. Sourced from
    the append-only import_rolled_back audit trail -- the only surviving
    record of the revert once the ImportBatch row itself is hard-deleted.
    This is a distinct signal from is_stale (fresher snapshot exists): here
    the EXISTING snapshot's own underlying data was reverted, and per
    spec-086 that snapshot can never be corrected (historical quantities/
    prices aren't reconstructable) -- annotation is the only honest option."""
    creds = await _register_and_login(client, "sumrevertoverlap")

    async_session_maker = postgres.get_session_maker(postgres.engine)
    async with async_session_maker() as session:
        user_repo = UserRepository(session)
        user = await user_repo.get_by_username(creds["username"])
        user_id = user.id
        workspace_repo = WorkspaceRepository(session)
        workspace_id = (await workspace_repo.list_user_workspaces(user_id))[0].id

        today = date.today()
        week_start = today - timedelta(days=today.weekday())

        session.add_all([
            NetWorthSnapshot(
                workspace_id=workspace_id,
                snapshot_date=week_start - timedelta(days=1),
                reporting_currency="USD",
                total_net_worth=Decimal("1000.00"),
                source="user_provided",
            ),
            NetWorthSnapshot(
                workspace_id=workspace_id,
                snapshot_date=week_start + timedelta(days=1),
                reporting_currency="USD",
                total_net_worth=Decimal("5000.00"),
                source="user_provided",
            ),
        ])
        # An import that was live during this week, later reverted -- the
        # ImportBatch row itself is gone; only the audit trail survives.
        session.add(
            AuditLog(
                workspace_id=workspace_id,
                actor_id=user_id,
                action="import_rolled_back",
                module="import",
                entity_type="import_batch",
                entity_id=999999,
                details={
                    "entity_public_id": str(uuid.uuid4()),
                    "before": {
                        "module": "investing_orders",
                        "status": "completed",
                        "total_rows": 1,
                        "valid_rows": 1,
                        "error_rows": 0,
                        "committed_at": datetime.combine(
                            week_start, datetime.min.time(), tzinfo=UTC
                        ).isoformat(),
                    },
                    "after": None,
                    "changed_fields": ["status"],
                },
                timestamp=datetime.combine(
                    week_start + timedelta(days=2), datetime.min.time(), tzinfo=UTC
                ),
            )
        )
        await session.flush()

        summary_repo = WeeklySummaryRepository(session)
        notification_service = NotificationService(NotificationRepository(session))
        service = WeeklySummaryService(summary_repo, session, notification_service)
        summary = await service.generate_for_workspace_week(workspace_id, user_id, week_start)
        await session.commit()

        assert await service.has_reverted_import_overlap(summary) is True

    # Router wiring: GET /latest surfaces the same signal over the API.
    res = await client.get("/v1/summaries/weekly/latest")
    assert res.status_code == 200, res.text
    assert res.json()["data_revised_after_snapshot"] is True


@pytest.mark.asyncio
async def test_weekly_summary_no_revert_overlap_when_no_reverted_import(client: AsyncClient):
    """Negative case: no import_rolled_back audit entries at all -> false."""
    creds = await _register_and_login(client, "sumnorevert")

    async_session_maker = postgres.get_session_maker(postgres.engine)
    async with async_session_maker() as session:
        user_repo = UserRepository(session)
        user = await user_repo.get_by_username(creds["username"])
        user_id = user.id
        workspace_repo = WorkspaceRepository(session)
        workspace_id = (await workspace_repo.list_user_workspaces(user_id))[0].id

        today = date.today()
        week_start = today - timedelta(days=today.weekday())

        session.add_all([
            NetWorthSnapshot(
                workspace_id=workspace_id,
                snapshot_date=week_start - timedelta(days=1),
                reporting_currency="USD",
                total_net_worth=Decimal("1000.00"),
                source="user_provided",
            ),
            NetWorthSnapshot(
                workspace_id=workspace_id,
                snapshot_date=week_start + timedelta(days=1),
                reporting_currency="USD",
                total_net_worth=Decimal("1050.00"),
                source="user_provided",
            ),
        ])
        await session.flush()

        summary_repo = WeeklySummaryRepository(session)
        notification_service = NotificationService(NotificationRepository(session))
        service = WeeklySummaryService(summary_repo, session, notification_service)
        summary = await service.generate_for_workspace_week(workspace_id, user_id, week_start)
        await session.commit()

        assert await service.has_reverted_import_overlap(summary) is False


@pytest.mark.asyncio
async def test_weekly_summary_is_stale_when_fresher_boundary_snapshot_lands_after_generation(
    client: AsyncClient,
):
    """spec-085: a stored summary's net-worth/investing sections can be
    generated before the week's real end-of-week snapshot lands (e.g. the
    daily job runs after the weekly-summary job that same day, or a workspace
    catches up on a missed day). is_stale must flag that a fresher boundary
    snapshot now exists that would change the stored figures -- read-time
    only, no new column."""
    creds = await _register_and_login(client, "sumstaleworth")

    async_session_maker = postgres.get_session_maker(postgres.engine)
    async with async_session_maker() as session:
        user_repo = UserRepository(session)
        user = await user_repo.get_by_username(creds["username"])
        user_id = user.id
        workspace_repo = WorkspaceRepository(session)
        workspace_id = (await workspace_repo.list_user_workspaces(user_id))[0].id

        today = date.today()
        week_start = today - timedelta(days=today.weekday())

        session.add_all([
            NetWorthSnapshot(
                workspace_id=workspace_id,
                snapshot_date=week_start - timedelta(days=1),
                reporting_currency="USD",
                total_net_worth=Decimal("1000.00"),
                source="user_provided",
            ),
            NetWorthSnapshot(
                workspace_id=workspace_id,
                snapshot_date=week_start + timedelta(days=1),
                reporting_currency="USD",
                total_net_worth=Decimal("1050.00"),
                source="user_provided",
            ),
        ])
        await session.flush()

        summary_repo = WeeklySummaryRepository(session)
        notification_service = NotificationService(NotificationRepository(session))
        service = WeeklySummaryService(summary_repo, session, notification_service)
        summary = await service.generate_for_workspace_week(workspace_id, user_id, week_start)
        await session.commit()

        # Not stale immediately after generation -- nothing has changed since.
        assert await service.is_stale(summary) is False

        # A fresher snapshot lands for the same week after generation.
        session.add(
            NetWorthSnapshot(
                workspace_id=workspace_id,
                snapshot_date=week_start + timedelta(days=3),
                reporting_currency="USD",
                total_net_worth=Decimal("1100.00"),
                source="user_provided",
            )
        )
        await session.flush()

        assert await service.is_stale(summary) is True
        await session.commit()

    # Router wiring: GET /latest surfaces the same signal over the API.
    res = await client.get("/v1/summaries/weekly/latest")
    assert res.status_code == 200, res.text
    assert res.json()["data_stale"] is True


@pytest.mark.asyncio
async def test_weekly_summary_is_stale_when_boundary_snapshot_is_deleted(client: AsyncClient):
    """Edge case flagged in PR #190 review: if the snapshot the summary was
    generated from is later deleted outright (not just superseded by a
    fresher one), `end_snapshot` comes back None while `stored_date` is still
    populated -- that must also count as stale, not silently pass through as
    "unchanged"."""
    creds = await _register_and_login(client, "sumstaledeleted")

    async_session_maker = postgres.get_session_maker(postgres.engine)
    async with async_session_maker() as session:
        user_repo = UserRepository(session)
        user = await user_repo.get_by_username(creds["username"])
        user_id = user.id
        workspace_repo = WorkspaceRepository(session)
        workspace_id = (await workspace_repo.list_user_workspaces(user_id))[0].id

        today = date.today()
        week_start = today - timedelta(days=today.weekday())

        start_snapshot = NetWorthSnapshot(
            workspace_id=workspace_id,
            snapshot_date=week_start - timedelta(days=1),
            reporting_currency="USD",
            total_net_worth=Decimal("1000.00"),
            source="user_provided",
        )
        end_snapshot = NetWorthSnapshot(
            workspace_id=workspace_id,
            snapshot_date=week_start + timedelta(days=1),
            reporting_currency="USD",
            total_net_worth=Decimal("1050.00"),
            source="user_provided",
        )
        session.add_all([start_snapshot, end_snapshot])
        await session.flush()

        summary_repo = WeeklySummaryRepository(session)
        notification_service = NotificationService(NotificationRepository(session))
        service = WeeklySummaryService(summary_repo, session, notification_service)
        summary = await service.generate_for_workspace_week(workspace_id, user_id, week_start)
        await session.commit()

        assert await service.is_stale(summary) is False

        # Both snapshots gone -- no snapshot at all now exists <= week_end,
        # so the "current" side of the comparison is None while the stored
        # side is still populated. This must not be treated as "unchanged".
        await session.delete(start_snapshot)
        await session.delete(end_snapshot)
        await session.flush()

        assert await service.is_stale(summary) is True


@pytest.mark.asyncio
async def test_weekly_summary_return_metrics_unavailable_without_investing_data(
    client: AsyncClient,
):
    """No orders/holdings at all -> return_metrics_summary reports unavailable,
    not a crash (ReturnMetricsService.valuation_status stays 'current' with
    xirr=None for an empty portfolio, which the composer treats the same as
    genuinely unavailable — there is nothing to report)."""
    creds = await _register_and_login(client, "sumreturnmetrics")

    async_session_maker = postgres.get_session_maker(postgres.engine)
    async with async_session_maker() as session:
        user_repo = UserRepository(session)
        user = await user_repo.get_by_username(creds["username"])
        user_id = user.id
        workspace_repo = WorkspaceRepository(session)
        workspace_id = (await workspace_repo.list_user_workspaces(user_id))[0].id

        today = date.today()
        week_start = today - timedelta(days=today.weekday())

        summary_repo = WeeklySummaryRepository(session)
        notification_service = NotificationService(NotificationRepository(session))
        service = WeeklySummaryService(summary_repo, session, notification_service)
        summary = await service.generate_for_workspace_week(workspace_id, user_id, week_start)
        await session.commit()

    assert summary.return_metrics_summary["status"] == "unavailable"
    assert summary.return_metrics_summary["notable"] is False


@pytest.mark.asyncio
async def test_regenerate_weekly_summary_supersedes_without_notification(client: AsyncClient):
    """spec-076: regenerate recomputes from current data, retains the old row
    marked superseded (never deletes it), does NOT send a notification, and
    list/latest return only the new non-superseded row."""
    creds = await _register_and_login(client, "sumregen")
    cookies = creds["cookies"]

    async_session_maker = postgres.get_session_maker(postgres.engine)
    async with async_session_maker() as session:
        user_repo = UserRepository(session)
        user = await user_repo.get_by_username(creds["username"])
        user_id = user.id
        workspace_repo = WorkspaceRepository(session)
        workspace_id = (await workspace_repo.list_user_workspaces(user_id))[0].id

        today = date.today()
        week_start = today - timedelta(days=today.weekday())

        summary_repo = WeeklySummaryRepository(session)
        notification_service = NotificationService(NotificationRepository(session))
        service = WeeklySummaryService(summary_repo, session, notification_service)
        summary = await service.generate_for_workspace_week(workspace_id, user_id, week_start)
        original_public_id = str(summary.public_id)
        await session.commit()

        notif_count_before = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(Notification)
                    .where(Notification.workspace_id == workspace_id)
                )
            ).scalar_one()
        )

    regen_resp = await client.post(
        f"/v1/summaries/weekly/{original_public_id}/regenerate",
        json={"reason": "late import corrected this week's spending"},
        cookies=cookies,
    )
    assert regen_resp.status_code == 200, regen_resp.text
    regenerated = regen_resp.json()
    assert regenerated["public_id"] != original_public_id
    assert regenerated["regeneration_reason"] == "late import corrected this week's spending"
    assert regenerated["regenerated_at"] is not None
    assert regenerated["is_superseded"] is False

    # The old row is retained (never deleted), reachable by its own id, and
    # now marked superseded.
    old_resp = await client.get(f"/v1/summaries/weekly/{original_public_id}", cookies=cookies)
    assert old_resp.status_code == 200
    assert old_resp.json()["is_superseded"] is True

    # list/latest only surface the new, non-superseded row.
    list_resp = await client.get("/v1/summaries/weekly", cookies=cookies)
    items = list_resp.json()["items"]
    assert len(items) == 1
    assert items[0]["public_id"] == regenerated["public_id"]

    latest_resp = await client.get("/v1/summaries/weekly/latest", cookies=cookies)
    assert latest_resp.json()["public_id"] == regenerated["public_id"]

    # No new notification was sent for the regeneration.
    async with async_session_maker() as session:
        notif_count_after = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(Notification)
                    .where(Notification.workspace_id == workspace_id)
                )
            ).scalar_one()
        )
    assert notif_count_after == notif_count_before


@pytest.mark.asyncio
async def test_regenerate_weekly_summary_404s(client: AsyncClient):
    creds = await _register_and_login(client, "sumregen404")
    cookies = creds["cookies"]

    async_session_maker = postgres.get_session_maker(postgres.engine)
    async with async_session_maker() as session:
        user_repo = UserRepository(session)
        user = await user_repo.get_by_username(creds["username"])
        user_id = user.id
        workspace_repo = WorkspaceRepository(session)
        workspace_id = (await workspace_repo.list_user_workspaces(user_id))[0].id

        today = date.today()
        week_start = today - timedelta(days=today.weekday())

        summary_repo = WeeklySummaryRepository(session)
        notification_service = NotificationService(NotificationRepository(session))
        service = WeeklySummaryService(summary_repo, session, notification_service)
        summary = await service.generate_for_workspace_week(workspace_id, user_id, week_start)
        public_id = str(summary.public_id)
        await session.commit()

    # Unknown id.
    missing = await client.post(
        f"/v1/summaries/weekly/{uuid.uuid4()}/regenerate", json={}, cookies=cookies
    )
    assert missing.status_code == 404

    # Regenerate once — succeeds.
    first = await client.post(
        f"/v1/summaries/weekly/{public_id}/regenerate", json={}, cookies=cookies
    )
    assert first.status_code == 200, first.text

    # Regenerating the now-superseded original again is a 404 — regenerate
    # the latest version instead.
    second = await client.post(
        f"/v1/summaries/weekly/{public_id}/regenerate", json={}, cookies=cookies
    )
    assert second.status_code == 404


@pytest.mark.asyncio
async def test_generate_weekly_summary_endpoint(client: AsyncClient):
    creds = await _register_and_login(client, "sumgenweek")
    cookies = creds["cookies"]

    # Generate with explicit date (Wednesday, should snap to Monday)
    target_date = date(2026, 9, 23)  # Wednesday
    expected_monday = date(2026, 9, 21)

    resp = await client.post(
        "/v1/summaries/weekly/generate",
        json={"date": target_date.isoformat()},
        cookies=cookies,
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["week_start"] == expected_monday.isoformat()
    assert data["week_end"] == date(2026, 9, 27).isoformat()
    assert "todo_summary" in data
    assert "spending_summary" in data
