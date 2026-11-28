"""spec-115 §2.5: the Saturday-morning weekly net-worth push."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest
import sqlalchemy as sa
from sqlalchemy import select

from app.application.jobs import WEEKLY_WEALTH_LOCK_KEY, weekly_wealth_push_job
from app.application.weekly_wealth import build_weekly_wealth_body
from app.config import settings
from app.core import constants
from app.core.currency import format_money
from app.core.database import postgres
from app.core.scheduler import scheduler
from app.finance.models import AccountType
from app.finance.schemas import (
    PeriodChangeInvestments,
    PeriodChangeNetWorth,
    PeriodChangeResponse,
)
from app.main import app, lifespan
from app.notifications.models import Notification
from app.notifications.service import NotificationService
from app.tests.finance.test_period_change import (
    _account,
    _register,
    _snapshot,
    _transaction,
    _transfer,
)

# ---------------------------------------------------------------------------
# Schedule: Saturday 05:20 IST is Friday 23:50 UTC
# ---------------------------------------------------------------------------


@pytest.fixture
async def running_scheduler(override_database_url, monkeypatch):
    monkeypatch.setattr(settings, "SCHEDULER_ENABLED", True)
    async with lifespan(app):
        yield


@pytest.mark.asyncio
async def test_trigger_fires_on_saturday_morning_in_india(running_scheduler):
    job = scheduler.get_job("weekly_wealth_push")
    assert job is not None
    fields = {f.name: str(f) for f in job.trigger.fields}
    assert (fields["day_of_week"], fields["hour"], fields["minute"]) == ("fri", "23", "50")

    now = datetime.now(UTC)
    for _ in range(3):  # three consecutive fires, not just the next one
        fire = job.trigger.get_next_fire_time(None, now)
        assert fire is not None
        ist = fire.astimezone(ZoneInfo("Asia/Kolkata"))
        assert ist.strftime("%A %H:%M") == "Saturday 05:20"
        now = fire + timedelta(minutes=1)


@pytest.mark.asyncio
async def test_job_runs_after_the_snapshot_and_the_morning_briefing(running_scheduler):
    """Friday's 23:15 net-worth snapshot and 23:45 briefing both come first."""
    fire = scheduler.get_job("weekly_wealth_push").trigger
    fire_time = fire.get_next_fire_time(None, datetime.now(UTC))
    assert (fire_time.hour, fire_time.minute) > (
        settings.BRIEFING_JOB_HOUR_UTC,
        settings.BRIEFING_JOB_MINUTE_UTC,
    )
    assert (fire_time.hour, fire_time.minute) > (23, 15)


@pytest.mark.asyncio
async def test_job_can_be_disabled_by_setting(override_database_url, monkeypatch):
    monkeypatch.setattr(settings, "SCHEDULER_ENABLED", True)
    monkeypatch.setattr(settings, "WEEKLY_WEALTH_PUSH_ENABLED", False)
    async with lifespan(app):
        assert scheduler.get_job("weekly_wealth_push") is None


def test_settings_defaults_and_lock_key_is_unique():
    assert settings.WEEKLY_WEALTH_PUSH_ENABLED is True
    assert (
        settings.WEEKLY_WEALTH_PUSH_DOW_UTC,
        settings.WEEKLY_WEALTH_PUSH_HOUR_UTC,
        settings.WEEKLY_WEALTH_PUSH_MINUTE_UTC,
    ) == ("fri", 23, 50)
    keys = [v for k, v in vars(constants).items() if k.startswith("ADVISORY_LOCK_")]
    assert len(keys) == len(set(keys))
    assert WEEKLY_WEALTH_LOCK_KEY == constants.ADVISORY_LOCK_WEEKLY_WEALTH_PUSH


# ---------------------------------------------------------------------------
# Money formatting
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("amount", "currency", "abbreviate", "expected"),
    [
        (Decimal("102813"), "INR", False, "₹1,02,813"),
        (Decimal("40000"), "INR", False, "₹40,000"),
        (Decimal("999"), "INR", False, "₹999"),
        (Decimal("12345678"), "INR", False, "₹1,23,45,678"),
        (Decimal("2871000"), "INR", True, "₹28.71L"),
        (Decimal("99999"), "INR", True, "₹99,999"),  # below a lakh stays in full
        (Decimal("123456789"), "INR", True, "₹12.35Cr"),
        (Decimal("-5000"), "INR", False, "-₹5,000"),
        (Decimal("1234567.89"), "USD", False, "$1,234,568"),
        (Decimal("1500"), "GBP", False, "£1,500"),
        (Decimal("1500"), "CHF", False, "CHF 1,500"),
        (Decimal("2871000"), "USD", True, "$2,871,000"),  # abbreviation is INR-only
    ],
)
def test_format_money(amount, currency, abbreviate, expected):
    assert format_money(amount, currency, abbreviate=abbreviate) == expected


# ---------------------------------------------------------------------------
# Body
# ---------------------------------------------------------------------------


def _change(*, saved, markets, new_money, growth, status="complete"):
    return PeriodChangeResponse(
        status=status,
        start_date=date(2026, 11, 21),
        end_date=date(2026, 11, 28),
        currency="INR",
        net_worth=PeriodChangeNetWorth(
            start=Decimal("2768187"),
            end=Decimal("2871000"),
            change=Decimal("102813"),
            saved=saved,
            markets_and_other=markets,
        ),
        investments=PeriodChangeInvestments(
            start=Decimal("905000"),
            end=Decimal("1000000"),
            change=Decimal("95000"),
            new_money=new_money,
            growth=growth,
        ),
    )


def test_body_complete_case_matches_the_spec_example():
    change = _change(
        saved=Decimal("40000"),
        markets=Decimal("62813"),
        new_money=Decimal("60000"),
        growth=Decimal("35000"),
    )
    assert build_weekly_wealth_body(change) == (
        "Net worth ₹28.71L, up ₹1,02,813 this week (₹40,000 saved, ₹62,813 markets & other). "
        "Investments up ₹95,000: ₹60,000 new money, ₹35,000 growth."
    )


def test_body_partial_case_is_totals_only():
    change = _change(saved=None, markets=None, new_money=None, growth=None, status="partial")
    assert build_weekly_wealth_body(change) == (
        "Net worth ₹28.71L, up ₹1,02,813 this week. Investments up ₹95,000."
    )


def test_body_handles_a_down_week_and_negative_parts():
    change = PeriodChangeResponse(
        status="complete",
        start_date=date(2026, 11, 21),
        end_date=date(2026, 11, 28),
        currency="INR",
        net_worth=PeriodChangeNetWorth(
            start=Decimal("2900000"),
            end=Decimal("2871000"),
            change=Decimal("-29000"),
            saved=Decimal("10000"),
            markets_and_other=Decimal("-39000"),
        ),
        investments=PeriodChangeInvestments(
            start=Decimal("1000000"),
            end=Decimal("950000"),
            change=Decimal("-50000"),
            new_money=Decimal("-10000"),
            growth=Decimal("-40000"),
        ),
    )
    assert build_weekly_wealth_body(change) == (
        "Net worth ₹28.71L, down ₹29,000 this week (₹10,000 saved, -₹39,000 markets & other). "
        "Investments down ₹50,000: -₹10,000 new money, -₹40,000 growth."
    )


# ---------------------------------------------------------------------------
# Job
# ---------------------------------------------------------------------------


async def _seed_week(ctx, *, income_currency="INR"):
    """INR workspace: saved 40,000 and a 60,000 SIP; net worth +1,02,813, investments +95,000."""
    ws, user_id = ctx["workspace_id"], ctx["user_id"]
    today = datetime.now(UTC).date()
    async with postgres.async_session_maker() as session:
        bank = await _account(session, ws, "Bank", AccountType.bank, "INR")
        broker = await _account(session, ws, "Broker", AccountType.brokerage, "INR")
        income_account = bank
        if income_currency != "INR":
            income_account = await _account(
                session, ws, "Pound", AccountType.wallet, income_currency
            )
        session.add(
            _snapshot(
                ws,
                today - timedelta(days=7),
                holdings="1000000",
                inv_cash="0",
                spending_cash="1700000",
                currency="INR",
            )
        )
        session.add(
            _snapshot(
                ws,
                today,
                holdings="1095000",
                inv_cash="0",
                spending_cash="1707813",
                currency="INR",
            )
        )
        await _transaction(
            session, ws, user_id, income_account, "income", "100000", today - timedelta(days=3)
        )
        await _transaction(
            session, ws, user_id, bank, "expense", "60000", today - timedelta(days=2)
        )
        await _transfer(
            session, ws, user_id, bank, broker, "60000", "60000", today - timedelta(days=1)
        )
        await session.commit()


async def _weekly_notifications(ws):
    async with postgres.async_session_maker() as session:
        rows = await session.execute(
            select(Notification).where(
                Notification.workspace_id == ws, Notification.category == "weekly_wealth"
            )
        )
        return rows.scalars().all()


@pytest.mark.asyncio
async def test_job_writes_one_weekly_wealth_notification(client):
    ctx = await _register(client, "ww_job")
    await _seed_week(ctx)

    await weekly_wealth_push_job(workspace_id=ctx["workspace_id"])

    (note,) = await _weekly_notifications(ctx["workspace_id"])
    assert note.user_id == ctx["user_id"]
    assert (note.severity, note.title, note.module) == ("info", "Your week", "finance")
    assert note.body == (
        "Net worth ₹28.03L, up ₹1,02,813 this week (₹40,000 saved, ₹62,813 markets & other). "
        "Investments up ₹95,000: ₹60,000 new money, ₹35,000 growth."
    )


@pytest.mark.asyncio
async def test_job_partial_case_writes_totals_only(client):
    ctx = await _register(client, "ww_partial")
    await _seed_week(ctx, income_currency="GBP")  # no GBP->INR rate: the split cannot be trusted

    await weekly_wealth_push_job(workspace_id=ctx["workspace_id"])

    (note,) = await _weekly_notifications(ctx["workspace_id"])
    assert note.body == "Net worth ₹28.03L, up ₹1,02,813 this week. Investments up ₹95,000."


@pytest.mark.asyncio
async def test_job_writes_nothing_when_unavailable(client):
    ctx = await _register(client, "ww_none")  # no snapshots

    await weekly_wealth_push_job(workspace_id=ctx["workspace_id"])

    assert await _weekly_notifications(ctx["workspace_id"]) == []


@pytest.mark.asyncio
async def test_job_skips_when_the_lock_is_held(client, test_database_engine):
    ctx = await _register(client, "ww_lock")
    await _seed_week(ctx)
    other = await test_database_engine.connect()
    try:
        got = await other.execute(sa.select(sa.func.pg_try_advisory_lock(WEEKLY_WEALTH_LOCK_KEY)))
        assert got.scalar() is True

        await weekly_wealth_push_job(workspace_id=ctx["workspace_id"])

        assert await _weekly_notifications(ctx["workspace_id"]) == []
    finally:
        await other.execute(sa.select(sa.func.pg_advisory_unlock(WEEKLY_WEALTH_LOCK_KEY)))
        await other.commit()
        await other.close()


# ---------------------------------------------------------------------------
# Push default
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_repo():
    repo = AsyncMock()
    repo.create_notification.return_value = MagicMock(id=7)
    return repo


@pytest.mark.asyncio
async def test_weekly_wealth_defaults_to_push_on_with_a_subscription(mock_repo):
    mock_repo.get_preference.return_value = None
    mock_repo.has_active_push_subscription.return_value = True

    await NotificationService(mock_repo).notify(
        workspace_id=1, user_id=1, category="weekly_wealth", severity="info", title="Your week"
    )

    mock_repo.create_pending_push_delivery.assert_awaited_once_with(7)


@pytest.mark.asyncio
async def test_weekly_wealth_stays_off_without_a_subscription(mock_repo):
    mock_repo.get_preference.return_value = None
    mock_repo.has_active_push_subscription.return_value = False

    await NotificationService(mock_repo).notify(
        workspace_id=1, user_id=1, category="weekly_wealth", severity="info", title="Your week"
    )

    mock_repo.create_pending_push_delivery.assert_not_awaited()


@pytest.mark.asyncio
async def test_weekly_wealth_explicit_preference_wins(mock_repo):
    mock_repo.get_preference.return_value = MagicMock(is_muted=False, channel_push=False)
    mock_repo.has_active_push_subscription.return_value = True

    await NotificationService(mock_repo).notify(
        workspace_id=1, user_id=1, category="weekly_wealth", severity="info", title="Your week"
    )

    mock_repo.create_pending_push_delivery.assert_not_awaited()
