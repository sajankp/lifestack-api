"""JSON shapes of the read-only tax what-if tools (spec-106).

Money, quantities and rates are Decimal *strings*. Dates are ISO calendar
days in the user's timezone; internal database ids are never exposed.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from app.investing.tax.fy import parse_fy_label
from app.investing.tax.regime import REGIMES
from app.investing.tax_whatif_service import (
    FxInfo,
    HarvestReport,
    HoldingContext,
    LotListing,
    OpportunitiesReport,
    PriceInfo,
    SimulationOutcome,
    TaxDatesReport,
)

DISCLAIMER = (
    "This is an estimate, not a filing-ready liability. It ignores prior-year "
    "losses, advance tax and your full income tax computation; verify with your CA."
)


def _s(value: Decimal | None) -> str | None:
    return str(value) if value is not None else None


def _day(value: datetime | date | None) -> str | None:
    if value is None:
        return None
    return (value.date() if isinstance(value, datetime) else value).isoformat()


def holding_block(context: HoldingContext) -> dict[str, Any]:
    snap = context.snapshot
    spec = REGIMES[snap.regime]
    return {
        "holding_id": str(context.holding.public_id),
        "symbol": snap.symbol,
        "account_id": snap.account_id,
        "account_name": snap.account_name,
        "currency": snap.currency,
        "holding_quantity": str(context.holding.quantity),
        "open_lots_quantity": str(context.lots_quantity),
        "lock_in_months": snap.lock_in_months,
        "regime": {
            "type": str(snap.regime),
            "label": spec.label,
            "classified_by": snap.regime_source,
            "detail": context.regime_detail,
            "long_term_after_months": spec.ltcg_holding_months,
        },
    }


def price_block(price: PriceInfo | None) -> dict[str, Any] | None:
    if price is None:
        return None
    return {
        "unit_price": str(price.unit_price),
        "price_date": price.price_date.isoformat(),
        "source": price.source,
        "age_days": price.age_days,
        "is_stale": price.is_stale,
    }


def fx_block(fx: FxInfo | None) -> dict[str, Any] | None:
    if fx is None:
        return None
    return {
        "currency": fx.currency,
        "rate_to_inr": str(fx.rate),
        "as_of": fx.as_of.isoformat() if fx.as_of else None,
        "source": fx.source,
    }


def lot_listing_response(listing: LotListing) -> dict[str, Any]:
    """``list_tax_lots``: open lots with their holding-period countdown."""
    lots = []
    for position, view in enumerate(listing.lots, start=1):
        lots.append({
            "fifo_position": position,
            "acquired_date": _day(view.acquired_at),
            "quantity": str(view.quantity),
            "cost_per_unit": str(view.cost_per_unit),
            "cost_total": str((view.quantity * view.cost_per_unit).quantize(Decimal("0.01"))),
            "holding_months": view.holding_months,
            "is_long_term": view.is_long_term,
            "days_to_long_term": view.days_to_long_term,
            "long_term_from": view.long_term_from.isoformat(),
            "unrealised_pnl_native": _s(view.unrealised_pnl_native),
            "unrealised_pnl_inr": _s(view.unrealised_pnl_inr),
            "is_locked": view.is_locked,
            "locked_until": _day(view.locked_until),
        })
    return {
        "status": "success",
        "as_of": listing.as_of.isoformat(),
        "timezone": listing.timezone,
        "holding": holding_block(listing.context),
        "lot_count": len(lots),
        "lots": lots,
        "current_price": price_block(listing.price),
        "fx": fx_block(listing.fx),
        "warnings": listing.warnings,
        "notes": [
            "Lots are FIFO (oldest first), as recorded from buy orders; cost per unit "
            "includes buy-side fees (Sec 48).",
            "Long-term needs a holding period of MORE than the threshold, so "
            "days_to_long_term counts to the day after the anniversary.",
        ],
    }


def simulation_response(outcome: SimulationOutcome) -> dict[str, Any]:
    """``simulate_sale``: lots consumed, gains, FX and incremental tax."""
    sim = outcome.simulation
    tz_name = outcome.timezone
    lots = []
    for position, lot in enumerate(sim.consumed_lots, start=1):
        lots.append({
            "fifo_position": position,
            "acquired_date": _day(lot.acquired_at),
            "quantity": str(lot.quantity),
            "cost_per_unit": str(lot.cost_per_unit),
            "sale_price_per_unit": str(lot.sale_price_per_unit),
            "gain_native": str(lot.gain_native),
            "sell_fees_native": str(lot.fees_native),
            "gain_inr": _s(lot.gain_inr),
            "is_long_term": lot.is_long_term,
            "holding_months": lot.holding_months,
            "days_to_long_term": lot.days_to_long_term,
            "long_term_from": _day(lot.long_term_from),
        })
    fx = (
        {
            "month": f"{sim.sale_date.year:04d}-{sim.sale_date.month:02d}",
            "specified_date": outcome.specified_fx_date.isoformat(),
            "currency": sim.currency,
            "rate_to_inr": str(sim.fx_rate),
            "source": sim.fx_source,
        }
        if sim.fx_rate is not None
        else None
    )
    tax = None
    if sim.tax_inr is not None:
        tax = {
            "incremental_tax_inr": str(sim.tax_inr),
            "fy_tax_before_inr": _s(sim.tax_before_inr),
            "fy_tax_after_inr": _s(sim.tax_after_inr),
            "realised_lots_in_fy": sim.fy_realised_lots,
            "realised_gain_in_fy_inr": _s(sim.fy_realised_gain_inr),
            "realised_ltcg_in_fy_inr": _s(sim.fy_realised_ltcg_inr),
            "ltcg_exemption_remaining_inr": _s(sim.ltcg_exemption_remaining_inr),
            "ltcg_exemption_used_by_sale_inr": _s(sim.ltcg_exemption_used_inr),
        }
    response: dict[str, Any] = {
        "status": sim.status,
        "message": sim.message,
        "timezone": tz_name,
        "holding": holding_block(outcome.context),
        "sale": {
            "date": sim.sale_date.date().isoformat(),
            "fy": sim.fy_label,
            "quantity_requested": str(sim.quantity_sold),
            "quantity_consumed": str(sim.quantity_consumed),
            "quantity_locked": str(sim.units_locked),
            "locked_until": _day(sim.locked_until),
            "price_per_unit": str(sim.sale_price),
            "sell_fees": str(outcome.sell_fees),
            "currency": sim.currency,
        },
        "lots": lots,
        "gains": {
            "gain_native": str(sim.gain_native),
            "ltcg_native": str(sim.ltcg_gain_native),
            "stcg_native": str(sim.stcg_gain_native),
            "gain_inr": _s(sim.gain_inr),
        },
        "fx": fx,
        "tax": tax,
        "assumptions": sim.assumptions,
        "warnings": outcome.warnings,
        "disclaimer": DISCLAIMER,
    }
    if sim.status == "missing_fx_rate":
        response["missing_fx_rates"] = [
            {
                "month": f"{sim.sale_date.year:04d}-{sim.sale_date.month:02d}",
                "currency": sim.currency,
                "specified_date": outcome.specified_fx_date.isoformat(),
            }
        ]
    return response


def harvest_response(report: HarvestReport, limit: int) -> dict[str, Any]:
    """``harvest_candidates``: unrealised-loss lots ranked by the tax saved this year."""
    shown = report.rows[:limit]
    candidates = []
    for rank, row in enumerate(shown, start=1):
        c = row.candidate
        snap = row.context.snapshot
        candidates.append({
            "rank": rank,
            "holding_id": str(row.context.holding.public_id),
            "symbol": c.symbol,
            "account_name": snap.account_name,
            "currency": snap.currency,
            "regime": str(c.regime),
            "fifo_position": row.fifo_position,
            "acquired_date": row.acquired_on.isoformat(),
            "quantity": str(c.quantity),
            "cost_per_unit": str(c.cost_per_unit),
            "current_price": str(c.current_price),
            "price_date": row.price.price_date.isoformat(),
            "price_source": row.price.source,
            "price_is_stale": row.price.is_stale,
            "unrealised_loss_native": str(c.unrealised_loss_native),
            "is_long_term": c.is_long_term,
            "rate_percent": (_s(c.rate_pct * Decimal("100")) if c.rate_pct is not None else None),
            "tax_saved_native": _s(c.tax_saved_native),
            "tax_saved_inr": _s(c.tax_saved_inr),
            # spec-114: the saving is the engine diff, and a loss no gain can absorb is banked.
            "saves_now_inr": _s(c.saves_now_inr),
            "adds_to_carry_forward_inr": _s(c.adds_to_carry_forward_inr),
            "reason": c.reason,
        })
    return {
        "status": "success",
        "as_of": report.as_of.isoformat(),
        "timezone": report.timezone,
        "holdings_considered": report.holdings_considered,
        "candidate_count": len(report.rows),
        "returned": len(candidates),
        "candidates": candidates,
        "skipped_holdings": report.skipped,
        "fx_rates": [fx_block(f) for f in report.fx_rates],
        "missing_fx_currencies": report.missing_fx_currencies,
        "warnings": report.warnings,
        "assumptions": [
            "saves_now_inr is the drop in this year's estimated tax if that FIFO slice of the holding "
            "is sold now: lots within a holding are evaluated cumulatively in FIFO order (selling a "
            "later lot sells all earlier sellable lots first, so earlier gains/losses are included; "
            "a later loss lot is only offered when the combined FIFO sale is a net loss). Losses are "
            "set off against the highest-taxed gain first (a long-term loss only against long-term "
            "gains), after any recorded brought-forward losses; surcharge, cess and the ₹1.25 lakh "
            "Sec 112A exemption are included. Foreign short-term gains use your slab (or "
            "stcg_rate_percent if you pass one).",
            "Each candidate is valued on its own against the year so far. Selling across multiple "
            "holdings together saves less than the sum when they compete for the same gains.",
            "A loss that saves nothing now (no gain can absorb it) is shown in "
            "adds_to_carry_forward_inr instead; it only carries forward if the return is filed on "
            "time.",
            "Unrealised losses use the latest stored price (price_date shown); INR values use "
            "the latest stored market rate, not the Rule 115 rate.",
        ],
        "disclaimer": DISCLAIMER,
    }


# --------------------------------------------------------------------------- #
# Ways to pay less (spec-113 §5.4)
# --------------------------------------------------------------------------- #


def _inr(value: Decimal) -> str:
    return f"₹{value:,.2f}"


def _qty(value: Decimal) -> str:
    return f"{value.normalize():f}"


def _long_date(value: date) -> str:
    return f"{value.day} {value.strftime('%b %Y')}"


def opportunities_response(report: OpportunitiesReport) -> dict[str, Any]:
    """``GET /investing/tax/opportunities``: one list, ranked by what each saves this year.

    Savings that land this financial year come first, largest first; the exemption saves tax in
    *later* years, so it follows and is tagged ``timing: later_years``.
    """
    fy_end = parse_fy_label(report.fy_label)[1]
    items: list[dict[str, Any]] = []

    for row in report.harvest:
        c = row.candidate
        saves = c.saves_now_inr or Decimal("0")
        items.append({
            "kind": "harvest_loss",
            "timing": "this_fy",
            "saves_inr": str(saves),
            "symbol": c.symbol,
            "account_name": row.context.snapshot.account_name,
            "holding_id": str(row.context.holding.public_id),
            "quantity": _qty(c.quantity),
            "headline": f"Sell {_qty(c.quantity)} {c.symbol} to book a loss",
            "detail": c.reason,
            "adds_to_carry_forward_inr": _s(c.adds_to_carry_forward_inr),
            "act_by": fy_end.isoformat(),
        })

    for wait, context in report.waits:
        snap = context.snapshot
        detail = (
            f"Selling {_qty(wait.quantity)} {wait.symbol} today is taxed as short-term "
            f"(about {_inr(wait.tax_if_sold_today_inr)}). From {_long_date(wait.long_term_from)} "
            f"it is long-term (about {_inr(wait.tax_if_sold_on_date_inr)}). "
            f"Waiting saves about {_inr(wait.saves_inr)}."
        )
        if wait.crosses_fy:
            detail += (
                " That date is in the next financial year, so the later figure assumes no other "
                "gains that year."
            )
        items.append({
            "kind": "wait_for_long_term",
            "timing": "this_fy",
            "saves_inr": str(wait.saves_inr),
            "symbol": wait.symbol,
            "account_name": snap.account_name,
            "holding_id": str(context.holding.public_id),
            "quantity": _qty(wait.quantity),
            "headline": f"Hold {wait.symbol} until {_long_date(wait.long_term_from)}",
            "detail": detail,
            "wait_until": wait.long_term_from.isoformat(),
            "days_to_long_term": wait.days_to_long_term,
            "gain_inr": str(wait.gain_inr),
            "tax_if_sold_today_inr": str(wait.tax_if_sold_today_inr),
            "tax_if_sold_on_date_inr": str(wait.tax_if_sold_on_date_inr),
            "crosses_fy": wait.crosses_fy,
            "act_by": wait.long_term_from.isoformat(),
        })

    this_fy = sorted(items, key=lambda i: (-Decimal(i["saves_inr"]), i["symbol"]))
    total_this_fy = sum((Decimal(i["saves_inr"]) for i in this_fy), Decimal("0"))

    plan = report.exemption
    if plan is not None:
        lots = []
        for lot in plan.lots:
            ctx = report.exemption_contexts.get(lot.holding_id)
            lots.append({
                "symbol": lot.symbol,
                "account_name": ctx.snapshot.account_name if ctx else "",
                "holding_id": str(ctx.holding.public_id) if ctx else None,
                "quantity": _qty(lot.quantity),
                "gain_inr": str(lot.gain_inr),
                "tax_avoided_later_inr": str(lot.tax_avoided_later_inr),
            })
        this_fy.append({
            "kind": "use_exemption",
            "timing": "later_years",
            "saves_inr": str(plan.tax_avoided_later_inr),
            "symbol": "",
            "headline": "Use your tax-free allowance",
            "detail": (
                f"{_inr(plan.unused_inr)} of this year's {_inr(plan.exemption_inr)} tax-free "
                f"allowance on long-term Indian gains is unused, and it does not carry over past "
                f"{_long_date(plan.deadline)}. Selling the holdings below books about "
                f"{_inr(plan.fills_inr)} of gain without tax now; the same gain would otherwise "
                f"be taxed at about {_inr(plan.tax_avoided_later_inr)} later."
            ),
            "exemption_inr": str(plan.exemption_inr),
            "used_inr": str(plan.used_inr),
            "unused_inr": str(plan.unused_inr),
            "fills_inr": str(plan.fills_inr),
            "lots": lots,
            "act_by": plan.deadline.isoformat(),
        })

    return {
        "status": report.baseline_status,
        "as_of": report.as_of.isoformat(),
        "fy": report.fy_label,
        "timezone": report.timezone,
        "total_saves_this_fy_inr": str(total_this_fy),
        "opportunities": this_fy,
        "warnings": report.warnings,
        "disclaimer": DISCLAIMER,
    }


# --------------------------------------------------------------------------- #
# Tax dates (spec-113 §5.4)
# --------------------------------------------------------------------------- #


def _native(amount: Decimal, currency: str) -> str:
    return f"{currency} {amount:,.2f}"


def tax_dates_response(report: TaxDatesReport) -> dict[str, Any]:
    """``GET /investing/tax/dates``: every upcoming date in one list, nearest first.

    Each item is ``{kind, date, days_until, headline, detail, estimate}`` plus kind-specific
    figures. ``estimate`` is true wherever the figure rests on the app's own data (advance tax is
    the capital-gains estimate only; no advance tax payments are recorded).
    """
    today = report.as_of
    items: list[dict[str, Any]] = []

    for due in report.advance:
        items.append({
            "kind": "advance_tax",
            "date": due.due_on.isoformat(),
            "days_until": (due.due_on - today).days,
            "headline": f"Advance tax due {_long_date(due.due_on)}",
            "detail": (
                f"About {_inr(due.outstanding_inr)} of this year's estimated capital-gains tax "
                f"({due.cumulative_pct:.0f}% of {_inr(report.total_tax_inr or Decimal('0'))}) "
                f"should be paid by then; this instalment alone is about "
                f"{_inr(due.instalment_inr)}. No advance tax payments are recorded in the app, "
                "so nothing has been deducted."
            ),
            "estimate": True,
            "cumulative_pct": str(due.cumulative_pct),
            "cumulative_inr": str(due.cumulative_inr),
            "instalment_inr": str(due.instalment_inr),
            "outstanding_inr": str(due.outstanding_inr),
        })

    for mark, account_name in report.lrs:
        where = f" in {account_name}" if account_name else ""
        items.append({
            "kind": "lrs_repatriation",
            "date": mark.repatriate_by.isoformat(),
            "days_until": (mark.repatriate_by - today).days,
            "headline": f"Foreign sale proceeds: act by {_long_date(mark.repatriate_by)}",
            "detail": (
                f"{_native(mark.unreinvested_native, mark.currency)} of the "
                f"{_native(mark.proceeds_native, mark.currency)} from your {_long_date(mark.sold_on)} "
                f"sale{where} has not been reinvested there. Proceeds not reinvested within "
                "180 days should be brought back to India."
            ),
            "estimate": True,
            "sold_on": mark.sold_on.isoformat(),
            "account_name": account_name,
            "currency": mark.currency,
            "proceeds_native": str(mark.proceeds_native),
            "unreinvested_native": str(mark.unreinvested_native),
        })

    for lt in report.long_term:
        items.append({
            "kind": "long_term",
            "date": lt.long_term_from.isoformat(),
            "days_until": lt.days_until,
            "headline": f"{lt.symbol} turns long-term {_long_date(lt.long_term_from)}",
            "detail": (
                f"{_qty(lt.quantity)} units of {lt.symbol} become long-term from "
                f"{_long_date(lt.long_term_from)}; a sale before then is taxed as short-term."
            ),
            "estimate": False,
            "symbol": lt.symbol,
            "quantity": _qty(lt.quantity),
        })

    for unlock in report.lock_in:
        items.append({
            "kind": "lock_in_end",
            "date": unlock.unlocks_on.isoformat(),
            "days_until": unlock.days_until,
            "headline": f"{unlock.symbol} unlocks {_long_date(unlock.unlocks_on)}",
            "detail": (
                f"{_qty(unlock.quantity)} units of {unlock.symbol} come out of their lock-in on "
                f"{_long_date(unlock.unlocks_on)}."
            ),
            "estimate": False,
            "symbol": unlock.symbol,
            "quantity": _qty(unlock.quantity),
        })

    items.sort(key=lambda i: (i["date"], i["kind"], i.get("symbol", "")))
    return {
        "status": report.baseline_status,
        "as_of": today.isoformat(),
        "fy": report.fy_label,
        "timezone": report.timezone,
        "horizon_days": report.horizon_days,
        "estimated_tax_inr": _s(report.total_tax_inr),
        "dates": items,
        "warnings": report.warnings,
        "disclaimer": DISCLAIMER,
    }
