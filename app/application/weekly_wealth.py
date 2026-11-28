"""Text of the Saturday weekly net-worth push (spec-115 §2.5)."""

from __future__ import annotations

from decimal import Decimal

from app.core.currency import format_money
from app.finance.schemas import PeriodChangeResponse


def _direction(change: Decimal, currency: str) -> str:
    if change > 0:
        return f"up {format_money(change, currency)}"
    if change < 0:
        return f"down {format_money(abs(change), currency)}"
    return "unchanged"


def build_weekly_wealth_body(change: PeriodChangeResponse) -> str:
    """Complete case: totals plus the split (saved vs markets & other, new money vs growth).
    Partial case: totals only: a split that cannot be trusted is not shown. Callers do not pass
    ``unavailable`` results (they write no notification)."""
    currency = change.currency or "USD"
    complete = change.status == "complete"
    net_worth, investments = change.net_worth, change.investments

    sentences: list[str] = []
    if net_worth.end is not None and net_worth.change is not None:
        text = (
            f"Net worth {format_money(net_worth.end, currency, abbreviate=True)}, "
            f"{_direction(net_worth.change, currency)} this week"
        )
        if complete and net_worth.saved is not None and net_worth.markets_and_other is not None:
            text += (
                f" ({format_money(net_worth.saved, currency)} saved, "
                f"{format_money(net_worth.markets_and_other, currency)} markets & other)"
            )
        sentences.append(text + ".")
    if investments.change is not None:
        text = f"Investments {_direction(investments.change, currency)}"
        if complete and investments.new_money is not None and investments.growth is not None:
            text += (
                f": {format_money(investments.new_money, currency)} new money, "
                f"{format_money(investments.growth, currency)} growth"
            )
        sentences.append(text + ".")
    return " ".join(sentences)
