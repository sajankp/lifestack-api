import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    pass

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.currency import (
    build_required_pairs as _build_required_pairs,
)
from app.core.currency import (
    convert_amount as _convert_amount,
)
from app.core.currency import (
    effective_display_as_of,
)
from app.core.currency import (
    fx_rates_used as _fx_rates_used,
)
from app.core.exceptions import ForbiddenError, NotFoundError, ValidationError
from app.core.pagination import DEFAULT_LIMIT
from app.finance.models import FxRate
from app.finance.repository import (
    FinanceSettingRepository,
    FxRateRepository,
)
from app.investing.models import (
    Company,
    InstrumentConstituent,
    InstrumentType,
    PortfolioReport,
)
from app.investing.repository import (
    CompanyRepository,
    HoldingPriceRepository,
    HoldingRepository,
    InstrumentConstituentRepository,
    InstrumentRepository,
    PortfolioReportRepository,
)
from app.investing.schemas import (
    ExposureAnalyticsResponse,
    ExposureCompanyRow,
    InstrumentConstituentCreate,
    InstrumentConstituentResponse,
    InstrumentConstituentUpsert,
    OverlapAnalyticsResponse,
    OverlapRow,
)
from app.investing.sectors import OTHER_NOT_ITEMISED, normalise_sector, sector_key
from app.investing.theme_service import ThemeExposureService


class ConstituentService:
    def __init__(
        self,
        instrument_repo: InstrumentRepository,
        company_repo: CompanyRepository,
        constituent_repo: InstrumentConstituentRepository,
    ):
        self.instrument_repo = instrument_repo
        self.company_repo = company_repo
        self.constituent_repo = constituent_repo

    async def upsert_constituents(
        self,
        workspace_id: int,
        instrument_public_id: uuid.UUID,
        payload: InstrumentConstituentUpsert,
    ) -> Sequence[InstrumentConstituent]:
        instrument = await self.instrument_repo.get_by_public_id(workspace_id, instrument_public_id)
        if instrument is None:
            raise NotFoundError(detail=f"Instrument '{instrument_public_id}' not found")
        if instrument.workspace_id != workspace_id:
            owner = (
                "the platform (global security master)"
                if instrument.workspace_id is None
                else f"workspace {instrument.workspace_id}"
            )
            raise ForbiddenError(
                detail=(
                    f"Instrument '{instrument_public_id}' is owned by {owner}, not workspace {workspace_id}; "
                    "constituent snapshots of global instruments are read-only in every workspace"
                ),
            )
        if instrument.instrument_type == InstrumentType.stock.value:
            raise ValidationError(detail="Stock instruments cannot have constituent snapshots")

        constituents = list(payload.constituents)
        total_weight = sum(item.weight for item in constituents)
        if payload.renormalise:
            if total_weight <= 0:
                raise ValidationError(detail="Constituent weights must be positive")
            for item in constituents:
                item.weight = (item.weight / total_weight).quantize(Decimal("0.00000001"))
            total_weight = sum(item.weight for item in constituents)

        if not (Decimal("0.99") <= total_weight <= Decimal("1.01")):
            raise ValidationError(
                detail=f"Constituent weights must sum to approximately 1.0 (got {total_weight})"
            )

        await self.constituent_repo.delete_snapshot(
            instrument.id, payload.as_of_date, payload.source
        )  # type: ignore[arg-type]
        # Aggregate constituents that resolve to the same company (share
        # classes such as GOOGL/GOOG, ROP/RO, Atlas Copco A/B, common/pref or
        # two ISINs for one issuer) by summing their weights. Writing one row
        # per (instrument, company, as_of_date, source) avoids the raw
        # uq_investing_constituent_snapshot IntegrityError and keeps look
        # -through math exact.
        merged: dict[int, dict[str, Any]] = {}
        for item in constituents:
            company = await self.company_repo.resolve_or_create_company(
                workspace_id,
                name=item.company_name,
                ticker=item.company_ticker,
                isin=item.company_isin,
            )
            company = await self._apply_constituent_sector(
                workspace_id, company, item, overwrite_existing=payload.overwrite_existing
            )
            assert company.id is not None
            entry = merged.get(company.id)
            if entry is None:
                merged[company.id] = {
                    "company": company,
                    "weight": item.weight,
                }
            else:
                entry["weight"] += item.weight
        rows: list[InstrumentConstituent] = [
            InstrumentConstituent(
                instrument_id=instrument.id,  # type: ignore[arg-type]
                constituent_company_id=entry["company"].id,  # type: ignore[arg-type]
                weight=entry["weight"],
                as_of_date=payload.as_of_date,
                source=payload.source,
                fetched_at=payload.fetched_at,
            )
            for entry in merged.values()
        ]
        return await self.constituent_repo.create_many(rows)

    async def _apply_constituent_sector(
        self,
        workspace_id: int,
        company: Company,
        item: InstrumentConstituentCreate,
        *,
        overwrite_existing: bool,
    ) -> Company:
        """Propagate a constituent row's sector/industry/country onto its company.

        An empty company value is filled; an already-set value changes only
        with ``overwrite_existing`` (so a later snapshot from another source
        cannot clobber a value set directly). A global company is never
        edited in place: it is forked into a workspace copy first, and only
        when a change is actually going to be made.
        """

        def wanted(current: Company) -> dict[str, str]:
            changes: dict[str, str] = {}
            for field, value in (
                ("sector", item.sector),
                ("industry", item.industry),
                ("country_code", item.country_code),
            ):
                existing = getattr(current, field)
                if value is None or existing == value:
                    continue
                if existing is None or overwrite_existing:
                    changes[field] = value
            return changes

        if not wanted(company):
            return company
        if company.workspace_id is None:
            company = await self.company_repo.fork_for_workspace(workspace_id, company)
        changes = wanted(company)
        if changes:
            for field, value in changes.items():
                setattr(company, field, value)
            company.updated_at = datetime.now(UTC)
            await self.company_repo.save(company)
        return company

    async def get_constituents(
        self,
        workspace_id: int,
        instrument_public_id: uuid.UUID,
        as_of: date,
        source: str | None = None,
    ) -> list[InstrumentConstituentResponse]:
        instrument = await self.instrument_repo.get_by_public_id(workspace_id, instrument_public_id)
        if instrument is None:
            raise NotFoundError(detail=f"Instrument '{instrument_public_id}' not found")
        # Exactly one snapshot: newest by (as_of_date, fetched_at) on or before
        # ``as_of`` (spec-100), never a mix of sources on the same date.
        rows = await self.constituent_repo.get_latest_on_or_before(
            instrument.id,  # type: ignore[arg-type]
            as_of,
            source=source,
        )

        companies_by_id = await self.company_repo.get_by_ids([
            row.constituent_company_id for row in rows
        ])
        out: list[InstrumentConstituentResponse] = []
        for row in rows:
            company = companies_by_id.get(row.constituent_company_id)
            if company is None:
                continue
            out.append(
                InstrumentConstituentResponse(
                    company_id=company.public_id,
                    company_name=company.name,
                    company_ticker=company.ticker,
                    sector=company.sector,
                    industry=company.industry,
                    country_code=company.country_code,
                    weight=row.weight,
                    as_of_date=row.as_of_date,
                    source=row.source,
                )
            )
        return out

    async def delete_snapshot(
        self,
        workspace_id: int,
        instrument_public_id: uuid.UUID,
        as_of: date,
        source: str,
    ) -> int:
        """Delete one complete sourced constituent snapshot."""
        instrument = await self.instrument_repo.get_by_public_id(workspace_id, instrument_public_id)
        if instrument is None:
            raise NotFoundError(detail=f"Instrument '{instrument_public_id}' not found")
        if instrument.workspace_id != workspace_id:
            owner = (
                "the platform (global security master)"
                if instrument.workspace_id is None
                else f"workspace {instrument.workspace_id}"
            )
            raise ForbiddenError(
                detail=(
                    f"Instrument '{instrument_public_id}' is owned by {owner}, not workspace {workspace_id}; "
                    "constituent snapshots of global instruments are read-only in every workspace"
                ),
            )
        deleted = await self.constituent_repo.delete_snapshot(
            instrument.id,
            as_of,
            source,  # type: ignore[arg-type]
        )
        if deleted == 0:
            raise NotFoundError(
                detail=(
                    f"No constituent snapshot found for instrument '{instrument_public_id}', "
                    f"date {as_of}, source '{source}'"
                )
            )
        return deleted


class ExposureAnalyticsService:
    def __init__(
        self,
        holding_repo: HoldingRepository,
        instrument_repo: InstrumentRepository,
        company_repo: CompanyRepository,
        constituent_repo: InstrumentConstituentRepository,
        holding_price_repo: HoldingPriceRepository | None = None,
        finance_setting_repo: FinanceSettingRepository | None = None,
        fx_rate_repo: FxRateRepository | None = None,
        staleness_window_days: int = 90,
    ):
        self.holding_repo = holding_repo
        self.instrument_repo = instrument_repo
        self.company_repo = company_repo
        self.constituent_repo = constituent_repo
        self.holding_price_repo = holding_price_repo
        self.finance_setting_repo = finance_setting_repo
        self.fx_rate_repo = fx_rate_repo
        self.staleness_window_days = staleness_window_days

    async def exposure(
        self, workspace_id: int, as_of: date, *, apply_display_threshold: bool = True
    ) -> ExposureAnalyticsResponse:
        holdings = await self.holding_repo.get_all_rows(workspace_id, limit=10000, offset=0)
        # Fully-sold (closed) positions carry zero quantity and therefore zero
        # current exposure no matter what — including them below only produces
        # noise (spurious FX/instrument/constituent warnings for a position
        # that no longer contributes) and can force an irrelevant multi-currency
        # reporting-currency requirement from a currency nothing is still held in.
        holdings = [h for h in holdings if h.quantity != 0]
        used_currencies = sorted({holding.currency.upper() for holding in holdings})
        reporting_currency: str | None = None
        display_threshold_pct = settings.LOOKTHROUGH_MIN_DISPLAY_WEIGHT_PCT
        if self.finance_setting_repo is not None:
            workspace_settings = await self.finance_setting_repo.get_by_workspace(workspace_id)
            if workspace_settings:
                display_threshold_pct = getattr(
                    workspace_settings,
                    "lookthrough_min_weight_pct",
                    settings.LOOKTHROUGH_MIN_DISPLAY_WEIGHT_PCT,
                )
                if workspace_settings.reporting_currency_code:
                    reporting_currency = workspace_settings.reporting_currency_code.upper()
        if reporting_currency is None and len(used_currencies) == 1:
            reporting_currency = used_currencies[0]
        if reporting_currency is None and len(used_currencies) > 1:
            warning = "Reporting currency is required for multi-currency look-through analytics"
            return ExposureAnalyticsResponse(
                as_of_date=as_of,
                analysis_status="unavailable",
                currency=None,
                snapshot_coverage=Decimal("0"),
                valuation_status="unavailable",
                eligible_holding_count=sum(
                    not self._PLACEHOLDER_SYMBOL_RE.match(h.symbol) for h in holdings
                ),
                valued_holding_count=0,
                staleness_days=self.staleness_window_days,
                warnings=[warning],
                display_threshold_pct=display_threshold_pct,
                exposure=[],
                total_direct_exposure=None,
                total_lookthrough_exposure=None,
            )

        fx_lookup: dict[tuple[str, str], FxRate] = {}
        fx_as_of: datetime | None = None
        if (
            reporting_currency
            and any(curr != reporting_currency for curr in used_currencies)
            and self.fx_rate_repo is not None
        ):
            required_pairs = _build_required_pairs(used_currencies, reporting_currency)
            fx_lookup = await self.fx_rate_repo.get_latest_rates_for_pairs(
                list(required_pairs),
                effective_display_as_of(datetime.combine(as_of, datetime.max.time(), tzinfo=UTC)),
            )
            if fx_lookup:
                fx_as_of = max(rate.as_of for rate in fx_lookup.values())

        direct: dict[int, Decimal] = {}
        lookthrough: dict[int, Decimal] = {}
        warnings: list[str] = []
        decomposable = 0
        decomposed = 0
        # Value-weighted coverage accumulators (spec-085): a coverage ratio
        # counted by *position* rather than *value* lets one small unresolved
        # fund drag coverage to 0 even when the overwhelming majority of
        # portfolio value (e.g. fully-resolved stocks) is already charted.
        direct_value = Decimal("0")
        decomposable_value = Decimal("0")
        decomposed_value = Decimal("0")
        instruments_by_id = await self.instrument_repo.get_by_ids([
            h.instrument_id for h in holdings if h.instrument_id is not None
        ])
        symbols = [h.symbol for h in holdings if h.instrument_id is None]
        instruments_by_symbol = await self.instrument_repo.get_by_symbols(workspace_id, symbols)
        pooled_instrument_ids = [
            inst.id
            for inst in list(instruments_by_id.values()) + list(instruments_by_symbol.values())
            if inst.id is not None and inst.instrument_type != InstrumentType.stock.value
        ]
        constituents_by_instrument = await self.constituent_repo.get_latest_on_or_before_many(
            pooled_instrument_ids, as_of
        )
        price_rows = (
            await self.holding_price_repo.latest_prices_on_or_before_bulk(
                workspace_id,
                [h.id for h in holdings if h.id is not None],
                as_of,
            )
            if self.holding_price_repo is not None
            else {}
        )

        eligible_holding_count = 0
        valued_holding_count = 0
        valued_price_dates: list[date] = []
        for h in holdings:
            if self._PLACEHOLDER_SYMBOL_RE.match(h.symbol):
                continue
            eligible_holding_count += 1
            instrument = None
            if h.instrument_id is not None:
                instrument = instruments_by_id.get(h.instrument_id)
            if instrument is None:
                instrument = instruments_by_symbol.get(h.symbol)
            # Prefer the human-readable name (e.g. a mutual fund's scheme name)
            # over the raw symbol (often an AMFI code/ISIN) in messages shown to users.
            display_name = instrument.name if instrument and instrument.name else h.symbol
            if instrument is None:
                warnings.append(f"Instrument missing for symbol {display_name}")
                continue

            price_row = price_rows.get(h.id) if h.id is not None else None
            if price_row is None:
                warnings.append(
                    f"No market price for {display_name} on or before {as_of.isoformat()}"
                )
                continue

            # Look-through concentration is a current-exposure analysis. Use
            # market value as the common native amount, then convert it once
            # into the workspace reporting currency below. Do not fall back to
            # cost basis here: that would make the chart look complete while
            # misrepresenting the portfolio's current exposure.
            native_value = h.quantity * price_row.unit_price
            value = (
                _convert_amount(
                    native_value,
                    h.currency.upper(),
                    reporting_currency,
                    fx_lookup,
                )
                if reporting_currency
                else native_value
            )
            if value is None:
                warnings.append(
                    f"FX rate from {h.currency.upper()} to {reporting_currency} is required "
                    f"for {display_name}"
                )
                continue
            valued_holding_count += 1
            valued_price_dates.append(price_row.price_date)

            if instrument.instrument_type == InstrumentType.stock.value:
                if instrument.company_id is None:
                    warnings.append(f"Stock instrument {display_name} is not linked to a company")
                    continue
                direct[instrument.company_id] = (
                    direct.get(instrument.company_id, Decimal("0")) + value
                )
                lookthrough[instrument.company_id] = (
                    lookthrough.get(instrument.company_id, Decimal("0")) + value
                )
                direct_value += value
                continue

            decomposable += 1
            decomposable_value += value
            all_rows = constituents_by_instrument.get(instrument.id, [])  # type: ignore[arg-type]
            if not all_rows:
                warnings.append(f"No constituent snapshot for {display_name}")
                continue
            rows = self._pick_single_snapshot(all_rows)
            snapshot_date = rows[0].as_of_date
            if (as_of - snapshot_date).days > self.staleness_window_days:
                warnings.append(f"Stale constituent snapshot for {display_name}")
            weight_sum = sum((r.weight for r in rows), Decimal("0"))
            scale = Decimal("1")
            if weight_sum > Decimal("1"):
                scale = Decimal("1") / weight_sum
                if weight_sum > Decimal("1.0001"):
                    warnings.append(
                        f"Constituent weights for {display_name} total {weight_sum}; scaled down to 1"
                    )
            decomposed += 1
            decomposed_value += min(weight_sum, Decimal("1")) * value
            for row in rows:
                lookthrough[row.constituent_company_id] = lookthrough.get(
                    row.constituent_company_id, Decimal("0")
                ) + (value * row.weight * scale)

        company_ids = sorted(set(direct.keys()) | set(lookthrough.keys()))
        companies_by_id = await self.company_repo.get_by_ids(company_ids)
        rows: list[ExposureCompanyRow] = []
        for cid in company_ids:
            company = companies_by_id.get(cid)
            if company is None or self._is_placeholder_company(company):
                continue
            rows.append(
                ExposureCompanyRow(
                    company_id=company.public_id,
                    company_name=company.name,
                    company_ticker=company.ticker,
                    direct_exposure=direct.get(cid, Decimal("0")),
                    lookthrough_exposure=lookthrough.get(cid, Decimal("0")),
                )
            )

        # Value-weighted coverage (spec-085): fraction of attempted portfolio
        # value that's fully resolved, not a raw count of resolved positions
        # -- see accumulators above for why count-weighting misleads.
        attempted_value = direct_value + decomposable_value
        resolved_value = direct_value + decomposed_value
        coverage = resolved_value / attempted_value if attempted_value > 0 else Decimal("0")
        analysis_status = "complete" if coverage >= Decimal("1") and not warnings else "partial"
        total_direct = sum((r.direct_exposure for r in rows), Decimal("0"))
        total_lookthrough = sum((r.lookthrough_exposure for r in rows), Decimal("0"))
        visible_rows = rows
        if apply_display_threshold and total_lookthrough > 0:
            minimum_share = display_threshold_pct / Decimal("100")
            visible_rows = [
                row for row in rows if row.lookthrough_exposure / total_lookthrough >= minimum_share
            ]
        return ExposureAnalyticsResponse(
            as_of_date=as_of,
            analysis_status=analysis_status,
            currency=reporting_currency,
            oldest_price_as_of=min(valued_price_dates) if valued_price_dates else None,
            fx_as_of=fx_as_of,
            fx_rates_used={
                key: Decimal(value)
                for key, value in _fx_rates_used(
                    used_currencies, reporting_currency, fx_lookup
                ).items()
            }
            if reporting_currency
            else {},
            snapshot_coverage=coverage,
            valuation_status=(
                "empty"
                if eligible_holding_count == 0
                else "complete"
                if valued_holding_count == eligible_holding_count
                else "partial"
            ),
            eligible_holding_count=eligible_holding_count,
            valued_holding_count=valued_holding_count,
            staleness_days=self.staleness_window_days,
            warnings=warnings,
            display_threshold_pct=display_threshold_pct,
            hidden_exposure_count=len(rows) - len(visible_rows),
            exposure=visible_rows,
            total_direct_exposure=total_direct,
            total_lookthrough_exposure=total_lookthrough,
        )

    async def overlap(self, workspace_id: int, as_of: date) -> OverlapAnalyticsResponse:
        exposure = await self.exposure(workspace_id, as_of, apply_display_threshold=False)
        sorted_rows = sorted(exposure.exposure, key=lambda r: r.lookthrough_exposure, reverse=True)
        total = sum((r.lookthrough_exposure for r in sorted_rows), Decimal("0"))

        overlaps: list[OverlapRow] = []
        for row in sorted_rows:
            share = Decimal("0")
            if total > 0:
                share = row.lookthrough_exposure / total
            overlaps.append(
                OverlapRow(
                    company_id=row.company_id,
                    company_name=row.company_name,
                    company_ticker=row.company_ticker,
                    overlap_exposure=row.lookthrough_exposure,
                    portfolio_share=share,
                )
            )

        top5 = sum((r.portfolio_share for r in overlaps[:5]), Decimal("0"))
        top10 = sum((r.portfolio_share for r in overlaps[:10]), Decimal("0"))
        duplicate = sum(
            ((row.lookthrough_exposure - row.direct_exposure) for row in exposure.exposure),
            Decimal("0"),
        )
        duplicate = duplicate / total if total > 0 else Decimal("0")

        minimum_share = exposure.display_threshold_pct / Decimal("100")
        visible_overlaps = [row for row in overlaps if row.portfolio_share >= minimum_share]
        return OverlapAnalyticsResponse(
            as_of_date=as_of,
            analysis_status=exposure.analysis_status,
            currency=exposure.currency,
            fx_as_of=exposure.fx_as_of,
            fx_rates_used=exposure.fx_rates_used,
            snapshot_coverage=exposure.snapshot_coverage,
            warnings=exposure.warnings,
            display_threshold_pct=exposure.display_threshold_pct,
            hidden_overlap_count=len(overlaps) - len(visible_overlaps),
            top_5_concentration_pct=top5,
            top_10_concentration_pct=top10,
            duplicate_exposure_index=duplicate,
            overlaps=visible_overlaps,
        )

    # ------------------------------------------------------------------
    # Sector allocation (spec-100)
    # ------------------------------------------------------------------

    _PLACEHOLDER_SYMBOL_RE = re.compile(r"^OTHER-", re.IGNORECASE)

    @classmethod
    def _is_placeholder_company(cls, company: Company) -> bool:
        return bool(company.ticker and cls._PLACEHOLDER_SYMBOL_RE.match(company.ticker)) or bool(
            cls._PLACEHOLDER_SYMBOL_RE.match(company.name or "")
        )

    @staticmethod
    def _pick_single_snapshot(
        rows: Sequence[InstrumentConstituent],
    ) -> list[InstrumentConstituent]:
        """Keep only the single newest snapshot by ``(as_of_date, fetched_at, source)``."""
        if len(rows) <= 1:
            return list(rows)
        min_dt = datetime.min.replace(tzinfo=UTC)

        def snap_key(row: InstrumentConstituent) -> tuple[date, datetime, str]:
            fetched = getattr(row, "fetched_at", None) or min_dt
            return (row.as_of_date, fetched, row.source or "")

        best = max(rows, key=snap_key)
        best_id = (best.as_of_date, getattr(best, "fetched_at", None) or min_dt, best.source or "")
        return [r for r in rows if snap_key(r) == best_id]

    async def sector_allocation(
        self,
        workspace_id: int,
        as_of: date,
        *,
        lookthrough: bool = True,
    ) -> dict[str, Any]:
        """Sector allocation of the portfolio's open holdings (no cash).

        Sector names are free text; GICS names are recommended: Information
        Technology, Health Care, Financials, Industrials, Energy, Consumer
        Staples, Consumer Discretionary, Materials, Utilities, Communication
        Services, Real Estate. Labels are grouped case/whitespace
        insensitively, so "health care" and "Health Care" share a bucket.

        With ``lookthrough`` (default) ETF/MF holdings are split across the
        sectors of their latest constituent snapshot (exactly one snapshot per
        instrument, newest by ``(as_of_date, fetched_at)``), direct stocks use
        their own company's sector, and ``OTHER-<FUND>`` placeholder holdings,
        the un-itemised remainder of a fund and any unmapped company land in
        ``Other / not itemised`` (never rescaled). With ``lookthrough=False``
        every holding is one bucket (company sector, ``ETFs & Funds`` or
        ``Unclassified``).

        Values are converted to the workspace reporting currency (setting,
        else the single native currency, else USD with a warning). A holding
        whose FX rate is missing is left out of the totals and reported in
        ``warnings`` rather than counted as zero. Values and percentages are
        rounded with the largest-remainder method so they sum exactly to the
        total value and to 100.00 including the ``Other / not itemised``
        bucket.
        """
        holdings = await self.holding_repo.get_all_rows(workspace_id, limit=10000, offset=0)
        holdings = [h for h in holdings if h.quantity != 0]

        # Valuation (price, FX, reporting currency, exclusions) belongs to the
        # single look-through engine (ThemeExposureService.lookthrough_exposure,
        # spec-105). This service delegates to it and only rolls the result up
        # into sector buckets, so the two engines can never disagree.
        theme = ThemeExposureService(
            self.holding_repo,
            self.instrument_repo,
            self.company_repo,
            self.constituent_repo,
            self.holding_price_repo,
            self.finance_setting_repo,
            self.fx_rate_repo,
            None,  # theme tags are not needed for sector roll-up
            self.staleness_window_days,
        )

        def add_sector(
            sector_totals: dict[str, Decimal],
            labels: dict[str, str],
            label: str | None,
            amount: Decimal,
        ) -> None:
            sector = normalise_sector(label)
            bucket = sector or OTHER_NOT_ITEMISED
            key = sector_key(bucket)
            labels.setdefault(key, bucket)
            sector_totals[key] = sector_totals.get(key, Decimal("0")) + amount

        if lookthrough:
            exposure = await theme.lookthrough_exposure(workspace_id, as_of)
            sector_totals: dict[str, Decimal] = {}
            labels: dict[str, str] = {}
            for row in exposure.by_company:
                add_sector(sector_totals, labels, row.sector, row.total_value)
            add_sector(sector_totals, labels, None, exposure.not_itemised_value)
            total_value = exposure.total_value
            warnings = list(exposure.warnings)
            currency = exposure.currency
            fx_as_of = exposure.fx_as_of
            fx_rates_used = exposure.fx_rates_used
            fund_coverage = [
                {
                    "instrument_public_id": str(row.instrument_id),
                    "symbol": row.symbol,
                    "name": row.name,
                    "instrument_type": row.instrument_type,
                    "value": str(row.value.quantize(Decimal("0.01"))),
                    "coverage_pct": float(row.itemised_pct),
                    "snapshot_date": row.snapshot_date.isoformat() if row.snapshot_date else None,
                    "source": row.source,
                    "constituent_rows": row.constituent_rows,
                }
                for row in exposure.fund_coverage
            ]
        else:
            # No look-through: every holding is one bucket, valued through the
            # same engine so currency/FX handling can never diverge.
            portfolio = await theme._load_portfolio(workspace_id, as_of)
            sector_totals: dict[str, Decimal] = {}
            labels: dict[str, str] = {}
            total_value = portfolio.total
            warnings = list(portfolio.warnings)
            currency = portfolio.currency
            fx_as_of = portfolio.fx_as_of
            fx_rates_used = portfolio.fx_rates_used
            fund_coverage = []

            company_ids = sorted({
                pos.instrument.company_id
                for pos in portfolio.positions
                if pos.instrument is not None and pos.instrument.company_id is not None
            })
            companies_by_id = await self.company_repo.get_by_ids(company_ids) if company_ids else {}

            for pos in portfolio.positions:
                holding, instrument = pos.holding, pos.instrument
                if self._PLACEHOLDER_SYMBOL_RE.match(holding.symbol):
                    add_sector(sector_totals, labels, OTHER_NOT_ITEMISED, pos.value)
                    continue
                if instrument is None:
                    add_sector(sector_totals, labels, "Unclassified", pos.value)
                    continue
                if instrument.instrument_type in (
                    InstrumentType.etf.value,
                    InstrumentType.mutual_fund.value,
                ):
                    add_sector(sector_totals, labels, "ETFs & Funds", pos.value)
                    continue
                sector = None
                if instrument.company_id is not None:
                    company = companies_by_id.get(instrument.company_id)
                    sector = normalise_sector(company.sector) if company else None
                add_sector(sector_totals, labels, sector or "Unclassified", pos.value)

        sectors = self._rounded_sector_rows(sector_totals, labels, total_value)
        total_value = total_value.quantize(Decimal("0.01"))
        return {
            "as_of_date": as_of.isoformat(),
            "currency": currency,
            "lookthrough": lookthrough,
            "total_portfolio_value": str(total_value),
            "holdings_value": str(total_value),
            "sectors": sectors,
            "fund_coverage": fund_coverage,
            "warnings": warnings,
            "fx_as_of": fx_as_of.isoformat() if fx_as_of else None,
            "fx_rates_used": fx_rates_used,
        }

    @staticmethod
    def _largest_remainder(amounts: dict[str, Decimal], total_units: int) -> dict[str, int]:
        """Distribute ``total_units`` over ``amounts`` (proportional), exactly."""
        weight_sum = sum(amounts.values(), Decimal("0"))
        if weight_sum <= 0 or total_units <= 0:
            return dict.fromkeys(amounts, 0)
        exact = {key: amt / weight_sum * total_units for key, amt in amounts.items()}
        floors = {key: int(val) for key, val in exact.items()}
        leftover = total_units - sum(floors.values())
        by_remainder = sorted(exact, key=lambda k: (exact[k] - floors[k], amounts[k]), reverse=True)
        for key in by_remainder[:leftover]:
            floors[key] += 1
        return floors

    def _rounded_sector_rows(
        self,
        sector_totals: dict[str, Decimal],
        labels: dict[str, str],
        total_value: Decimal,
    ) -> list[dict[str, Any]]:
        """Sector rows sorted by value, summing exactly to the total and 100.00."""
        positive = {k: v for k, v in sector_totals.items() if v > 0}
        total_cents = int((total_value * 100).to_integral_value())
        if not positive or total_cents <= 0:
            return []
        cents = self._largest_remainder(positive, total_cents)
        basis_points = self._largest_remainder(positive, 10000)
        order = sorted(positive, key=lambda k: (cents[k], positive[k]), reverse=True)
        return [
            {
                "sector": labels[key],
                "value": str((Decimal(cents[key]) / 100).quantize(Decimal("0.01"))),
                "pct": float(Decimal(basis_points[key]) / 100),
            }
            for key in order
        ]


@dataclass(frozen=True)
class RecordedPortfolioReport:
    """Outcome of ``PortfolioReportService.record_portfolio_report``."""

    report: PortfolioReport
    created: bool
    content_matches: bool


class PortfolioReportService:
    """Service layer for the append-only portfolio report history (spec-107).

    Used by the indexer script, which calls this directly (not via the MCP
    transport). ``create_portfolio_report`` is append-only and idempotent on
    ``(workspace_id, as_of, run_id)``: a re-run with the same run_id returns
    the existing row; a new run_id on the same day creates a new row.
    """

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = PortfolioReportRepository(session)

    async def create_portfolio_report(
        self,
        *,
        workspace_id: int,
        as_of: date,
        run_id: str,
        scalars_json: dict | None = None,
        foundation_json: dict | None = None,
        actions_md: str | None = None,
        theme_weights: dict | None = None,
        harvest_candidates: list | None = None,
        lrs_headroom_inr: Decimal | None = None,
        tax_buckets: dict | None = None,
    ) -> PortfolioReport:
        """Create one report row for the run, or return the existing one.

        Returns the landed row (id, public_id, created_at included).
        """
        return await self.repo.create(
            workspace_id=workspace_id,
            as_of=as_of,
            run_id=run_id,
            scalars_json=scalars_json,
            foundation_json=foundation_json,
            actions_md=actions_md,
            theme_weights=theme_weights,
            harvest_candidates=harvest_candidates,
            lrs_headroom_inr=lrs_headroom_inr,
            tax_buckets=tax_buckets,
        )

    async def record_portfolio_report(
        self,
        *,
        workspace_id: int,
        as_of: date,
        run_id: str,
        scalars_json: dict | None = None,
        foundation_json: dict | None = None,
        actions_md: str | None = None,
        theme_weights: dict | None = None,
        harvest_candidates: list | None = None,
        lrs_headroom_inr: Decimal | None = None,
        tax_buckets: dict | None = None,
    ) -> "RecordedPortfolioReport":
        """Like ``create_portfolio_report`` but also says what happened to the input.

        ``created`` is False when the run already existed; ``content_matches`` is False
        when that existing row holds different content from what was sent -- the new
        content was NOT stored (append-only), and the caller must use a new ``run_id``.
        """
        report, created = await self.repo.create_if_absent(
            workspace_id=workspace_id,
            as_of=as_of,
            run_id=run_id,
            scalars_json=scalars_json,
            foundation_json=foundation_json,
            actions_md=actions_md,
            theme_weights=theme_weights,
            harvest_candidates=harvest_candidates,
            lrs_headroom_inr=lrs_headroom_inr,
            tax_buckets=tax_buckets,
        )
        if created:
            return RecordedPortfolioReport(report, created=True, content_matches=True)
        sent = {
            "scalars_json": scalars_json if scalars_json is not None else {},
            "foundation_json": foundation_json if foundation_json is not None else {},
            "actions_md": actions_md,
            "theme_weights": theme_weights if theme_weights is not None else {},
            "harvest_candidates": harvest_candidates if harvest_candidates is not None else [],
            "tax_buckets": tax_buckets if tax_buckets is not None else {},
        }
        matches = all(getattr(report, key) == value for key, value in sent.items())
        if lrs_headroom_inr is None:
            matches = matches and report.lrs_headroom_inr is None
        else:
            matches = matches and report.lrs_headroom_inr == lrs_headroom_inr.quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
        return RecordedPortfolioReport(report, created=False, content_matches=matches)

    async def get_report(
        self, *, workspace_id: int, public_id: uuid.UUID
    ) -> PortfolioReport | None:
        """Fetch one report by public_id, scoped to the caller's workspace.

        Returns None when no such report exists in the workspace.
        """
        return await self.repo.get_by_public_id(workspace_id, public_id)

    async def list_reports(
        self,
        *,
        workspace_id: int,
        from_date: date | None = None,
        to_date: date | None = None,
        limit: int = DEFAULT_LIMIT,
        cursor: int | None = None,
    ) -> tuple[Sequence[PortfolioReport], int]:
        """List the workspace's reports, newest ``as_of`` first.

        Cursor-paginated (``cursor`` is the offset) and returns the total
        count so callers can verify no page was cut off.
        """
        offset = cursor or 0
        return await self.repo.list_by_workspace_range(
            workspace_id,
            from_date=from_date,
            to_date=to_date,
            limit=limit,
            offset=offset,
        )
