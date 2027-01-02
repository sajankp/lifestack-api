"""Integration tests for spec-122: derived cash balances and Account.opening_balance."""

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select

from app.auth.models import User
from app.core.database import postgres
from app.finance.models import Account, CapitalTransfer, TransferModule
from app.finance.repository import AccountRepository, FinanceSettingRepository, FxRateRepository
from app.investing.holding_repository import CashBalanceRepository, HoldingRepository
from app.investing.market_repository import HoldingPriceRepository, PortfolioSnapshotRepository
from app.investing.models import CashBalance, PortfolioSnapshot
from app.investing.performance_service import PerformanceService
from app.platform.models import WorkspaceMembership
from app.spending.repository import TransactionRepository
from app.tests.integration.test_finance import _register_and_login
from scripts.validate_derived_cash import validate_derived_cash


async def _workspace_id(email: str) -> int:
    async with postgres.async_session_maker() as session:
        user = (await session.execute(select(User).where(User.email == email))).scalar_one()
        membership = (
            (
                await session.execute(
                    select(WorkspaceMembership).where(WorkspaceMembership.user_id == user.id)
                )
            )
            .scalars()
            .first()
        )
        return membership.workspace_id


async def _count_cash_balances(workspace_id: int) -> int:
    async with postgres.async_session_maker() as session:
        return (
            await session.execute(
                select(func.count(CashBalance.id)).where(CashBalance.workspace_id == workspace_id)
            )
        ).scalar_one()


async def _create_account(
    client: AsyncClient,
    *,
    name: str,
    account_type: str,
    currency: str = "USD",
    opening_balance: str | None = None,
) -> dict:
    payload: dict = {
        "name": name,
        "account_type": account_type,
        "default_currency_code": currency,
    }
    if opening_balance is not None:
        payload["opening_balance"] = opening_balance
    res = await client.post("/v1/finance/accounts", json=payload)
    assert res.status_code == 201, res.text
    return res.json()


async def _create_transfer(
    client: AsyncClient,
    *,
    from_id: str,
    to_id: str,
    from_module: str,
    to_module: str,
    amount: str,
    occurred_at: str = "2026-01-10T10:00:00Z",
    currency: str = "USD",
) -> dict:
    res = await client.post(
        "/v1/finance/transfers",
        json={
            "from_module": from_module,
            "to_module": to_module,
            "from_account_id": from_id,
            "to_account_id": to_id,
            "from_currency_code": currency,
            "to_currency_code": currency,
            "gross_amount": amount,
            "net_amount_received": amount,
            "occurred_at": occurred_at,
        },
    )
    assert res.status_code == 201, res.text
    return res.json()


@pytest.mark.asyncio
async def test_opening_balance_crud_and_validation(client: AsyncClient):
    await _register_and_login(
        client, email="spec122-ob@example.com", username="spec122-ob", password="TestPass123!"
    )

    # Defaults to 0
    bank = await _create_account(client, name="Bank-122", account_type="bank")
    assert Decimal(str(bank["opening_balance"])) == Decimal("0")

    # Supports negative values for credit cards
    card = await _create_account(
        client, name="Card-122", account_type="card", opening_balance="-250.50"
    )
    assert Decimal(str(card["opening_balance"])) == Decimal("-250.50")

    # Update opening_balance
    patch_res = await client.patch(
        f"/v1/finance/accounts/{bank['public_id']}",
        json={"opening_balance": "1234.56"},
    )
    assert patch_res.status_code == 200, patch_res.text
    assert Decimal(str(patch_res.json()["opening_balance"])) == Decimal("1234.56")

    # Explicit null rejected with 422
    null_res = await client.patch(
        f"/v1/finance/accounts/{bank['public_id']}",
        json={"opening_balance": None},
    )
    assert null_res.status_code == 422, null_res.text


@pytest.mark.asyncio
async def test_spending_account_opening_balance_flows_through_balance_ledger_networth_and_reconciliation(
    client: AsyncClient,
):
    await _register_and_login(
        client, email="spec122-spend@example.com", username="spec122-spend", password="TestPass123!"
    )
    bank = await _create_account(
        client, name="SpendBank-122", account_type="bank", opening_balance="500.00"
    )
    cats = await client.get("/v1/spending/categories")
    assert cats.status_code == 200
    cat_id = cats.json()["items"][0]["public_id"]

    tx_res = await client.post(
        "/v1/spending/transactions",
        json={
            "amount": "125.00",
            "category_id": cat_id,
            "account_id": bank["public_id"],
            "type": "expense",
            "occurred_at": "2026-02-01T12:00:00Z",
        },
    )
    assert tx_res.status_code == 201, tx_res.text

    bal = await client.get(f"/v1/finance/accounts/{bank['public_id']}/balance")
    assert bal.status_code == 200
    assert Decimal(str(bal.json()["spending_balance"])) == Decimal("375.00")

    set_res = await client.patch("/v1/finance/settings", json={"reporting_currency_code": "USD"})
    assert set_res.status_code == 200, set_res.text

    nw = await client.get("/v1/finance/net-worth")
    assert nw.status_code == 200
    assert Decimal(str(nw.json()["spending_total"])) == Decimal("375.00")

    ledger = await client.get(f"/v1/spending/accounts/{bank['public_id']}/ledger")
    assert ledger.status_code == 200
    assert Decimal(str(ledger.json()["opening_balance"])) == Decimal("500.00")
    assert Decimal(str(ledger.json()["closing_balance"])) == Decimal("375.00")

    async with postgres.async_session_maker() as session:
        tx_repo = TransactionRepository(session)
        acct_row = (
            await session.execute(
                select(Account).where(Account.public_id == uuid.UUID(bank["public_id"]))
            )
        ).scalar_one()
        range_delta = await tx_repo.get_account_net_balance(
            acct_row.workspace_id,
            acct_row.id,
            from_date=datetime(2026, 1, 15, tzinfo=UTC),
            to_date=datetime(2026, 2, 15, tzinfo=UTC),
        )
    assert range_delta == Decimal("-125.00")

    # Reconciliation includes opening_balance in projected_balance and retires snapshots
    recon = await client.get(f"/v1/finance/accounts/{bank['public_id']}/reconciliation")
    assert recon.status_code == 200
    body = recon.json()
    assert Decimal(str(body["projected_balance"])) == Decimal("375.00")
    assert body["snapshot_balance"] is None
    assert body["snapshot_as_of"] is None
    assert body["discrepancy"] is None


@pytest.mark.asyncio
async def test_brokerage_derived_cash_never_writes_snapshots_and_allows_older_deletes_and_edits(
    client: AsyncClient,
):
    email = "spec122-broker@example.com"
    await _register_and_login(
        client, email=email, username="spec122-broker", password="TestPass123!"
    )
    ws = await _workspace_id(email)

    bank = await _create_account(
        client, name="BrokerBank-122", account_type="bank", opening_balance="5000.00"
    )
    broker = await _create_account(
        client, name="Broker-122", account_type="brokerage", opening_balance="200.00"
    )

    xfer1 = await _create_transfer(
        client,
        from_id=bank["public_id"],
        to_id=broker["public_id"],
        from_module="spending",
        to_module="investing",
        amount="1000.00",
        occurred_at="2026-01-05T10:00:00Z",
    )
    xfer2 = await _create_transfer(
        client,
        from_id=bank["public_id"],
        to_id=broker["public_id"],
        from_module="spending",
        to_module="investing",
        amount="500.00",
        occurred_at="2026-01-06T10:00:00Z",
    )

    # Cash = 200 + 1000 + 500 = 1700
    buy_res = await client.post(
        "/v1/investing/orders",
        json={
            "account_id": broker["public_id"],
            "order_type": "buy",
            "instrument_type": "stock",
            "symbol": "AAPL",
            "quantity": "5",
            "price_per_unit": "100",
            "currency": "USD",
            "occurred_at": "2026-01-10T10:00:00Z",
        },
    )
    assert buy_res.status_code == 201, buy_res.text
    # Cash = 1700 - 500 = 1200

    div_res = await client.post(
        "/v1/investing/dividends",
        json={
            "account_id": broker["public_id"],
            "symbol": "AAPL",
            "income_type": "dividend",
            "gross_amount": "50.00",
            "tax_withheld": "5.00",
            "currency": "USD",
            "pay_date": "2026-01-15",
        },
    )
    assert div_res.status_code == 201, div_res.text
    div_id = div_res.json()["public_id"]
    # Cash = 1200 + 45 = 1245

    sell_res = await client.post(
        "/v1/investing/orders",
        json={
            "account_id": broker["public_id"],
            "order_type": "sell",
            "instrument_type": "stock",
            "symbol": "AAPL",
            "quantity": "2",
            "price_per_unit": "120",
            "currency": "USD",
            "occurred_at": "2026-01-20T10:00:00Z",
        },
    )
    assert sell_res.status_code == 201, sell_res.text
    # Cash = 1245 + 240 = 1485

    assert await _count_cash_balances(ws) == 0

    summary = await client.get("/v1/investing/summary")
    assert summary.status_code == 200
    assert Decimal(str(summary.json()["cash_total"])) == Decimal("1485.00")

    nw = await client.get("/v1/finance/net-worth")
    assert nw.status_code == 200
    assert Decimal(str(nw.json()["investing_cash_total"])) == Decimal("1485.00")

    # Edit older transfer after newer orders/dividends -> must succeed (no 409)
    upd_xfer = await client.patch(
        f"/v1/finance/transfers/{xfer1['public_id']}",
        json={"gross_amount": "900.00", "net_amount_received": "900.00"},
    )
    assert upd_xfer.status_code == 200, upd_xfer.text

    # Delete older transfer and older dividend after newer sell -> must succeed (no 409)
    del_xfer = await client.delete(f"/v1/finance/transfers/{xfer2['public_id']}")
    assert del_xfer.status_code == 204, del_xfer.text

    del_div = await client.delete(f"/v1/investing/dividends/{div_id}")
    assert del_div.status_code == 204, del_div.text

    # Delete sell order -> must NOT write any snapshot row
    del_sell = await client.delete(f"/v1/investing/orders/{sell_res.json()['public_id']}")
    assert del_sell.status_code == 204, del_sell.text

    assert await _count_cash_balances(ws) == 0

    # Remaining: opening 200 + xfer1 900 - buy 500 = 600
    summary_after = await client.get("/v1/investing/summary")
    assert summary_after.status_code == 200
    assert Decimal(str(summary_after.json()["cash_total"])) == Decimal("600.00")

    nw_after = await client.get("/v1/finance/net-worth")
    assert nw_after.status_code == 200
    assert Decimal(str(nw_after.json()["investing_cash_total"])) == Decimal("600.00")

    ledger = await client.get(f"/v1/spending/accounts/{broker['public_id']}/ledger")
    assert ledger.status_code == 200
    assert Decimal(str(ledger.json()["closing_balance"])) == Decimal("600.00")


@pytest.mark.asyncio
async def test_cash_balance_endpoints_are_read_only(client: AsyncClient):
    email = "spec122-ro@example.com"
    await _register_and_login(client, email=email, username="spec122-ro", password="TestPass123!")
    ws = await _workspace_id(email)
    broker = await _create_account(client, name="LegacyBroker-122", account_type="brokerage")

    async with postgres.async_session_maker() as session:
        user = (await session.execute(select(User).where(User.email == email))).scalar_one()
        acct = (
            await session.execute(
                select(Account).where(Account.public_id == uuid.UUID(broker["public_id"]))
            )
        ).scalar_one()
        legacy = CashBalance(
            workspace_id=ws,
            user_id=user.id,
            account_id=acct.id,
            balance=Decimal("777.00"),
            currency="USD",
            as_of=datetime(2026, 1, 1, tzinfo=UTC),
            source_type="manual",
        )
        session.add(legacy)
        await session.commit()
        await session.refresh(legacy)
        legacy_id = legacy.public_id

    get_res = await client.get("/v1/investing/cash-balances")
    assert get_res.status_code == 200, get_res.text
    assert len(get_res.json()["items"]) == 1

    post_res = await client.post(
        "/v1/investing/cash-balances",
        json={
            "account_id": broker["public_id"],
            "balance": "100.00",
            "currency": "USD",
            "as_of": "2026-01-02T00:00:00Z",
        },
    )
    assert post_res.status_code == 410, post_res.text

    patch_res = await client.patch(
        f"/v1/investing/cash-balances/{legacy_id}",
        json={"balance": "200.00"},
    )
    assert patch_res.status_code == 410, patch_res.text

    del_res = await client.delete(f"/v1/investing/cash-balances/{legacy_id}")
    assert del_res.status_code == 410, del_res.text


@pytest.mark.asyncio
async def test_validate_derived_cash_script_reports_flags_without_writing(client: AsyncClient):
    email = "spec122-val@example.com"
    await _register_and_login(client, email=email, username="spec122-val", password="TestPass123!")
    ws = await _workspace_id(email)

    bank = await _create_account(client, name="ValBank", account_type="bank")
    broker_ok = await _create_account(
        client, name="ValBrokerOK", account_type="brokerage", opening_balance="100.00"
    )
    broker_manual = await _create_account(client, name="ValBrokerManual", account_type="brokerage")
    broker_pre049 = await _create_account(client, name="ValBrokerPre049", account_type="brokerage")
    broker_multi = await _create_account(client, name="ValBrokerMulti", account_type="brokerage")
    broker_drift = await _create_account(client, name="ValBrokerDrift", account_type="brokerage")

    async with postgres.async_session_maker() as session:
        user = (await session.execute(select(User).where(User.email == email))).scalar_one()
        acct_rows = {
            a.name: a
            for a in (await session.execute(select(Account).where(Account.workspace_id == ws)))
            .scalars()
            .all()
        }
        # Matching account (opening 100, legacy snapshot 100)
        session.add(
            CashBalance(
                workspace_id=ws,
                user_id=user.id,
                account_id=acct_rows["ValBrokerOK"].id,
                balance=Decimal("100.00"),
                currency="USD",
                as_of=datetime(2026, 1, 1, tzinfo=UTC),
                trigger_type="transfer",
            )
        )
        # Manual snapshot account (legacy 500, derived 0)
        session.add(
            CashBalance(
                workspace_id=ws,
                user_id=user.id,
                account_id=acct_rows["ValBrokerManual"].id,
                balance=Decimal("500.00"),
                currency="USD",
                as_of=datetime(2026, 1, 1, tzinfo=UTC),
                source_type="manual",
                trigger_type=None,
            )
        )
        # Pre-spec-049 outflow with no from-side snapshot + negative derived balance
        xfer = CapitalTransfer(
            workspace_id=ws,
            actor_id=user.id,
            from_module=TransferModule.investing,
            to_module=TransferModule.spending,
            from_account_id=acct_rows["ValBrokerPre049"].id,
            to_account_id=acct_rows["ValBank"].id,
            from_currency_code="USD",
            to_currency_code="USD",
            gross_amount=Decimal("250.00"),
            net_amount_received=Decimal("250.00"),
            occurred_at=datetime(2026, 1, 2, tzinfo=UTC),
        )
        session.add(xfer)
        session.add(
            CashBalance(
                workspace_id=ws,
                user_id=user.id,
                account_id=acct_rows["ValBrokerPre049"].id,
                balance=Decimal("0.00"),
                currency="USD",
                as_of=datetime(2026, 1, 1, tzinfo=UTC),
                trigger_type="transfer",
            )
        )
        # Multi-currency + currency mismatch legacy snapshots
        session.add(
            CashBalance(
                workspace_id=ws,
                user_id=user.id,
                account_id=acct_rows["ValBrokerMulti"].id,
                balance=Decimal("10.00"),
                currency="USD",
                as_of=datetime(2026, 1, 1, tzinfo=UTC),
                trigger_type="order",
            )
        )
        session.add(
            CashBalance(
                workspace_id=ws,
                user_id=user.id,
                account_id=acct_rows["ValBrokerMulti"].id,
                balance=Decimal("20.00"),
                currency="EUR",
                as_of=datetime(2026, 1, 2, tzinfo=UTC),
                trigger_type="order",
            )
        )
        # Unexplained drift (no manual snapshot, no pre-049 outflow)
        session.add(
            CashBalance(
                workspace_id=ws,
                user_id=user.id,
                account_id=acct_rows["ValBrokerDrift"].id,
                balance=Decimal("333.00"),
                currency="USD",
                as_of=datetime(2026, 1, 2, tzinfo=UTC),
                trigger_type="order",
            )
        )
        # Silence unused import warning for models used in real scenarios
        assert bank["public_id"] and broker_ok["public_id"] and broker_manual["public_id"]
        assert (
            broker_pre049["public_id"] and broker_multi["public_id"] and broker_drift["public_id"]
        )
        await session.commit()

    before_count = await _count_cash_balances(ws)
    async with postgres.async_session_maker() as session:
        reports = await validate_derived_cash(session, workspace_id=ws)
    after_count = await _count_cash_balances(ws)
    assert before_count == after_count

    by_name = {r.account_name: r for r in reports}
    assert by_name["ValBrokerOK"].diff == Decimal("0.00")
    assert by_name["ValBrokerOK"].flags == ()

    assert by_name["ValBrokerManual"].diff == Decimal("500.00")
    assert by_name["ValBrokerManual"].suggested_opening_balance == Decimal("500.00")
    assert "MANUAL_SNAPSHOT_PRESENT" in by_name["ValBrokerManual"].flags

    assert by_name["ValBrokerPre049"].derived_balance == Decimal("-250.00")
    assert "PRE_SPEC_049_OUTFLOW" in by_name["ValBrokerPre049"].flags
    assert "NEGATIVE_DERIVED_BALANCE" in by_name["ValBrokerPre049"].flags

    assert "MULTI_CURRENCY_SNAPSHOTS" in by_name["ValBrokerMulti"].flags
    assert "CURRENCY_MISMATCH" in by_name["ValBrokerMulti"].flags

    assert by_name["ValBrokerDrift"].diff == Decimal("333.00")
    assert "LEGACY_DRIFT_SUSPECTED" in by_name["ValBrokerDrift"].flags


@pytest.mark.asyncio
async def test_performance_snapshot_derives_cash_as_of_date(client: AsyncClient):
    email = "spec122-asof@example.com"
    await _register_and_login(client, email=email, username="spec122-asof", password="TestPass123!")
    ws = await _workspace_id(email)
    bank = await _create_account(
        client, name="AsOfBank", account_type="bank", opening_balance="5000"
    )
    broker = await _create_account(
        client, name="AsOfBroker", account_type="brokerage", opening_balance="100.00"
    )
    await _create_transfer(
        client,
        from_id=bank["public_id"],
        to_id=broker["public_id"],
        from_module="spending",
        to_module="investing",
        amount="400.00",
        occurred_at="2026-01-10T10:00:00Z",
    )
    await client.post(
        "/v1/investing/dividends",
        json={
            "account_id": broker["public_id"],
            "income_type": "interest",
            "gross_amount": "50.00",
            "tax_withheld": "0.00",
            "currency": "USD",
            "pay_date": "2026-01-20",
        },
    )

    async with postgres.async_session_maker() as session:
        snap_repo = PortfolioSnapshotRepository(session)
        svc = PerformanceService(
            holding_repo=HoldingRepository(session),
            cash_repo=CashBalanceRepository(session),
            holding_price_repo=HoldingPriceRepository(session),
            snapshot_repo=snap_repo,
            finance_setting_repo=FinanceSettingRepository(session),
            fx_rate_repo=FxRateRepository(session),
            account_repo=AccountRepository(session),
        )
        await svc.create_snapshot(ws, date(2026, 1, 5))
        await svc.create_snapshot(ws, date(2026, 1, 15))
        await svc.create_snapshot(ws, date(2026, 1, 25))
        await session.commit()
        snaps = {
            s.snapshot_date: s
            for s in (
                await session.execute(
                    select(PortfolioSnapshot).where(PortfolioSnapshot.workspace_id == ws)
                )
            )
            .scalars()
            .all()
        }

    assert snaps[date(2026, 1, 5)].cash_value == Decimal("100.00")
    assert snaps[date(2026, 1, 15)].cash_value == Decimal("500.00")
    assert snaps[date(2026, 1, 25)].cash_value == Decimal("550.00")
