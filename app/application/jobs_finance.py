import asyncio
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import structlog
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.company_identity_merge import merge_company_identities
from app.application.insights import _resolve_primary_user_id
from app.application.jobs_common import (
    WORKSPACE_EVALUATION_TIMEOUT_SECONDS,
    _default_retry_policy,
    _job_attr,
    _release_session_advisory_lock,
    run_workspace_job,
)
from app.application.reference_data_loader import load_reference_securities
from app.application.weekly_wealth import build_weekly_wealth_body
from app.application.workflows import (
    ingest_fx_rates,
    process_workspace_recurring_todos,
    process_workspace_recurring_transactions,
)
from app.auth.repository import UserRepository
from app.config import settings
from app.core.constants import (
    ADVISORY_LOCK_BHAVCOPY_PRICE_FEED,
    ADVISORY_LOCK_EXPORT_CLEANUP,
    ADVISORY_LOCK_FX_RATE_INGESTION,
    ADVISORY_LOCK_INVESTMENT_CLOSING_PRICES,
    ADVISORY_LOCK_NET_WORTH_SNAPSHOT,
    ADVISORY_LOCK_RECURRING_TRANSACTIONS,
    ADVISORY_LOCK_WEEKLY_WEALTH_PUSH,
)
from app.core.database import postgres
from app.core.job_failures import record_job_failure, resolve_job_failures
from app.core.retry import TRANSIENT_JOB_EXCEPTIONS, retry_async
from app.finance.period_change import PeriodChangeService, resolve_period_window
from app.finance.repository import (
    AccountRepository,
    FinanceSettingRepository,
    FxRateRepository,
    NetWorthSnapshotRepository,
    PeriodChangeRepository,
)
from app.investing import service as investing_service
from app.investing.models import InstrumentType
from app.investing.performance_service import PerformanceService
from app.investing.repository import (
    CashBalanceRepository,
    HoldingPriceRepository,
    HoldingRepository,
    InstrumentRepository,
    PortfolioSnapshotRepository,
)
from app.notifications.repository import NotificationRepository
from app.notifications.service import NotificationService
from app.observability.posthog_client import capture_exception
from app.platform.models import Workspace

logger = structlog.get_logger(__name__)

INVESTMENT_CLOSING_PRICES_LOCK_KEY = ADVISORY_LOCK_INVESTMENT_CLOSING_PRICES


async def investment_closing_prices_job(workspace_id: int | None = None) -> None:
    """Cache each workspace's latest completed market close once per day.

    Brought under run_workspace_job's session-level advisory lock (was
    previously the only per-workspace job managing its own per-workspace
    sessions with no lock at all — two concurrent instances during a rolling
    deploy could double-write holding_prices for the same close date).
    """

    async def _process_workspace(session: AsyncSession, workspace: Workspace) -> None:
        service = PerformanceService(
            HoldingRepository(session),
            CashBalanceRepository(session),
            HoldingPriceRepository(session),
            PortfolioSnapshotRepository(session),
            FinanceSettingRepository(session),
            FxRateRepository(session),
            InstrumentRepository(session),
        )
        updated = await service.refresh_workspace_prices(workspace.id)
        _job_attr("logger", logger).info(
            "investment_closing_prices_workspace_completed",
            workspace_id=workspace.id,
            updated_symbols=sorted(updated),
        )

    await run_workspace_job(
        job_name="investment_closing_prices_job",
        lock_key=INVESTMENT_CLOSING_PRICES_LOCK_KEY,
        process_workspace=_process_workspace,
        workspace_id=workspace_id,
        retry=_default_retry_policy(),
        record_failures=True,
    )


# Advisory lock key — see app.core.constants for the full registry
BHAVCOPY_PRICE_FEED_LOCK_KEY = ADVISORY_LOCK_BHAVCOPY_PRICE_FEED


async def bhavcopy_price_feed_job() -> None:
    """Pre-fill HoldingPrice from NSE's official bhavcopy for INR stock
    holdings (spec-057), before investment_closing_prices_job's Yahoo-backed
    refresh runs. That job already skips holdings priced for the expected
    close date, so a bhavcopy hit here means it never falls through to
    Yahoo for that symbol; a bhavcopy miss (feed outage, delisted, BSE-only)
    is unaffected and still gets priced by the existing Yahoo path.
    """
    trade_date = investing_service._latest_completed_nse_trading_day(datetime.now(UTC))

    async def _fetch() -> dict:
        async with httpx.AsyncClient(timeout=15.0) as client:
            return await investing_service._fetch_nse_bhavcopy(client, trade_date)

    fetch_start = datetime.now(UTC)
    retry = _default_retry_policy()
    try:
        bhavcopy = await retry_async(
            _fetch,
            attempts=retry.attempts,
            base_delay_seconds=retry.base_delay_seconds,
            transient_exceptions=retry.transient_exceptions,
        )
    except Exception as exc:
        _job_attr("logger", logger).error(
            "bhavcopy_price_feed_fetch_failed", trade_date=trade_date.isoformat(), exc_info=True
        )
        capture_exception(exc, job_name="bhavcopy_price_feed_job")
        async with postgres.async_session_maker() as failure_session:
            await record_job_failure(
                failure_session,
                job_name="bhavcopy_price_feed_job",
                workspace_id=None,
                exc=exc,
                attempts=retry.attempts if isinstance(exc, retry.transient_exceptions) else 1,
                first_failed_at=fetch_start,
            )
        return

    async with postgres.async_session_maker() as resolve_session:
        await resolve_job_failures(
            resolve_session, job_name="bhavcopy_price_feed_job", workspace_id=None
        )

    if not bhavcopy:
        _job_attr("logger", logger).info(
            "bhavcopy_price_feed_no_data", trade_date=trade_date.isoformat()
        )
        return

    async def _process_workspace(session: AsyncSession, workspace: Workspace) -> None:
        holding_repo = HoldingRepository(session)
        holdings = await holding_repo.get_all_rows(workspace.id, limit=10000, offset=0)
        if not holdings:
            return

        instrument_repo = InstrumentRepository(session)
        instruments = await instrument_repo.get_by_ids([
            h.instrument_id for h in holdings if h.instrument_id
        ])

        to_price: list[tuple[int, Decimal]] = []
        for holding in holdings:
            if holding.id is None or holding.currency.upper().strip() != "INR":
                continue
            instrument = instruments.get(holding.instrument_id)
            kind = instrument.instrument_type if instrument else InstrumentType.stock.value
            if kind == InstrumentType.mutual_fund.value:
                continue
            match = bhavcopy.get(holding.symbol.upper().strip())
            if match is None:
                continue
            _, close = match
            to_price.append((holding.id, close))

        if to_price:
            price_repo = HoldingPriceRepository(session)
            await price_repo.bulk_upsert_prices(
                workspace.id, trade_date, to_price, source="bhavcopy"
            )

    await run_workspace_job(
        job_name="bhavcopy_price_feed_job",
        lock_key=BHAVCOPY_PRICE_FEED_LOCK_KEY,
        process_workspace=_process_workspace,
        record_failures=True,
    )


RECURRING_TRANSACTIONS_LOCK_KEY = ADVISORY_LOCK_RECURRING_TRANSACTIONS


async def recurring_transactions_job(workspace_id: int | None = None) -> None:
    """
    Cron-triggered job that generates spending transactions for all due recurring
    rules across all active workspaces (Spec 013).

    Execution model mirrors run_workspace_job's single-connection shape:
      1. Acquire a Postgres session-level advisory lock (key 1002) on the ONE
         session the whole job uses, to prevent concurrent execution during
         rolling deploys (a second connection alongside the lock holder risks
         pool-deadlock under load — see PR #104 review).
      2. Fetch the list of active workspaces, then commit the read transaction
         (the session-level lock survives COMMIT).
      3. Iterate workspaces, processing each in its own isolated transaction
         on that same session. One workspace failure is rolled back, logged,
         and skipped; others continue.
      4. Each workspace has a bounded timeout to avoid unbounded drain on shutdown.
    """
    start_time = datetime.now(UTC)
    _job_attr("logger", logger).info(
        "recurring_transactions_job_start", job_name="recurring_transactions_job"
    )

    async with postgres.async_session_maker() as session:
        lock_res = await session.execute(
            select(func.pg_try_advisory_lock(RECURRING_TRANSACTIONS_LOCK_KEY))
        )
        has_lock = lock_res.scalar()
        if not has_lock:
            await session.rollback()
            _job_attr("logger", logger).info(
                "recurring_transactions_job_skipped_lock_held",
                job_name="recurring_transactions_job",
            )
            return

        try:
            if workspace_id is not None:
                workspaces_res = await session.execute(
                    select(Workspace.id).where(Workspace.id == workspace_id, Workspace.is_active)
                )
            else:
                workspaces_res = await session.execute(
                    select(Workspace.id).where(Workspace.is_active)
                )
            workspace_ids = list(workspaces_res.scalars().all())
            if workspace_id is not None and not workspace_ids:
                _job_attr("logger", logger).warning(
                    "recurring_transactions_job_workspace_not_found_or_inactive",
                    workspace_id=workspace_id,
                )
            await session.commit()

            total_generated = 0
            total_todos_generated = 0
            for ws_id in workspace_ids:
                ws_start = datetime.now(UTC)
                try:
                    async with session.begin():
                        workspace = await session.get(Workspace, ws_id)
                        if workspace is None or not workspace.is_active:
                            continue
                        count = await asyncio.wait_for(
                            _job_attr(
                                "process_workspace_recurring_transactions",
                                process_workspace_recurring_transactions,
                            )(session, workspace),
                            timeout=WORKSPACE_EVALUATION_TIMEOUT_SECONDS,
                        )
                        total_generated += count
                        todo_count = await asyncio.wait_for(
                            _job_attr(
                                "process_workspace_recurring_todos",
                                process_workspace_recurring_todos,
                            )(session, workspace),
                            timeout=WORKSPACE_EVALUATION_TIMEOUT_SECONDS,
                        )
                        total_todos_generated += todo_count

                    duration_ms = (datetime.now(UTC) - ws_start).total_seconds() * 1000
                    _job_attr("logger", logger).info(
                        "recurring_transactions_workspace_success",
                        job_name="recurring_transactions_job",
                        workspace_id=ws_id,
                        duration_ms=duration_ms,
                        status="success",
                    )
                except TimeoutError:
                    duration_ms = (datetime.now(UTC) - ws_start).total_seconds() * 1000
                    _job_attr("logger", logger).error(
                        "recurring_transactions_workspace_timeout",
                        job_name="recurring_transactions_job",
                        workspace_id=ws_id,
                        duration_ms=duration_ms,
                        status="timeout",
                    )
                except Exception as exc:
                    duration_ms = (datetime.now(UTC) - ws_start).total_seconds() * 1000
                    _job_attr("logger", logger).error(
                        "recurring_transactions_workspace_failed",
                        job_name="recurring_transactions_job",
                        workspace_id=ws_id,
                        duration_ms=duration_ms,
                        status="failed",
                        exc_info=True,
                    )
                    capture_exception(exc, job_name="recurring_transactions_job")

            total_ms = (datetime.now(UTC) - start_time).total_seconds() * 1000
            _job_attr("logger", logger).info(
                "recurring_transactions_job_completed",
                job_name="recurring_transactions_job",
                duration_ms=total_ms,
                workspace_count=len(workspace_ids),
                total_generated=total_generated,
                total_todos_generated=total_todos_generated,
            )
        finally:
            await _release_session_advisory_lock(
                session, RECURRING_TRANSACTIONS_LOCK_KEY, "recurring_transactions_job"
            )


FX_RATE_INGESTION_LOCK_KEY = ADVISORY_LOCK_FX_RATE_INGESTION
EXPORT_CLEANUP_LOCK_KEY = ADVISORY_LOCK_EXPORT_CLEANUP


async def fx_rate_ingestion_job() -> None:
    """
    Cron-triggered job that fetches and ingests the latest FX rates from ExchangeRate-API.

    Execution model:
      1. Acquire a Postgres advisory transaction lock to prevent concurrent execution
         during rolling deploys (key ADVISORY_LOCK_FX_RATE_INGESTION).
      2. Open a DB session and run the ingest_fx_rates workflow.
      3. Handle, log, and propagate errors cleanly.
    """
    start_time = datetime.now(UTC)
    _job_attr("logger", logger).info(
        "fx_rate_ingestion_job_start", job_name="fx_rate_ingestion_job"
    )

    # spec-088: the ledger write/resolve below deliberately happen on a fresh
    # session AFTER this transactional block has fully exited (committed or
    # rolled back) -- writing through a second session while this one's
    # transaction is still open would nest as a sub-savepoint of it and get
    # wiped out by its rollback, since both share physical work here.
    try:
        async with postgres.async_session_maker() as session, session.begin():
            lock_res = await session.execute(
                select(func.pg_try_advisory_xact_lock(FX_RATE_INGESTION_LOCK_KEY))
            )
            has_lock = lock_res.scalar()
            if not has_lock:
                _job_attr("logger", logger).info(
                    "fx_rate_ingestion_job_skipped_lock_held",
                    job_name="fx_rate_ingestion_job",
                )
                return

            await _job_attr("ingest_fx_rates", ingest_fx_rates)(session)

        total_ms = (datetime.now(UTC) - start_time).total_seconds() * 1000
        _job_attr("logger", logger).info(
            "fx_rate_ingestion_job_completed",
            job_name="fx_rate_ingestion_job",
            duration_ms=total_ms,
        )
        async with postgres.async_session_maker() as resolve_session:
            await resolve_job_failures(
                resolve_session, job_name="fx_rate_ingestion_job", workspace_id=None
            )
    except Exception as e:
        total_ms = (datetime.now(UTC) - start_time).total_seconds() * 1000
        _job_attr("logger", logger).error(
            "fx_rate_ingestion_job_failed",
            job_name="fx_rate_ingestion_job",
            duration_ms=total_ms,
            error=str(e),
            exc_info=True,
        )
        async with postgres.async_session_maker() as failure_session:
            await record_job_failure(
                failure_session,
                job_name="fx_rate_ingestion_job",
                workspace_id=None,
                exc=e,
                attempts=(
                    settings.JOB_RETRY_MAX_ATTEMPTS
                    if isinstance(e, TRANSIENT_JOB_EXCEPTIONS)
                    else 1
                ),
                first_failed_at=start_time,
            )
        raise e


NET_WORTH_SNAPSHOT_LOCK_KEY = ADVISORY_LOCK_NET_WORTH_SNAPSHOT


async def net_worth_snapshot_job(workspace_id: int | None = None) -> None:
    """Cron-triggered job that materializes the daily net worth snapshot
    for each active workspace (spec-065)."""

    async def _process_workspace(session: AsyncSession, workspace: Workspace) -> None:
        from app.finance.repository import (  # noqa: PLC0415
            CurrencyRepository,
            FinanceSettingRepository,
            FxRateRepository,
            NetWorthSnapshotRepository,
        )
        from app.finance.service import AccountService, NetWorthService  # noqa: PLC0415
        from app.investing.performance_service import InvestingSummaryService  # noqa: PLC0415
        from app.investing.repository import CashBalanceRepository  # noqa: PLC0415

        account_repo = AccountRepository(session)
        currency_repo = CurrencyRepository(session)
        setting_repo = FinanceSettingRepository(session)
        fx_rate_repo = FxRateRepository(session)
        net_worth_snapshot_repo = NetWorthSnapshotRepository(session)
        cash_balance_repo = CashBalanceRepository(session)

        account_service = AccountService(
            account_repository=account_repo,
            currency_repository=currency_repo,
            setting_repository=setting_repo,
        )

        from app.investing.repository import (  # noqa: PLC0415
            HoldingPriceRepository,
            HoldingRepository,
            PortfolioSnapshotRepository,
        )

        holding_repo = HoldingRepository(session)
        holding_price_repo = HoldingPriceRepository(session)
        snapshot_repo = PortfolioSnapshotRepository(session)

        summary_service = InvestingSummaryService(
            holding_repo=holding_repo,
            cash_repo=cash_balance_repo,
            finance_setting_repo=setting_repo,
            fx_rate_repo=fx_rate_repo,
            holding_price_repo=holding_price_repo,
            snapshot_repo=snapshot_repo,
            account_repo=account_repo,
        )

        net_worth_service = NetWorthService(
            session=session,
            account_service=account_service,
            summary_service=summary_service,
            cash_balance_repo=cash_balance_repo,
            setting_repo=setting_repo,
            fx_rate_repo=fx_rate_repo,
            net_worth_snapshot_repo=net_worth_snapshot_repo,
        )

        today_date = datetime.now(UTC).date()
        await net_worth_service.create_net_worth_snapshot(workspace.id, today_date)

    await run_workspace_job(
        job_name="net_worth_snapshot_job",
        lock_key=NET_WORTH_SNAPSHOT_LOCK_KEY,
        workspace_id=workspace_id,
        process_workspace=_process_workspace,
    )


WEEKLY_WEALTH_LOCK_KEY = ADVISORY_LOCK_WEEKLY_WEALTH_PUSH


async def weekly_wealth_push_job(workspace_id: int | None = None) -> None:
    """Cron-triggered Saturday-morning push (spec-115 §2.5): one ``weekly_wealth`` notification
    per workspace with the week's net-worth and investment change, new money split out.

    Runs Friday 23:50 UTC (= Saturday 05:20 IST), after the 23:15 snapshot and 23:45 briefing.
    Nothing is written when the change is ``unavailable``. Push defaults ON for users with an
    active subscription (``NotificationService.notify``); the owner can switch the category off
    on the Notifications page.
    """

    async def _process_workspace(session: AsyncSession, workspace: Workspace) -> None:
        if workspace.id is None:
            return
        user_id = await _resolve_primary_user_id(session, workspace.id)
        if user_id is None:
            _job_attr("logger", logger).warning(
                "weekly_wealth_push_no_members", workspace_id=workspace.id
            )
            return
        user = await UserRepository(session).get_by_id(user_id)
        start, end = resolve_period_window(period="week", tz_name=user.timezone if user else None)
        change = await PeriodChangeService(
            NetWorthSnapshotRepository(session),
            PeriodChangeRepository(session),
            FxRateRepository(session),
        ).get_change(workspace.id, start, end)
        if change.status == "unavailable":
            _job_attr("logger", logger).info(
                "weekly_wealth_push_skipped_unavailable", workspace_id=workspace.id
            )
            return
        await _job_attr("NotificationService", NotificationService)(
            NotificationRepository(session)
        ).notify(
            workspace_id=workspace.id,
            user_id=user_id,
            category="weekly_wealth",
            severity="info",
            title="Your week",
            body=build_weekly_wealth_body(change),
            module="finance",
        )

    await run_workspace_job(
        job_name="weekly_wealth_push_job",
        lock_key=WEEKLY_WEALTH_LOCK_KEY,
        process_workspace=_process_workspace,
        workspace_id=workspace_id,
    )


async def load_reference_securities_job() -> None:
    """CLI-only loader (spec-083 §7.1): idempotent-upsert the bundled
    `securities.json` master data into `reference_securities`. Global
    (no workspace scope) — re-run any time the JSON changes.
    """
    async with postgres.async_session_maker() as session:
        summary = await load_reference_securities(session)
        _job_attr("logger", logger).info("load_reference_securities_completed", **summary.as_dict())
        print(summary.as_dict())


async def merge_company_identities_job(workspace_id: int, dry_run: bool = False) -> None:
    """CLI-only backfill (spec-083 §9): merge duplicate `Company` rows within
    ONE workspace, created by the pre-spec-083 name-string identity bug.

    Deliberately not scheduler-run and not under `run_workspace_job` — this
    mutates/deletes historical identity rows and must only ever run against
    an operator-chosen `--workspace-id`, never automatically across all
    workspaces.
    """
    async with postgres.async_session_maker() as session:
        summary = await merge_company_identities(session, workspace_id, dry_run=dry_run)
        _job_attr("logger", logger).info(
            "merge_company_identities_completed",
            **summary.as_dict(),
        )
        print(summary.as_dict())
