"""Net worth / investments change over a period, with new money split out (spec-115 §2.4).

The question the owner asks of a week is "did it grow or did I just put money in?". Snapshot
end − start answers the first half only, so a SIP week looks like a great return. This service
splits the change:

* net worth: ``saved`` (income − expense) vs. ``markets_and_other`` (the remainder: market moves,
  FX on cash, manual balance edits, fees);
* investments: ``new_money`` (transfers across the brokerage boundary) vs. ``growth`` (the
  remainder: price moves, dividends, fees; buys and sells inside a brokerage are neutral).

Cost: two snapshot reads, one transactions aggregate and one transfers query, plus FX rate
lookups. It never calls the investing analytics services (the prod VM has 1 GB).
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.core.currency import build_required_pairs, conversion_rate, effective_display_as_of
from app.finance.models import NetWorthSnapshot
from app.finance.repository import (
    FxRateRepository,
    NetWorthSnapshotRepository,
    PeriodChangeRepository,
)
from app.finance.schemas import (
    PeriodChangeInvestments,
    PeriodChangeNetWorth,
    PeriodChangeResponse,
)

PERIOD_DAYS: dict[str, int] = {"day": 1, "week": 7, "month": 30, "year": 365}
MAX_RANGE_DAYS = 400


def _utcnow() -> datetime:
    return datetime.now(UTC)


def resolve_period_window(
    *, period: str, tz_name: str | None, now: datetime | None = None
) -> tuple[date, date]:
    """``(start, end)`` for a named period: end is today in the user's timezone (UTC if the zone is
    missing or unknown) and start is end − 1 / 7 / 30 / 365 days."""
    now = now or _utcnow()
    try:
        tz = ZoneInfo(tz_name) if tz_name else UTC
    except ZoneInfoNotFoundError:
        tz = UTC
    end = now.astimezone(tz).date()
    return end - timedelta(days=PERIOD_DAYS[period]), end


class PeriodChangeService:
    def __init__(
        self,
        snapshot_repo: NetWorthSnapshotRepository,
        change_repo: PeriodChangeRepository,
        fx_rate_repo: FxRateRepository,
    ):
        self.snapshot_repo = snapshot_repo
        self.change_repo = change_repo
        self.fx_rate_repo = fx_rate_repo
        self._rate_cache: dict[tuple[str, str, date], Decimal | None] = {}

    async def get_change(self, workspace_id: int, start: date, end: date) -> PeriodChangeResponse:
        start_snap = await self.snapshot_repo.get_latest_on_or_before(workspace_id, start)
        end_snap = await self.snapshot_repo.get_latest_on_or_before(workspace_id, end)
        if (
            start_snap is None
            or end_snap is None
            or start_snap.reporting_currency != end_snap.reporting_currency
            # Both dates resolved to the same (older) snapshot: nothing was recorded inside the
            # period, and reporting "no change" would be a lie.
            or (start_snap.id == end_snap.id and start < end)
        ):
            return PeriodChangeResponse(
                status="unavailable",
                start_date=start,
                end_date=end,
                currency=None,
                net_worth=PeriodChangeNetWorth(),
                investments=PeriodChangeInvestments(),
            )

        currency = end_snap.reporting_currency.upper()
        # The flows must cover exactly the span the two snapshots cover, or the split would not
        # add up to the change: use the dates of the snapshots actually found.
        after, through = start_snap.snapshot_date, end_snap.snapshot_date

        nw_change = end_snap.total_net_worth - start_snap.total_net_worth
        saved = await self._saved(workspace_id, after, through, currency)
        net_worth = PeriodChangeNetWorth(
            start=start_snap.total_net_worth,
            end=end_snap.total_net_worth,
            change=nw_change,
            saved=saved,
            markets_and_other=None if saved is None else nw_change - saved,
        )

        investments = PeriodChangeInvestments()
        start_value = self._investment_value(start_snap)
        end_value = self._investment_value(end_snap)
        if start_value is not None and end_value is not None:
            inv_change = end_value - start_value
            new_money = await self._new_money(workspace_id, after, through, currency)
            investments = PeriodChangeInvestments(
                start=start_value,
                end=end_value,
                change=inv_change,
                new_money=new_money,
                growth=None if new_money is None else inv_change - new_money,
            )

        complete = (
            net_worth.saved is not None
            and investments.change is not None
            and investments.new_money is not None
        )
        return PeriodChangeResponse(
            status="complete" if complete else "partial",
            start_date=start,
            end_date=end,
            currency=currency,
            net_worth=net_worth,
            investments=investments,
        )

    @staticmethod
    def _investment_value(snapshot: NetWorthSnapshot) -> Decimal | None:
        """Holdings + brokerage cash. A user-provided bare-total point has no components."""
        if snapshot.holdings_value is None or snapshot.investing_cash is None:
            return None
        return snapshot.holdings_value + snapshot.investing_cash

    async def _rate(self, source: str | None, reporting: str, on: date) -> Decimal | None:
        """Display-rate conversion (the previous day's close, the net-worth headline's rule)."""
        if source is None:
            return None
        source = source.upper()
        if source == reporting:
            return Decimal("1")
        key = (source, reporting, on)
        if key not in self._rate_cache:
            reference = datetime.combine(on, time.min, tzinfo=UTC)
            lookup = await self.fx_rate_repo.get_latest_rates_for_pairs(
                sorted(build_required_pairs([source], reporting)),
                as_of=effective_display_as_of(reference),
            )
            self._rate_cache[key] = conversion_rate(source, reporting, lookup)
        return self._rate_cache[key]

    async def _saved(
        self, workspace_id: int, after: date, through: date, reporting: str
    ) -> Decimal | None:
        """Income − expense in ``(after, through]``, at the period-end display rate. ``None`` when
        any amount cannot be converted: a wrong split is worse than none."""
        total = Decimal("0")
        for kind, currency, amount in await self.change_repo.cashflow_totals(
            workspace_id, after, through
        ):
            rate = await self._rate(currency, reporting, through)
            if rate is None:
                return None
            total += (amount if kind == "income" else -amount) * rate
        return total

    async def _new_money(
        self, workspace_id: int, after: date, through: date, reporting: str
    ) -> Decimal | None:
        """Money moved into brokerage accounts (received amount) minus money moved out (gross),
        each converted at its own transfer date."""
        total = Decimal("0")
        for transfer in await self.change_repo.brokerage_boundary_transfers(
            workspace_id, after, through
        ):
            rate = await self._rate(transfer.currency, reporting, transfer.occurred_at.date())
            if rate is None:
                return None
            total += (transfer.amount if transfer.direction == "in" else -transfer.amount) * rate
        return total
