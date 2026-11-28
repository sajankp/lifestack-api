"""Tax dates (spec-113 §5.4): advance tax, LRS 180-day marks, long-term dates, ELSS unlocks.

Pure functions, no I/O. Everything is an *estimate* on the data the app holds:

* **Advance tax** is the capital-gains tax estimate spread over the statutory instalments
  (15 Jun 15%, 15 Sep 45%, 15 Dec 75%, 15 Mar 100%, cumulative). Advance tax paid is not recorded
  anywhere in the app yet, so ``recorded_inr`` defaults to nothing and "outstanding" is the full
  cumulative share.
* **LRS marks** follow foreign-sale proceeds that were not reinvested in the same foreign account
  and currency within 180 days; later purchases reinvest the oldest sale first.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from app.investing.tax.engine import MONEY
from app.investing.tax.fy import parse_fy_label
from app.investing.tax.lock_in import is_locked_on, locked_until
from app.investing.tax.regime import REGIMES as REGIME_SPECS
from app.investing.tax.simulation import HoldingSnapshot, _holding_period

ZERO = Decimal("0")
LRS_WINDOW_DAYS = 180

# (month, day, cumulative % of the year's tax); March falls in the year after the FY starts.
ADVANCE_TAX_SCHEDULE: tuple[tuple[int, int, int], ...] = (
    (6, 15, 15),
    (9, 15, 45),
    (12, 15, 75),
    (3, 15, 100),
)


def _midnight_utc(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=UTC)


# --------------------------------------------------------------------------- #
# Advance tax
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class AdvanceTaxDue:
    due_on: date
    cumulative_pct: Decimal
    cumulative_inr: Decimal
    """Share of the year's tax that should have been paid by this date."""
    instalment_inr: Decimal
    """This date's slice alone (cumulative less the previous instalment's cumulative)."""
    outstanding_inr: Decimal
    """Cumulative less advance tax recorded, never negative."""


def advance_tax_dates(fy_label: str, *, as_of: date) -> list[date]:
    """The instalment dates of ``fy_label`` still ahead (a date equal to ``as_of`` counts).

    Needs no estimate, so a caller can tell whether the year's tax must be worked out at all.
    """
    start_year = parse_fy_label(fy_label)[0].year
    days = [
        date(start_year + (1 if month < 4 else 0), month, day)
        for month, day, _pct in ADVANCE_TAX_SCHEDULE
    ]
    return [d for d in days if d >= as_of]


def advance_tax_due(
    total_tax_inr: Decimal,
    fy_label: str,
    *,
    as_of: date,
    recorded_inr: Decimal = ZERO,
) -> list[AdvanceTaxDue]:
    """The instalments of ``fy_label`` that are still ahead (a date equal to ``as_of`` counts)."""
    if total_tax_inr <= ZERO:
        return []
    start_year = parse_fy_label(fy_label)[0].year
    out: list[AdvanceTaxDue] = []
    previous = ZERO
    for month, day, pct in ADVANCE_TAX_SCHEDULE:
        due_on = date(start_year + (1 if month < 4 else 0), month, day)
        cumulative = (total_tax_inr * Decimal(pct) / Decimal(100)).quantize(MONEY)
        instalment = (cumulative - previous).quantize(MONEY)
        previous = cumulative
        if due_on < as_of:
            continue
        out.append(
            AdvanceTaxDue(
                due_on=due_on,
                cumulative_pct=Decimal(pct),
                cumulative_inr=cumulative,
                instalment_inr=instalment,
                outstanding_inr=max(ZERO, cumulative - recorded_inr).quantize(MONEY),
            )
        )
    return out


# --------------------------------------------------------------------------- #
# LRS 180-day marks
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ForeignTrade:
    """One foreign-currency order, reduced to what the 180-day rule needs."""

    account_id: int
    currency: str
    on: date
    amount: Decimal
    """Gross proceeds of a sale, or cost of a purchase, in the order's currency."""
    is_sale: bool


@dataclass(frozen=True)
class LrsMark:
    account_id: int
    currency: str
    sold_on: date
    repatriate_by: date
    proceeds_native: Decimal
    unreinvested_native: Decimal


def lrs_repatriation_marks(
    trades: list[ForeignTrade],
    *,
    as_of: date,
    window_days: int = LRS_WINDOW_DAYS,
) -> list[LrsMark]:
    """Foreign sales with proceeds not reinvested, and the day 180 days after each sale.

    Within one ``(account, currency)``: purchases on or after the sale date and within the window
    reinvest it, oldest sale first, each purchase counted once. Sales whose mark has passed, or
    that are fully reinvested, are left out.
    """
    groups: dict[tuple[int, str], list[ForeignTrade]] = defaultdict(list)
    for trade in trades:
        groups[(trade.account_id, trade.currency.upper())].append(trade)

    marks: list[LrsMark] = []
    for (account_id, currency), group in groups.items():
        ordered = sorted(group, key=lambda t: t.on)
        sales = [t for t in ordered if t.is_sale]
        buys = [[t.on, t.amount] for t in ordered if not t.is_sale]  # [date, still-unallocated]
        for sale in sales:
            mark = sale.on + timedelta(days=window_days)
            left = sale.amount
            for buy in buys:
                if left <= ZERO:
                    break
                if buy[1] > ZERO and sale.on <= buy[0] <= mark:
                    take = min(left, buy[1])
                    left -= take
                    buy[1] -= take
            if left > ZERO and mark >= as_of:
                marks.append(
                    LrsMark(
                        account_id=account_id,
                        currency=currency,
                        sold_on=sale.on,
                        repatriate_by=mark,
                        proceeds_native=sale.amount.quantize(MONEY),
                        unreinvested_native=left.quantize(MONEY),
                    )
                )
    marks.sort(key=lambda m: (m.repatriate_by, m.sold_on))
    return marks


# --------------------------------------------------------------------------- #
# Long-term dates and ELSS unlocks
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class LongTermDate:
    holding_id: int
    symbol: str
    long_term_from: date
    quantity: Decimal
    days_until: int


def long_term_dates(
    holdings: list[HoldingSnapshot], *, as_of: date, horizon_days: int
) -> list[LongTermDate]:
    """Lots turning long-term within ``horizon_days``, grouped by holding and date.

    A lot still in a lock-in on its long-term date is left out: it cannot be sold then, so the date
    is not actionable.
    """
    now = _midnight_utc(as_of)
    grouped: dict[tuple[int, date], tuple[HoldingSnapshot, Decimal]] = {}
    for holding in holdings:
        spec = REGIME_SPECS[holding.regime]
        for lot in holding.lots:
            if lot.quantity <= ZERO:
                continue
            period = _holding_period(lot.acquired_at, now, spec)
            if period.is_long_term or not 1 <= period.days_to_long_term <= horizon_days:
                continue
            if is_locked_on(
                lot.acquired_at, holding.lock_in_months, _midnight_utc(period.long_term_from)
            ):
                continue
            key = (holding.holding_id, period.long_term_from)
            grouped[key] = (holding, grouped.get(key, (holding, ZERO))[1] + lot.quantity)
    found = [
        LongTermDate(
            holding_id=hid,
            symbol=holding.symbol,
            long_term_from=when,
            quantity=quantity,
            days_until=(when - as_of).days,
        )
        for (hid, when), (holding, quantity) in grouped.items()
    ]
    found.sort(key=lambda d: (d.long_term_from, d.symbol))
    return found


@dataclass(frozen=True)
class LockInEnd:
    holding_id: int
    symbol: str
    unlocks_on: date
    quantity: Decimal
    days_until: int


def lock_in_end_dates(
    holdings: list[HoldingSnapshot], *, as_of: date, horizon_days: int
) -> list[LockInEnd]:
    """Purchases whose lock-in ends within ``horizon_days``, each purchase on its own date."""
    grouped: dict[tuple[int, date], tuple[HoldingSnapshot, Decimal]] = {}
    for holding in holdings:
        for lot in holding.lots:
            unlock = locked_until(lot.acquired_at, holding.lock_in_months)
            if lot.quantity <= ZERO or unlock is None:
                continue
            if not 0 <= (unlock - as_of).days <= horizon_days or unlock < as_of:
                continue
            key = (holding.holding_id, unlock)
            grouped[key] = (holding, grouped.get(key, (holding, ZERO))[1] + lot.quantity)
    found = [
        LockInEnd(
            holding_id=hid,
            symbol=holding.symbol,
            unlocks_on=when,
            quantity=quantity,
            days_until=(when - as_of).days,
        )
        for (hid, when), (holding, quantity) in grouped.items()
    ]
    found.sort(key=lambda d: (d.unlocks_on, d.symbol))
    return found
