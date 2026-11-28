"""Ways to pay less tax (spec-113 §5.4): wait for long-term, and use the Sec 112A exemption.

Pure functions, no I/O, in the same shape as :func:`harvest_candidates`: the caller computes the
year's realised position once (``realised_buckets``, INR gain per ``(regime, term)``) and every
saving here is an engine diff through :func:`tax_from_buckets`, never ``gain x flat rate``, so
set-off, the exemption, the slab and the 87A rebate behave exactly as in the tax estimate. Each
lot is valued on its own, not cumulatively, as for harvest.

Lots still in a lock-in on ``as_of`` (ELSS) cannot be sold today, so they are never offered.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_DOWN, Decimal

from app.investing.tax.engine import MONEY
from app.investing.tax.fy import fy_label_for_date, parse_fy_label
from app.investing.tax.lock_in import is_locked_on
from app.investing.tax.regime import REGIMES as REGIME_SPECS
from app.investing.tax.regime import RegimeType
from app.investing.tax.set_off import CarryForwardRow, tax_from_buckets
from app.investing.tax.simulation import HoldingSnapshot, LotSnapshot, _holding_period
from app.investing.tax.slab import capital_gains_tax
from app.investing.tax.tax_profile import TaxProfile

ZERO = Decimal("0")
SHORT_TERM = "short_term"
LONG_TERM = "long_term"
DEFAULT_WAIT_WINDOW_DAYS = 60
_UNITS = Decimal("0.001")


@dataclass(frozen=True)
class WaitCandidate:
    """An open lot turning long-term soon, and what waiting for that date saves."""

    holding_id: int
    symbol: str
    lot_id: int | None
    quantity: Decimal
    regime: RegimeType
    gain_inr: Decimal
    days_to_long_term: int
    long_term_from: date
    """First day a sale of this lot is long-term."""
    tax_if_sold_today_inr: Decimal
    tax_if_sold_on_date_inr: Decimal
    saves_inr: Decimal
    crosses_fy: bool
    """True when the long-term date falls in the next financial year (priced in a fresh year)."""


@dataclass(frozen=True)
class ExemptionLot:
    """A long-term Indian lot (or the part of one) whose gain fits the unused exemption."""

    holding_id: int
    symbol: str
    lot_id: int | None
    quantity: Decimal
    gain_inr: Decimal
    tax_avoided_later_inr: Decimal
    """Tax this gain would cost in a year with no exemption left; booked now it costs nothing."""


@dataclass(frozen=True)
class ExemptionPlan:
    """The year's unused Sec 112A exemption and the lots that would fill it."""

    exemption_inr: Decimal
    used_inr: Decimal
    unused_inr: Decimal
    lots: tuple[ExemptionLot, ...]
    fills_inr: Decimal
    tax_avoided_later_inr: Decimal
    deadline: date
    """Last day of the financial year; the exemption does not carry over."""


def _rates(fx_rates: Mapping[str, Decimal] | None) -> dict[str, Decimal]:
    rates = {code.upper(): rate for code, rate in (fx_rates or {}).items()}
    rates["INR"] = Decimal("1")
    return rates


def _sellable_today(holding: HoldingSnapshot, lot: LotSnapshot, as_of: datetime) -> bool:
    return lot.quantity > 0 and not is_locked_on(lot.acquired_at, holding.lock_in_months, as_of)


def wait_for_long_term(
    holdings: list[HoldingSnapshot],
    current_prices: dict[int, Decimal],
    *,
    as_of: datetime,
    fx_rates: Mapping[str, Decimal] | None = None,
    realised_buckets: Mapping[tuple[RegimeType, str], Decimal] | None = None,
    profile: TaxProfile | None = None,
    carry_forward_rows: Sequence[CarryForwardRow] = (),
    window_days: int = DEFAULT_WAIT_WINDOW_DAYS,
    baseline_available: bool = True,
) -> list[WaitCandidate]:
    """Lots that turn long-term within ``window_days``, ranked by the tax waiting saves.

    The saving is the engine diff: the extra tax of selling the lot today (short-term) minus the
    extra tax of selling it on its long-term date. A long-term date inside the same financial year
    is priced on top of this year's realised position; one in the next year is priced in a fresh
    year (its own exemption, no other gains assumed). Only lots at a gain, with an INR figure, and
    saving something are listed. An unavailable baseline values nothing.
    """
    if not baseline_available:
        return []
    rates = _rates(fx_rates)
    tax_profile = profile or TaxProfile()
    buckets = dict(realised_buckets or {})
    base = tax_from_buckets(buckets, tax_profile, carry_forward_rows)
    fresh_base = tax_from_buckets({}, tax_profile)
    this_fy = fy_label_for_date(as_of)

    found: list[WaitCandidate] = []
    for holding in holdings:
        price = current_prices.get(holding.holding_id)
        fx_rate = rates.get(holding.currency.upper())
        if price is None or fx_rate is None:
            continue
        spec = REGIME_SPECS[holding.regime]
        short_key = (holding.regime, SHORT_TERM)
        long_key = (holding.regime, LONG_TERM)
        for lot in holding.lots:
            if not _sellable_today(holding, lot, as_of):
                continue
            period = _holding_period(lot.acquired_at, as_of, spec)
            if period.is_long_term or not 1 <= period.days_to_long_term <= window_days:
                continue
            gain_native = (price - lot.cost_per_unit) * lot.quantity
            if gain_native <= ZERO:
                continue
            gain_inr = (gain_native * fx_rate).quantize(MONEY)

            today = tax_from_buckets(
                {**buckets, short_key: buckets.get(short_key, ZERO) + gain_inr},
                tax_profile,
                carry_forward_rows,
            )
            tax_today = today.total_tax_inr - base.total_tax_inr
            crosses = fy_label_for_date(period.long_term_from) != this_fy
            if crosses:
                later = tax_from_buckets({long_key: gain_inr}, tax_profile)
                tax_later = later.total_tax_inr - fresh_base.total_tax_inr
            else:
                later = tax_from_buckets(
                    {**buckets, long_key: buckets.get(long_key, ZERO) + gain_inr},
                    tax_profile,
                    carry_forward_rows,
                )
                tax_later = later.total_tax_inr - base.total_tax_inr
            saves = (tax_today - tax_later).quantize(MONEY)
            if saves <= ZERO:
                continue
            found.append(
                WaitCandidate(
                    holding_id=holding.holding_id,
                    symbol=holding.symbol,
                    lot_id=lot.lot_id,
                    quantity=lot.quantity,
                    regime=holding.regime,
                    gain_inr=gain_inr,
                    days_to_long_term=period.days_to_long_term,
                    long_term_from=period.long_term_from,
                    tax_if_sold_today_inr=tax_today.quantize(MONEY),
                    tax_if_sold_on_date_inr=tax_later.quantize(MONEY),
                    saves_inr=saves,
                    crosses_fy=crosses,
                )
            )
    found.sort(key=lambda c: (-c.saves_inr, c.symbol, c.lot_id or 0))
    return found


def exemption_headroom(
    holdings: list[HoldingSnapshot],
    current_prices: dict[int, Decimal],
    *,
    as_of: datetime,
    fx_rates: Mapping[str, Decimal] | None = None,
    realised_buckets: Mapping[tuple[RegimeType, str], Decimal] | None = None,
    profile: TaxProfile | None = None,
    carry_forward_rows: Sequence[CarryForwardRow] = (),
    baseline_available: bool = True,
) -> ExemptionPlan | None:
    """The unused Sec 112A exemption and the long-term Indian lots that would fill it, or ``None``.

    Unused = the exemption less what the year's estimate already applies (so it is net of set-off,
    and a loss cannot eat gains the exemption already makes tax-free). Lots are taken largest gain
    first; the last one may be part of a lot (units rounded down). ``None`` when nothing is left,
    nothing is eligible, or the baseline is unavailable.
    """
    if not baseline_available:
        return None
    rates = _rates(fx_rates)
    tax_profile = profile or TaxProfile()
    base = tax_from_buckets(dict(realised_buckets or {}), tax_profile, carry_forward_rows)
    spec = REGIME_SPECS[RegimeType.indian]
    cap = spec.ltcg_exemption_inr
    bucket = base.buckets.get(f"{RegimeType.indian}:{LONG_TERM}")
    used = bucket.exemption_applied if bucket is not None else ZERO
    unused = (cap - used).quantize(MONEY)
    if unused <= ZERO:
        return None

    eligible: list[tuple[HoldingSnapshot, LotSnapshot, Decimal]] = []
    for holding in holdings:
        price = current_prices.get(holding.holding_id)
        fx_rate = rates.get(holding.currency.upper())
        if holding.regime != RegimeType.indian or price is None or fx_rate is None:
            continue
        for lot in holding.lots:
            if not _sellable_today(holding, lot, as_of):
                continue
            if not _holding_period(lot.acquired_at, as_of, spec).is_long_term:
                continue
            gain_native = (price - lot.cost_per_unit) * lot.quantity
            if gain_native > ZERO:
                eligible.append((holding, lot, (gain_native * fx_rate).quantize(MONEY)))
    eligible.sort(key=lambda row: (-row[2], row[0].symbol, row[1].lot_id or 0))

    def _later_tax(gain: Decimal) -> Decimal:
        return capital_gains_tax(
            gain, rate=spec.ltcg_rate_pct, regime_cess=spec.cess_pct, slab=base.slab
        )

    remaining = unused
    lots: list[ExemptionLot] = []
    for holding, lot, gain_inr in eligible:
        if remaining <= ZERO:
            break
        if gain_inr <= remaining:
            quantity, gain = lot.quantity, gain_inr
        else:
            per_unit = gain_inr / lot.quantity
            quantity = (remaining / per_unit).quantize(_UNITS, rounding=ROUND_DOWN)
            if quantity <= ZERO:
                continue
            gain = (quantity * per_unit).quantize(MONEY)
        lots.append(
            ExemptionLot(
                holding_id=holding.holding_id,
                symbol=holding.symbol,
                lot_id=lot.lot_id,
                quantity=quantity,
                gain_inr=gain,
                tax_avoided_later_inr=_later_tax(gain),
            )
        )
        remaining -= gain
    if not lots:
        return None
    return ExemptionPlan(
        exemption_inr=cap,
        used_inr=used.quantize(MONEY),
        unused_inr=unused,
        lots=tuple(lots),
        fills_inr=sum((x.gain_inr for x in lots), ZERO),
        tax_avoided_later_inr=sum((x.tax_avoided_later_inr for x in lots), ZERO),
        deadline=parse_fy_label(fy_label_for_date(as_of))[1],
    )
