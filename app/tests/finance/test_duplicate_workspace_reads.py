"""Duplicate workspace reads in the hot read paths (spec-118).

These tests count REAL SQL statements through SQLAlchemy's
``before_cursor_execute`` against a real Postgres (testcontainers), so they
fail for the production reason -- the same rows are fetched more than once --
and not for a mock artefact.

The shape being pinned: a net-worth read used to issue 21 statements of which
only 12 were distinct (accounts x3, cash balances x3, FX rates x3, workspace
settings x2). Each distinct statement should be issued at most once.
"""

from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import event, select

from app.auth.models import User
from app.core.database import postgres
from app.finance.account_service import AccountService
from app.finance.models import Account, Currency, FxRate, WorkspaceFinanceSetting
from app.finance.net_worth_service import NetWorthService
from app.finance.repository import (
    AccountRepository,
    FinanceSettingRepository,
    FxRateRepository,
    NetWorthSnapshotRepository,
)
from app.investing.models import CashBalance, Holding, Instrument
from app.investing.performance_service import InvestingSummaryService
from app.investing.repository import (
    CashBalanceRepository,
    HoldingPriceRepository,
    HoldingRepository,
    PortfolioSnapshotRepository,
)
from app.platform.models import Workspace

WS = 9101
ALICE = 9101


async def _seed(session) -> None:
    session.add_all([
        User(id=ALICE, email="alice-dup@example.com", username="alice_dup", hashed_password="x"),
        Workspace(id=WS, name="Dup Reads"),
    ])
    await session.flush()

    # USD is seeded by the migration; add only what is missing.
    session.add_all([Currency(code=code, name=code) for code in ("EUR",) if code not in ("USD",)])
    await session.flush()

    session.add(
        WorkspaceFinanceSetting(
            workspace_id=WS,
            reporting_currency_code="USD",
            currency_display_preference="reporting",
            locale="en-US",
        )
    )
    broker = Account(
        workspace_id=WS, name="Broker", account_type="brokerage", default_currency_code="USD"
    )
    bank = Account(workspace_id=WS, name="Bank", account_type="bank", default_currency_code="USD")
    session.add_all([broker, bank])
    await session.flush()
    broker_id = broker.id
    assert broker_id is not None

    inst = Instrument(workspace_id=WS, symbol="ACME", name="Acme Corp", source="manual")
    session.add(inst)
    await session.flush()
    instrument_id = inst.id
    assert instrument_id is not None

    session.add(
        Holding(
            workspace_id=WS,
            user_id=ALICE,
            account_id=broker_id,
            instrument_id=instrument_id,
            symbol="ACME",
            currency="USD",
            quantity=Decimal("10"),
            avg_cost=Decimal("100"),
        )
    )
    session.add(
        CashBalance(
            workspace_id=WS,
            user_id=ALICE,
            account_id=broker_id,
            balance=Decimal("5000"),
            currency="USD",
            as_of=datetime(2026, 12, 1, tzinfo=UTC),
        )
    )
    # Live valuation reads system FX rows only (workspace_id IS NULL).
    session.add(
        FxRate(
            workspace_id=None,
            base_currency_code="EUR",
            quote_currency_code="USD",
            rate=Decimal("1.10"),
            as_of=datetime(2026, 12, 1, tzinfo=UTC),
            fetched_at=datetime(2026, 12, 1, tzinfo=UTC),
            source="test",
        )
    )
    await session.flush()


def _build_services(session):
    account_repo = AccountRepository(session)
    setting_repo = FinanceSettingRepository(session)
    fx_repo = FxRateRepository(session)
    cash_repo = CashBalanceRepository(session)
    holding_repo = HoldingRepository(session)
    price_repo = HoldingPriceRepository(session)
    snapshot_repo = PortfolioSnapshotRepository(session)

    account_service = AccountService(account_repo, session)
    summary_service = InvestingSummaryService(
        holding_repo,
        cash_repo,
        setting_repo,
        fx_repo,
        price_repo,
        snapshot_repo,
        account_repo,
    )
    net_worth_service = NetWorthService(
        session=session,
        account_service=account_service,
        summary_service=summary_service,
        cash_balance_repo=cash_repo,
        setting_repo=setting_repo,
        fx_rate_repo=fx_repo,
        net_worth_snapshot_repo=NetWorthSnapshotRepository(session),
    )
    return net_worth_service, summary_service


async def _count_statements(coro_factory) -> tuple[int, Counter]:
    """Run *coro_factory* and return (total statements, statements by text+params).

    A duplicate round trip is the same SQL *with the same parameters*. Two
    queries with the same text but different bind values (e.g. two FX pair
    lists) are genuinely different reads and must not be collapsed.
    """
    statements: list[str] = []

    def _capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(" ".join(statement.split()) + " || " + repr(parameters))

    engine = postgres.engine.sync_engine
    event.listen(engine, "before_cursor_execute", _capture)
    try:
        await coro_factory()
    finally:
        event.remove(engine, "before_cursor_execute", _capture)
    return len(statements), Counter(statements)


@pytest.mark.asyncio
async def test_net_worth_issues_each_distinct_statement_once(override_database_url) -> None:
    """A net-worth read must not fetch the same rows twice.

    RED before the fix: accounts, cash balances and FX rates are each fetched
    three times (once in the net-worth service, once in the investing summary,
    once inside the live-cash helper).
    """
    async with postgres.async_session_maker() as session:
        await _seed(session)

        net_worth_service, _ = _build_services(session)
        total, by_text = await _count_statements(lambda: net_worth_service._compute_net_worth(WS))

        repeated = {text: n for text, n in by_text.items() if n > 1}
        assert not repeated, (
            f"{total} statements issued, {len(by_text)} distinct; repeated statements: {repeated}"
        )
        # Before spec-118 this was 21 statements of 13 distinct.
        assert total <= 12, f"expected at most 12 statements, got {total}"


@pytest.mark.asyncio
async def test_net_worth_does_not_run_a_count_query(override_database_url) -> None:
    """The account read must not pay for a count(*) nobody reads.

    Every internal caller of ``list_workspace_accounts`` discards the total
    (``accounts, _ = await ...``), so the count sub-query is pure waste.
    """
    async with postgres.async_session_maker() as session:
        await _seed(session)

        net_worth_service, _ = _build_services(session)
        _, by_text = await _count_statements(lambda: net_worth_service._compute_net_worth(WS))

        counts = [text for text in by_text if "count(*)" in text]
        assert not counts, f"net-worth read ran count queries: {counts}"


@pytest.mark.asyncio
async def test_investing_summary_issues_each_distinct_statement_once(
    override_database_url,
) -> None:
    """The investing summary must not fetch accounts/cash twice either.

    ``get_summary`` loads accounts and cash balances, then the live-cash helper
    loads both again.
    """
    async with postgres.async_session_maker() as session:
        await _seed(session)

        _, summary_service = _build_services(session)
        total, by_text = await _count_statements(lambda: summary_service.get_summary(WS))

        repeated = {text: n for text, n in by_text.items() if n > 1}
        assert not repeated, (
            f"{total} statements issued, {len(by_text)} distinct; repeated statements: {repeated}"
        )
        # Before spec-118 this was 13 statements of 10 distinct.
        assert total <= 9, f"expected at most 9 statements, got {total}"


@pytest.mark.asyncio
async def test_multi_currency_net_worth_keeps_its_fx_numbers(override_database_url) -> None:
    """A prefetched FX lookup must not change a converted amount.

    The summary may reuse the caller's FX lookup, but only when the query
    behind it covered every requested pair -- otherwise the resolver would
    fall back to the cross-via-USD rate where a fresh fetch would have found
    the direct one. This pins the converted number.
    """
    async with postgres.async_session_maker() as session:
        await _seed(session)

        # A holding and a cash balance in EUR, with EUR -> USD available.
        broker = (
            (
                await session.execute(
                    select(Account).where(
                        Account.workspace_id == WS, Account.account_type == "brokerage"
                    )
                )
            )
            .scalars()
            .first()
        )
        assert broker is not None
        session.add(
            CashBalance(
                workspace_id=WS,
                user_id=ALICE,
                account_id=broker.id,
                balance=Decimal("1000"),
                currency="EUR",
                as_of=datetime(2026, 12, 1, tzinfo=UTC),
            )
        )
        await session.flush()

        net_worth_service, _ = _build_services(session)
        result, _snapshot = await net_worth_service._compute_net_worth(WS)

        # Cash: 5000 USD + 1000 EUR at 1.10 -> 1100 USD. Holding: 10 x 100.
        assert result["reporting_currency"] == "USD"
        assert result["investing_cash_total"] == Decimal("6100.000000000000")
        assert result["holdings_value"] == Decimal("1000.00")
        assert result["total_net_worth"] == Decimal("7100.000000000000")
        assert result["valuation_status"] == "ok"


@pytest.mark.asyncio
async def test_net_worth_values_are_unchanged_by_the_dedup(override_database_url) -> None:
    """The dedup must not change a single number.

    Guards the pre-fetched values against drifting from what the helper would
    have fetched on its own.
    """
    async with postgres.async_session_maker() as session:
        await _seed(session)

        net_worth_service, _ = _build_services(session)
        result, snapshot_fields = await net_worth_service._compute_net_worth(WS)

        assert result["reporting_currency"] == "USD"
        assert result["spending_total"] == Decimal("0")
        assert result["investing_cash_total"] == Decimal("5000.00")
        assert result["holdings_value"] == Decimal("1000.00")
        assert result["total_net_worth"] == Decimal("6000.00")
        assert result["valuation_status"] == "ok"
        assert snapshot_fields is not None
        assert snapshot_fields["investing_cash"] == Decimal("5000.00")
        assert snapshot_fields["total_net_worth"] == Decimal("6000.00")
