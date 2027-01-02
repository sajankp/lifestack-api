from collections.abc import Sequence
from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.currency import build_required_pairs, conversion_rate, effective_display_as_of
from app.core.exceptions import NotFoundError, ValidationError
from app.finance.account_service import AccountService
from app.finance.models import (
    FxRate,
    NetWorthSnapshot,
)
from app.finance.repository import (
    FinanceSettingRepository,
    FxRateRepository,
    NetWorthSnapshotRepository,
)
from app.finance.schemas import (
    NetWorthHistoryImportRequest,
    NetWorthHistoryImportResult,
    NetWorthHistoryRejectedRow,
)
from app.investing.performance_service import InvestingSummaryService, SummaryPrefetch
from app.investing.repository import CashBalanceRepository


class NetWorthService:
    def __init__(
        self,
        session: AsyncSession,
        account_service: AccountService,
        summary_service: InvestingSummaryService,
        cash_balance_repo: CashBalanceRepository,
        setting_repo: FinanceSettingRepository,
        fx_rate_repo: FxRateRepository,
        net_worth_snapshot_repo: NetWorthSnapshotRepository,
    ):
        self.session = session
        self.account_service = account_service
        self.summary_service = summary_service
        self.cash_balance_repo = cash_balance_repo
        self.setting_repo = setting_repo
        self.fx_rate_repo = fx_rate_repo
        self.net_worth_snapshot_repo = net_worth_snapshot_repo

    def _convert_to_reporting(
        self,
        amount: Decimal,
        currency: str,
        reporting_currency: str,
        fx_lookup: dict[tuple[str, str], FxRate],
    ) -> Decimal | None:
        """Convert *amount* into *reporting_currency* using the shared resolver.

        Uses ``app.core.currency.conversion_rate`` so the net-worth headline
        resolves rates exactly the way the investing/spending summary does
        (direct -> inverse -> cross-via-USD). The previous local two-tier
        lookup (direct -> inverse, else None) could not reach the cross leg
        because the FX lookup it was given only ever contained the
        (currency, reporting) and (reporting, currency) pairs -- so a
        balance in a currency with no direct pair to the reporting currency
        was reported as UNCONVERTIBLE here while the investing summary
        converted it, and the two screens disagreed.
        """
        currency = currency.upper()
        reporting_currency = reporting_currency.upper()
        if currency == reporting_currency:
            return amount
        rate = conversion_rate(currency, reporting_currency, fx_lookup)
        if rate is None:
            return None
        return amount * rate

    async def _compute_net_worth(self, workspace_id: int) -> tuple[dict, dict | None]:
        """Compute live net-worth components for a workspace.

        Returns the API response dict plus, when a total is computable, the
        fields needed to persist a NetWorthSnapshot (None otherwise). Shared by
        get_net_worth (opportunistic snapshot on read) and
        create_net_worth_snapshot (cron job) so the job doesn't depend on
        PortfolioSnapshot existing, which is only created on-demand and would
        otherwise cause the job to silently skip most workspaces.
        """
        accounts = await self.account_service.list_account_rows(workspace_id, limit=10000, offset=0)

        # Get reporting currency from workspace settings
        ws_settings = await self.setting_repo.get_by_workspace(workspace_id)
        reporting_currency: str | None = None
        if ws_settings and ws_settings.reporting_currency_code:
            reporting_currency = ws_settings.reporting_currency_code.upper()

        # Resolve per-account spending balances — brokerage accounts are excluded
        spending_accounts_list = [a for a in accounts if a.account_type != "brokerage"]
        raw_balances = await self.account_service.get_spending_balances_bulk(
            workspace_id, spending_accounts_list
        )

        # Per-(brokerage account, currency) investing cash for the breakdown table (spec-122)
        brokerage_by_id = {a.id: a for a in accounts if a.account_type == "brokerage"}
        all_cash_rows = await self.cash_balance_repo.get_derived_per_account_currency(
            workspace_id, accounts=accounts
        )
        cash_rows = [c for c in all_cash_rows if c.account_id in brokerage_by_id]

        # Build FX lookup covering both spending and investing cash currencies
        # -> reporting.
        #
        # build_required_pairs() also requests the (X, USD) / (USD, X) legs so
        # a currency with no direct pair to the reporting currency can still
        # be converted via USD. Requesting only the direct/inverse pairs left
        # the cross leg unreachable, which made this path report balances as
        # unconvertible while the investing summary converted them.
        fx_lookup: dict[tuple[str, str], FxRate] = {}
        fx_pairs: frozenset[tuple[str, str]] = frozenset()
        if reporting_currency:
            currencies = {b["currency_code"].upper() for b in raw_balances} | {
                c.currency.upper() for c in cash_rows
            }
            foreign = {c for c in currencies if c != reporting_currency}
            if foreign:
                pairs = sorted(build_required_pairs(sorted(foreign), reporting_currency))
                fx_lookup = await self.fx_rate_repo.get_latest_rates_for_pairs(
                    pairs, as_of=effective_display_as_of()
                )
                fx_pairs = frozenset(pairs)

        # Assemble spending account list and total
        spending_accounts = []
        spending_total = Decimal("0")
        spending_convertible = True
        # spec-091 / #182: track native-currency totals for balances that
        # couldn't convert, so a partial total can still be exposed alongside
        # which currencies were excluded from it.
        excluded_currency_totals: dict[str, Decimal] = {}
        for data in raw_balances:
            balance = data["spending_balance"]
            currency = data["currency_code"]
            balance_in_rc = None
            if reporting_currency:
                balance_in_rc = self._convert_to_reporting(
                    balance, currency, reporting_currency, fx_lookup
                )
                if balance_in_rc is None:
                    spending_convertible = False
                    excluded_currency_totals[currency] = (
                        excluded_currency_totals.get(currency, Decimal("0")) + balance
                    )
                else:
                    spending_total += balance_in_rc
            spending_accounts.append({
                "account_public_id": data["account_public_id"],
                "account_name": data["account_name"],
                "account_type": data["account_type"],
                "currency_code": currency,
                "balance": balance,
                "balance_in_reporting_currency": balance_in_rc,
            })

        # Get investing totals (already FX-converted to reporting currency by summary service).
        # The accounts, cash balances and reporting currency were already read
        # above, so they are handed over instead of being fetched a second
        # time by the summary (spec-118).
        investing_summary = await self.summary_service.get_summary(
            workspace_id,
            prefetch=SummaryPrefetch(
                accounts=accounts,
                cash_balances=all_cash_rows,
                reporting_currency=reporting_currency,
                fx_lookup=fx_lookup,
                fx_pairs=fx_pairs,
            ),
        )
        investing_cash = investing_summary.cash_total
        holdings_value = investing_summary.portfolio_value
        effective_reporting = reporting_currency or investing_summary.reporting_currency

        investing_total = None
        if investing_cash is not None and holdings_value is not None:
            investing_total = investing_cash + holdings_value

        # Build the per-account investing cash breakdown
        investing_accounts = []
        for cash in cash_rows:
            account = brokerage_by_id[cash.account_id]
            currency_code = cash.currency.upper()
            balance_in_rc = (
                self._convert_to_reporting(
                    cash.balance, currency_code, reporting_currency, fx_lookup
                )
                if reporting_currency
                else None
            )
            investing_accounts.append({
                "account_public_id": account.public_id,
                "account_name": account.name,
                "currency_code": currency_code,
                "balance": cash.balance,
                "balance_in_reporting_currency": balance_in_rc,
            })
        investing_accounts.sort(key=lambda a: (a["account_name"].lower(), a["currency_code"]))

        total_net_worth = None
        if spending_convertible and reporting_currency and investing_total is not None:
            total_net_worth = spending_total + investing_total

        # Determine valuation status
        has_any_data = bool(raw_balances) or investing_summary.holdings_count > 0
        if not has_any_data:
            valuation_status = "empty"
        elif total_net_worth is not None:
            valuation_status = "ok"
        elif not effective_reporting:
            valuation_status = "no_reporting_currency"
        else:
            valuation_status = "partial"

        # spec-091 / #182: expose a partial total on `partial` status instead
        # of only "—" — spending_total already holds the convertible-only sum
        # in that branch (it just wasn't surfaced before).
        spending_total_partial = None
        total_net_worth_partial = None
        if valuation_status == "partial" and reporting_currency:
            spending_total_partial = spending_total
            if investing_total is not None:
                total_net_worth_partial = spending_total_partial + investing_total

        res = {
            "reporting_currency": effective_reporting,
            "spending_accounts": spending_accounts,
            "spending_total": spending_total
            if (spending_convertible and reporting_currency)
            else None,
            "spending_total_partial": spending_total_partial,
            "total_net_worth_partial": total_net_worth_partial,
            "excluded_currencies": [
                {"currency_code": currency, "total_balance": str(total.quantize(Decimal("0.01")))}
                for currency, total in sorted(excluded_currency_totals.items())
            ],
            "investing_accounts": investing_accounts,
            "investing_cash_total": investing_cash,
            "holdings_value": holdings_value,
            "investing_total": investing_total,
            "total_net_worth": total_net_worth,
            "valuation_status": valuation_status,
            "fx_as_of": investing_summary.fx_as_of,
        }

        # Snapshot fields, populated only when a total is computable
        snapshot_fields: dict | None = None
        if total_net_worth is not None and reporting_currency and spending_convertible:
            # Construct dictionary of rate strings for used currencies
            used_currencies = sorted(
                {b["currency_code"].upper() for b in raw_balances}
                | {c.currency.upper() for c in cash_rows}
            )
            rates_used = {}
            for curr in used_currencies:
                if curr == reporting_currency:
                    continue
                rate = self._convert_to_reporting(
                    Decimal("1.0"), curr, reporting_currency, fx_lookup
                )
                if rate is not None:
                    rates_used[curr] = str(rate)

            snapshot_fields = {
                "reporting_currency": reporting_currency,
                "holdings_value": holdings_value,
                "investing_cash": investing_cash,
                "spending_cash": spending_total,
                "total_net_worth": total_net_worth,
                "fx_rates_used": rates_used,
            }

        return res, snapshot_fields

    async def get_net_worth(self, workspace_id: int) -> dict:
        res, snapshot_fields = await self._compute_net_worth(workspace_id)

        # Opportunistic current-day snapshot upsert
        if snapshot_fields is not None:
            today_date = datetime.now(UTC).date()
            snapshot = NetWorthSnapshot(
                workspace_id=workspace_id, snapshot_date=today_date, **snapshot_fields
            )
            await self.net_worth_snapshot_repo.upsert(snapshot)
            await self.session.flush()

        return res

    async def create_net_worth_snapshot(self, workspace_id: int, snapshot_date: date) -> None:
        """Create or update a net worth snapshot for a workspace.

        Valuations are always computed live (current holdings prices, cash
        balances, and FX rates) via the same path as get_net_worth, so this is
        only meaningful when snapshot_date is today — which is how the daily
        cron job calls it. It intentionally does not depend on PortfolioSnapshot,
        which is only created on-demand and would otherwise cause the job to
        silently skip most workspaces, including any with no investing accounts.
        """
        _res, snapshot_fields = await self._compute_net_worth(workspace_id)
        if snapshot_fields is None:
            return

        snapshot = NetWorthSnapshot(
            workspace_id=workspace_id, snapshot_date=snapshot_date, **snapshot_fields
        )
        await self.net_worth_snapshot_repo.upsert(snapshot)
        await self.session.flush()

    async def get_history(
        self, workspace_id: int, from_date: date, to_date: date
    ) -> Sequence[NetWorthSnapshot]:
        return await self.net_worth_snapshot_repo.get_history(workspace_id, from_date, to_date)

    async def import_backfill_points(
        self, workspace_id: int, request: NetWorthHistoryImportRequest
    ) -> NetWorthHistoryImportResult:
        """User net-worth backfill points (spec-072). INV-2: only accepted
        for dates strictly before the workspace's earliest live snapshot (or
        before today when none exists) -- this makes "live wins" structural:
        the daily job can never collide with a user row on the unique
        constraint. Components are all-or-none per row."""
        imported = 0
        skipped = 0
        rejected: list[NetWorthHistoryRejectedRow] = []

        earliest_live = await self.net_worth_snapshot_repo.get_earliest_live_date(workspace_id)
        boundary = earliest_live if earliest_live is not None else datetime.now(UTC).date()

        for idx, row in enumerate(request.rows):
            try:
                if row.date >= boundary:
                    rejected.append(
                        NetWorthHistoryRejectedRow(
                            row=idx,
                            reason=(
                                "date_not_backfill: on or after the earliest live "
                                "snapshot date; user points only fill dates strictly "
                                "before live history begins"
                            ),
                        )
                    )
                    continue

                components = [row.holdings_value, row.investing_cash, row.spending_cash]
                given = [c for c in components if c is not None]
                if given and len(given) != 3:
                    rejected.append(
                        NetWorthHistoryRejectedRow(
                            row=idx, reason="components must be all given or all omitted"
                        )
                    )
                    continue
                if len(given) == 3:
                    total_check = (
                        (row.holdings_value or Decimal("0"))
                        + (row.investing_cash or Decimal("0"))
                        + (row.spending_cash or Decimal("0"))
                    )
                    if total_check != row.total_net_worth:
                        rejected.append(
                            NetWorthHistoryRejectedRow(
                                row=idx,
                                reason="total_net_worth does not equal the sum of components",
                            )
                        )
                        continue

                existing = await self.net_worth_snapshot_repo.get_for_date(workspace_id, row.date)
                if (
                    existing is not None
                    and existing.source == "user_provided"
                    and existing.total_net_worth == row.total_net_worth
                    and existing.holdings_value == row.holdings_value
                    and existing.investing_cash == row.investing_cash
                    and existing.spending_cash == row.spending_cash
                ):
                    skipped += 1
                    continue

                snapshot = NetWorthSnapshot(
                    workspace_id=workspace_id,
                    snapshot_date=row.date,
                    reporting_currency=row.reporting_currency,
                    holdings_value=row.holdings_value,
                    investing_cash=row.investing_cash,
                    spending_cash=row.spending_cash,
                    total_net_worth=row.total_net_worth,
                    fx_rates_used={},
                    source="user_provided",
                )
                await self.net_worth_snapshot_repo.create_user_point(snapshot, existing=existing)
                imported += 1
            except ValidationError as exc:
                rejected.append(NetWorthHistoryRejectedRow(row=idx, reason=str(exc.detail)))

        return NetWorthHistoryImportResult(imported=imported, skipped=skipped, rejected=rejected)

    async def list_user_points(
        self, workspace_id: int, limit: int = 200, offset: int = 0
    ) -> tuple[Sequence[NetWorthSnapshot], int]:
        return await self.net_worth_snapshot_repo.list_user_points(workspace_id, limit, offset)

    async def delete_user_point(self, workspace_id: int, point_id: int) -> None:
        row = await self.net_worth_snapshot_repo.get_user_point_by_id(workspace_id, point_id)
        if row is None:
            raise NotFoundError(detail=f"User-provided net-worth point {point_id} not found")
        await self.net_worth_snapshot_repo.delete_user_point(row)
