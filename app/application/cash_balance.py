"""Canonical derived cash balance calculation (spec-122).

Live cash balances are computed directly from ``accounts.opening_balance`` plus
recorded activity, replacing derived rows in ``investing_cash_balances``:

- Spending accounts (bank/wallet/card/gift_card):
    opening_balance + income - expense + transfer_in.net - transfer_out.gross
- Brokerage accounts:
    opening_balance + income - expense + transfer_in.net - transfer_out.gross
    + order_sell.net - order_buy.net + dividend.net
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

import sqlalchemy as sa
from sqlalchemy import case, func, literal, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from app.finance.models import Account, AccountType, CapitalTransfer
from app.investing.models import Dividend, InvestingOrder
from app.spending.models import SpendingTransaction

ZERO = Decimal("0")


@dataclass(frozen=True)
class DerivedCashBalance:
    """Drop-in read model for derived brokerage cash (spec-122)."""

    account_id: int
    currency: str
    balance: Decimal
    as_of: datetime | None


def _account_type_str(value: object) -> str:
    return value.value if hasattr(value, "value") else str(value)


def _to_decimal(value: object) -> Decimal:
    return Decimal(str(value or "0"))


async def compute_brokerage_cash_balances(
    session: AsyncSession,
    workspace_id: int,
    *,
    as_of: datetime | None = None,
    account_ids: Sequence[int] | None = None,
    accounts: Sequence[Account] | None = None,
) -> list[DerivedCashBalance]:
    """Return derived cash rows for brokerage accounts using a single aggregate query.

    Includes a brokerage account iff ``opening_balance != 0``, ``balance != 0``,
    or at least one contributing event exists (on or before ``as_of`` when set).
    Empty zero-balance accounts are omitted so they do not pollute currency
    breakdowns or trigger reporting-currency errors in empty workspaces.
    """
    if accounts is not None:
        brokerage_accounts = [
            a
            for a in accounts
            if a.id is not None
            and _account_type_str(a.account_type) == AccountType.brokerage.value
            and (account_ids is None or a.id in account_ids)
        ]
    else:
        stmt = select(Account).where(
            Account.workspace_id == workspace_id,
            Account.account_type == AccountType.brokerage.value,
        )
        if account_ids is not None:
            if not account_ids:
                return []
            stmt = stmt.where(Account.id.in_(list(account_ids)))
        brokerage_accounts = [
            a for a in (await session.execute(stmt)).scalars().all() if a.id is not None
        ]

    if not brokerage_accounts:
        return []

    target_ids = [a.id for a in brokerage_accounts if a.id is not None]
    currency_by_id = {
        a.id: a.default_currency_code.upper() for a in brokerage_accounts if a.id is not None
    }
    as_of_utc = as_of.astimezone(UTC) if as_of is not None else None
    as_of_date = as_of_utc.date() if as_of_utc is not None else None

    # Leg 1: spending transactions on brokerage accounts (treated in account currency)
    tx_where = [
        SpendingTransaction.workspace_id == workspace_id,
        SpendingTransaction.account_id.in_(target_ids),
    ]
    if as_of_utc is not None:
        tx_where.append(SpendingTransaction.occurred_at <= as_of_utc)
    tx_select = select(
        SpendingTransaction.account_id.label("account_id"),
        literal(None, type_=sa.String()).label("currency"),
        case(
            (SpendingTransaction.type == "income", SpendingTransaction.amount),
            else_=-SpendingTransaction.amount,
        ).label("delta"),
        SpendingTransaction.occurred_at.label("event_at"),
    ).where(*tx_where)

    # Leg 2: capital transfers in
    in_where = [
        CapitalTransfer.workspace_id == workspace_id,
        CapitalTransfer.to_account_id.in_(target_ids),
    ]
    if as_of_utc is not None:
        in_where.append(CapitalTransfer.occurred_at <= as_of_utc)
    in_select = select(
        CapitalTransfer.to_account_id.label("account_id"),
        func.upper(CapitalTransfer.to_currency_code).label("currency"),
        CapitalTransfer.net_amount_received.label("delta"),
        CapitalTransfer.occurred_at.label("event_at"),
    ).where(*in_where)

    # Leg 3: capital transfers out
    out_where = [
        CapitalTransfer.workspace_id == workspace_id,
        CapitalTransfer.from_account_id.in_(target_ids),
    ]
    if as_of_utc is not None:
        out_where.append(CapitalTransfer.occurred_at <= as_of_utc)
    out_select = select(
        CapitalTransfer.from_account_id.label("account_id"),
        func.upper(CapitalTransfer.from_currency_code).label("currency"),
        (-CapitalTransfer.gross_amount).label("delta"),
        CapitalTransfer.occurred_at.label("event_at"),
    ).where(*out_where)

    # Leg 4: investing orders
    ord_where = [
        InvestingOrder.workspace_id == workspace_id,
        InvestingOrder.account_id.in_(target_ids),
    ]
    if as_of_utc is not None:
        ord_where.append(InvestingOrder.occurred_at <= as_of_utc)
    ord_select = select(
        InvestingOrder.account_id.label("account_id"),
        func.upper(InvestingOrder.currency).label("currency"),
        case(
            (InvestingOrder.order_type == "sell", InvestingOrder.net_amount),
            else_=-InvestingOrder.net_amount,
        ).label("delta"),
        InvestingOrder.occurred_at.label("event_at"),
    ).where(*ord_where)

    # Leg 5: brokerage dividends credited to this account
    credit_acct_expr = func.coalesce(Dividend.credit_account_id, Dividend.account_id)
    div_where = [
        Dividend.workspace_id == workspace_id,
        credit_acct_expr.in_(target_ids),
    ]
    if as_of_date is not None:
        div_where.append(Dividend.pay_date <= as_of_date)
    div_select = select(
        credit_acct_expr.label("account_id"),
        func.upper(Dividend.currency).label("currency"),
        Dividend.net_amount.label("delta"),
        sa.cast(Dividend.pay_date, sa.DateTime(timezone=True)).label("event_at"),
    ).where(*div_where)

    events = union_all(tx_select, in_select, out_select, ord_select, div_select).alias(
        "brokerage_cash_events"
    )
    rows = (
        await session.execute(
            select(
                events.c.account_id,
                events.c.currency,
                func.coalesce(func.sum(events.c.delta), ZERO),
                func.count(events.c.account_id),
                func.max(events.c.event_at),
            ).group_by(events.c.account_id, events.c.currency)
        )
    ).all()

    net_by_acct: dict[int, Decimal] = {}
    count_by_acct: dict[int, int] = {}
    last_by_acct: dict[int, datetime | None] = {}
    for acct_id_raw, curr_raw, delta_raw, cnt_raw, max_at in rows:
        acct_id = int(acct_id_raw)
        if curr_raw is not None and str(curr_raw) != currency_by_id.get(acct_id):
            continue
        net_by_acct[acct_id] = net_by_acct.get(acct_id, ZERO) + _to_decimal(delta_raw)
        count_by_acct[acct_id] = count_by_acct.get(acct_id, 0) + int(cnt_raw or 0)
        if max_at is not None:
            prev = last_by_acct.get(acct_id)
            if prev is None or max_at > prev:
                last_by_acct[acct_id] = max_at

    results: list[DerivedCashBalance] = []
    for account in brokerage_accounts:
        assert account.id is not None
        currency = account.default_currency_code.upper()
        opening = _to_decimal(getattr(account, "opening_balance", ZERO))
        event_net = net_by_acct.get(account.id, ZERO)
        has_events = count_by_acct.get(account.id, 0) > 0
        balance = opening + event_net

        if not has_events and opening == ZERO and balance == ZERO:
            continue

        effective_as_of = as_of_utc if as_of_utc is not None else last_by_acct.get(account.id)
        results.append(
            DerivedCashBalance(
                account_id=account.id,
                currency=currency,
                balance=balance.quantize(Decimal("0.01")),
                as_of=effective_as_of,
            )
        )

    return results


async def compute_account_cash_balance(
    session: AsyncSession,
    workspace_id: int,
    account_id: int,
    *,
    as_of: datetime | None = None,
) -> Decimal:
    """Return the derived cash balance for a single brokerage account (0 if empty)."""
    rows = await compute_brokerage_cash_balances(
        session,
        workspace_id,
        as_of=as_of,
        account_ids=[account_id],
    )
    if not rows:
        return ZERO
    return rows[0].balance
