"""spec-115 §2.4: net worth / investment change over a period, with new money split out."""

from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import patch

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.auth.models import User
from app.core.database import postgres
from app.finance.models import (
    Account,
    AccountType,
    CapitalTransfer,
    FxRate,
    NetWorthSnapshot,
    TransferModule,
)
from app.finance.period_change import PeriodChangeService, resolve_period_window
from app.finance.repository import (
    FxRateRepository,
    NetWorthSnapshotRepository,
    PeriodChangeRepository,
)
from app.platform.repository import WorkspaceRepository
from app.spending.models import SpendingCategory, SpendingTransaction

START = date(2026, 11, 21)
END = date(2026, 11, 28)


async def _register(client: AsyncClient, username: str) -> dict:
    reg = await client.post(
        "/v1/auth/register",
        json={"email": f"{username}@example.com", "username": username, "password": "Passw0rd!x"},
    )
    assert reg.status_code == 200, reg.text
    login = await client.post(
        "/v1/auth/login", data={"username": username, "password": "Passw0rd!x"}
    )
    assert login.status_code == 200, login.text
    async with postgres.async_session_maker() as session:
        user = (await session.execute(select(User).where(User.username == username))).scalar_one()
        workspaces = await WorkspaceRepository(session).list_user_workspaces(user.id)
        return {
            "cookies": dict(login.cookies),
            "user_id": user.id,
            "workspace_id": workspaces[0].id,
        }


def _service(session) -> PeriodChangeService:
    return PeriodChangeService(
        NetWorthSnapshotRepository(session),
        PeriodChangeRepository(session),
        FxRateRepository(session),
    )


def _snapshot(
    workspace_id: int,
    day: date,
    *,
    holdings: str | None,
    inv_cash: str | None,
    spending_cash: str | None,
    currency: str = "USD",
    source: str = "live",
    total: str | None = None,
) -> NetWorthSnapshot:
    parts = [Decimal(v) for v in (holdings, inv_cash, spending_cash) if v is not None]
    return NetWorthSnapshot(
        workspace_id=workspace_id,
        snapshot_date=day,
        reporting_currency=currency,
        holdings_value=Decimal(holdings) if holdings is not None else None,
        investing_cash=Decimal(inv_cash) if inv_cash is not None else None,
        spending_cash=Decimal(spending_cash) if spending_cash is not None else None,
        total_net_worth=Decimal(total) if total is not None else sum(parts, Decimal("0")),
        source=source,
    )


async def _account(session, workspace_id: int, name: str, kind: AccountType, currency="USD"):
    account = Account(
        workspace_id=workspace_id, name=name, account_type=kind, default_currency_code=currency
    )
    session.add(account)
    await session.flush()
    return account


async def _transaction(session, ws, user_id, account, kind, amount, day: date):
    category = (
        (await session.execute(select(SpendingCategory).where(SpendingCategory.workspace_id == ws)))
        .scalars()
        .first()
    )
    session.add(
        SpendingTransaction(
            workspace_id=ws,
            user_id=user_id,
            account_id=account.id,
            category_id=category.id,
            amount=Decimal(amount),
            type=kind,
            occurred_at=datetime(day.year, day.month, day.day, 12, tzinfo=UTC),
        )
    )
    await session.flush()


async def _transfer(session, ws, user_id, src, dst, gross, received, day: date):
    session.add(
        CapitalTransfer(
            workspace_id=ws,
            actor_id=user_id,
            from_module=TransferModule.spending,
            to_module=TransferModule.investing,
            from_account_id=src.id,
            to_account_id=dst.id,
            from_currency_code=src.default_currency_code,
            to_currency_code=dst.default_currency_code,
            gross_amount=Decimal(gross),
            net_amount_received=Decimal(received),
            occurred_at=datetime(day.year, day.month, day.day, 9, tzinfo=UTC),
        )
    )
    await session.flush()


async def _seed_week(ctx: dict, *, end_holdings="6000.00", seed_more=None):
    """Start: NW 10,000 (invested 4,000). End: NW 11,100.

    During the week: +1,000 income, -400 expense (saved 600) and a 500 SIP transfer into the
    brokerage. Cash left the bank, so spending cash goes 6,000 -> 5,600 + 600 - 500 = 5,100.
    """
    ws, user_id = ctx["workspace_id"], ctx["user_id"]
    async with postgres.async_session_maker() as session:
        bank = await _account(session, ws, "Bank", AccountType.bank)
        broker = await _account(session, ws, "Broker", AccountType.brokerage)
        session.add(_snapshot(ws, START, holdings="4000.00", inv_cash="0", spending_cash="6000.00"))
        session.add(
            _snapshot(ws, END, holdings=end_holdings, inv_cash="0", spending_cash="5100.00")
        )
        await _transaction(session, ws, user_id, bank, "income", "1000.00", date(2026, 11, 24))
        await _transaction(session, ws, user_id, bank, "expense", "400.00", date(2026, 11, 25))
        await _transfer(session, ws, user_id, bank, broker, "500.00", "500.00", date(2026, 11, 26))
        if seed_more:
            await seed_more(session, ws, user_id, bank, broker)
        await session.commit()


@pytest.mark.asyncio
async def test_complete_change_splits_saved_from_markets_and_new_money_from_growth(
    client: AsyncClient,
):
    ctx = await _register(client, "pc_complete")
    # 4,000 + 500 SIP + 1,500 of growth = 6,000 invested at the end.
    await _seed_week(ctx)

    async with postgres.async_session_maker() as session:
        result = await _service(session).get_change(ctx["workspace_id"], START, END)

    assert result.status == "complete"
    assert result.currency == "USD"
    assert (result.start_date, result.end_date) == (START, END)
    nw = result.net_worth
    assert (nw.start, nw.end, nw.change) == (
        Decimal("10000.00"),
        Decimal("11100.00"),
        Decimal("1100.00"),
    )
    assert nw.saved == Decimal("600.00")  # income 1000 - expense 400; the transfer is not spending
    assert nw.markets_and_other == Decimal("500.00")
    inv = result.investments
    assert (inv.start, inv.end, inv.change) == (
        Decimal("4000.00"),
        Decimal("6000.00"),
        Decimal("2000.00"),
    )
    assert inv.new_money == Decimal("500.00")
    assert inv.growth == Decimal("1500.00")  # the SIP is not growth


@pytest.mark.asyncio
async def test_withdrawal_from_brokerage_reduces_new_money_and_internal_moves_are_neutral(
    client: AsyncClient,
):
    ctx = await _register(client, "pc_withdraw")

    async def add_rows(session, ws, user_id, bank, broker):
        other_bank = await _account(session, ws, "Savings", AccountType.bank)
        other_broker = await _account(session, ws, "Broker 2", AccountType.brokerage)
        # brokerage -> bank, gross 200 leaves the brokerage
        await _transfer(session, ws, user_id, broker, bank, "200.00", "199.00", date(2026, 11, 27))
        # bank -> bank and brokerage -> brokerage change nothing about new money
        await _transfer(
            session, ws, user_id, bank, other_bank, "50.00", "50.00", date(2026, 11, 27)
        )
        await _transfer(
            session, ws, user_id, broker, other_broker, "75.00", "75.00", date(2026, 11, 27)
        )

    await _seed_week(ctx, seed_more=add_rows)

    async with postgres.async_session_maker() as session:
        result = await _service(session).get_change(ctx["workspace_id"], START, END)

    assert result.investments.new_money == Decimal("300.00")  # +500 SIP - 200 gross withdrawal
    assert result.investments.growth == Decimal("1700.00")


@pytest.mark.asyncio
async def test_transfers_outside_the_period_are_ignored(client: AsyncClient):
    ctx = await _register(client, "pc_window")

    async def add_rows(session, ws, user_id, bank, broker):
        # on the start date itself (the window is (start, end]) and after the end
        await _transfer(session, ws, user_id, bank, broker, "900.00", "900.00", START)
        await _transfer(session, ws, user_id, bank, broker, "800.00", "800.00", date(2026, 11, 29))

    await _seed_week(ctx, seed_more=add_rows)

    async with postgres.async_session_maker() as session:
        result = await _service(session).get_change(ctx["workspace_id"], START, END)

    assert result.investments.new_money == Decimal("500.00")


@pytest.mark.asyncio
async def test_uses_the_latest_snapshot_on_or_before_each_date(client: AsyncClient):
    ctx = await _register(client, "pc_gap")
    await _seed_week(ctx)

    async with postgres.async_session_maker() as session:
        # No snapshot on the 22nd or the 30th: both resolve to the nearest earlier ones.
        result = await _service(session).get_change(
            ctx["workspace_id"], date(2026, 11, 22), date(2026, 11, 30)
        )

    assert result.status == "complete"
    assert result.net_worth.start == Decimal("10000.00")  # the 21st
    assert result.net_worth.end == Decimal("11100.00")  # the 28th
    # Flows follow the snapshots actually used, so the split still adds up to the change.
    assert result.net_worth.saved == Decimal("600.00")


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["start", "end"])
async def test_missing_snapshot_is_unavailable(client: AsyncClient, missing):
    ctx = await _register(client, f"pc_missing_{missing}")
    ws = ctx["workspace_id"]
    async with postgres.async_session_maker() as session:
        day = END if missing == "start" else START
        session.add(_snapshot(ws, day, holdings="1", inv_cash="0", spending_cash="1"))
        await session.commit()

    async with postgres.async_session_maker() as session:
        result = await _service(session).get_change(ws, START, END)

    assert result.status == "unavailable"
    assert result.net_worth.change is None
    assert result.investments.growth is None


@pytest.mark.asyncio
async def test_reporting_currency_mismatch_is_unavailable(client: AsyncClient):
    ctx = await _register(client, "pc_currency")
    ws = ctx["workspace_id"]
    async with postgres.async_session_maker() as session:
        session.add(_snapshot(ws, START, holdings="1", inv_cash="0", spending_cash="1"))
        session.add(
            _snapshot(ws, END, holdings="1", inv_cash="0", spending_cash="1", currency="INR")
        )
        await session.commit()

    async with postgres.async_session_maker() as session:
        result = await _service(session).get_change(ws, START, END)

    assert result.status == "unavailable"


@pytest.mark.asyncio
async def test_missing_fx_gives_partial_with_totals_and_null_splits(client: AsyncClient):
    ctx = await _register(client, "pc_partial")
    ws, user_id = ctx["workspace_id"], ctx["user_id"]
    async with postgres.async_session_maker() as session:
        # An account in a currency with no rate path to USD.
        gbp_wallet = await _account(session, ws, "Pound wallet", AccountType.wallet, currency="GBP")
        session.add(_snapshot(ws, START, holdings="100", inv_cash="0", spending_cash="900"))
        session.add(_snapshot(ws, END, holdings="130", inv_cash="0", spending_cash="950"))
        await _transaction(session, ws, user_id, gbp_wallet, "income", "5000", date(2026, 11, 24))
        await session.commit()

    async with postgres.async_session_maker() as session:
        result = await _service(session).get_change(ws, START, END)

    assert result.status == "partial"
    assert result.net_worth.change == Decimal("80")  # totals still returned
    assert result.net_worth.saved is None
    assert result.net_worth.markets_and_other is None
    assert result.investments.change == Decimal("30")
    assert result.investments.new_money == Decimal("0")  # nothing moved in or out of brokerage
    assert result.investments.growth == Decimal("30")


@pytest.mark.asyncio
async def test_foreign_currency_flows_convert_at_the_rate_for_their_date(client: AsyncClient):
    ctx = await _register(client, "pc_fx")
    ws, user_id = ctx["workspace_id"], ctx["user_id"]
    async with postgres.async_session_maker() as session:
        inr_bank = await _account(session, ws, "INR bank", AccountType.bank, currency="INR")
        inr_broker = await _account(session, ws, "INR broker", AccountType.brokerage, "INR")
        for as_of, rate in (
            (datetime(2026, 11, 20, tzinfo=UTC), "0.0100000000"),
            (datetime(2026, 11, 25, tzinfo=UTC), "0.0200000000"),
        ):
            session.add(
                FxRate(
                    base_currency_code="INR",
                    quote_currency_code="USD",
                    rate=Decimal(rate),
                    as_of=as_of,
                    fetched_at=as_of,
                    source="test",
                )
            )
        session.add(_snapshot(ws, START, holdings="0", inv_cash="0", spending_cash="1000"))
        session.add(_snapshot(ws, END, holdings="0", inv_cash="0", spending_cash="1000"))
        await _transaction(session, ws, user_id, inr_bank, "income", "10000", date(2026, 11, 24))
        # 30,000 INR transferred in on the 24th: converts at that day's display rate (the 23rd's
        # close -> 0.01), not at the period-end rate (0.02).
        await _transfer(
            session, ws, user_id, inr_bank, inr_broker, "30000", "30000", date(2026, 11, 24)
        )
        await session.commit()

    async with postgres.async_session_maker() as session:
        result = await _service(session).get_change(ws, START, END)

    assert result.status == "complete"
    assert result.investments.new_money == Decimal("300")
    # Income converts at the period-end display rate (the 27th's close -> 0.02): 10,000 -> $200.
    assert result.net_worth.saved == Decimal("200")


@pytest.mark.asyncio
async def test_bare_total_snapshot_gives_partial_investments(client: AsyncClient):
    ctx = await _register(client, "pc_bare")
    ws = ctx["workspace_id"]
    async with postgres.async_session_maker() as session:
        session.add(
            _snapshot(
                ws,
                START,
                holdings=None,
                inv_cash=None,
                spending_cash=None,
                source="user_provided",
                total="9000.00",
            )
        )
        session.add(_snapshot(ws, END, holdings="1000", inv_cash="0", spending_cash="9500"))
        await session.commit()

    async with postgres.async_session_maker() as session:
        result = await _service(session).get_change(ws, START, END)

    assert result.status == "partial"
    assert result.net_worth.change == Decimal("1500.00")
    assert result.investments.change is None
    assert result.investments.new_money is None
    assert result.investments.growth is None


# ---------------------------------------------------------------------------
# Window resolution and REST
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("period", "days"), [("day", 1), ("week", 7), ("month", 30), ("year", 365)]
)
def test_period_window_lengths(period, days):
    start, end = resolve_period_window(
        period=period, tz_name="UTC", now=datetime(2026, 11, 28, 10, tzinfo=UTC)
    )
    assert end == date(2026, 11, 28)
    assert (end - start).days == days


def test_period_window_end_is_today_in_the_users_timezone():
    # 20:00 UTC on the 28th is already 01:30 on the 29th in India.
    now = datetime(2026, 11, 28, 20, 0, tzinfo=UTC)
    _, end_ist = resolve_period_window(period="week", tz_name="Asia/Kolkata", now=now)
    _, end_utc = resolve_period_window(period="week", tz_name="UTC", now=now)
    _, end_bad = resolve_period_window(period="week", tz_name="Not/AZone", now=now)
    assert end_ist == date(2026, 11, 29)
    assert end_utc == date(2026, 11, 28)
    assert end_bad == date(2026, 11, 28)  # an unknown zone falls back to UTC


@pytest.mark.asyncio
async def test_rest_period_week_uses_the_users_timezone_for_the_end_date(client: AsyncClient):
    ctx = await _register(client, "pc_rest")
    await client.patch(
        "/v1/auth/me/timezone", json={"timezone": "Pacific/Kiritimati"}, cookies=ctx["cookies"]
    )

    fixed_now = datetime(2026, 11, 28, 20, 0, tzinfo=UTC)  # 10:00 on the 29th in UTC+14
    with patch("app.finance.period_change._utcnow", return_value=fixed_now):
        res = await client.get(
            "/v1/finance/period-change", params={"period": "week"}, cookies=ctx["cookies"]
        )

    assert res.status_code == 200, res.text
    body = res.json()
    assert body["end_date"] == "2026-11-29"
    assert body["start_date"] == "2026-11-22"
    assert body["status"] == "unavailable"  # no snapshots seeded
    assert set(body["net_worth"]) == {"start", "end", "change", "saved", "markets_and_other"}
    assert set(body["investments"]) == {"start", "end", "change", "new_money", "growth"}


@pytest.mark.asyncio
async def test_rest_returns_money_as_strings(client: AsyncClient):
    ctx = await _register(client, "pc_rest_money")
    await _seed_week(ctx)

    res = await client.get(
        "/v1/finance/period-change",
        params={"from": "2026-11-21", "to": "2026-11-28"},
        cookies=ctx["cookies"],
    )

    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "complete"
    assert body["net_worth"]["change"] == "1100.00"
    assert body["net_worth"]["saved"] == "600.00"
    assert body["investments"]["new_money"] == "500.00"
    assert body["currency"] == "USD"


@pytest.mark.asyncio
async def test_rest_validation(client: AsyncClient):
    ctx = await _register(client, "pc_rest_bad")
    cookies = ctx["cookies"]
    assert (await client.get("/v1/finance/period-change", cookies=cookies)).status_code == 422
    assert (
        await client.get("/v1/finance/period-change", params={"period": "decade"}, cookies=cookies)
    ).status_code == 422
    assert (
        await client.get(
            "/v1/finance/period-change",
            params={"from": "2026-11-28", "to": "2026-11-21"},
            cookies=cookies,
        )
    ).status_code == 422
    assert (
        await client.get(
            "/v1/finance/period-change", params={"from": "2026-11-21"}, cookies=cookies
        )
    ).status_code == 422
    client.cookies.clear()
    unauth = await client.get("/v1/finance/period-change", params={"period": "week"})
    assert unauth.status_code == 401
