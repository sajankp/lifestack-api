"""Bulk company sector writes (spec-100, ``set_company_sector``).

Transaction semantics (decided and tested):

* Each row runs inside its own SAVEPOINT. A *domain* failure (company not
  found, ambiguous ticker, ...) raises :class:`SectorRowError`; that row's
  partial writes (e.g. a half-finished fork) are rolled back to the savepoint
  and the row is reported in ``errors`` while the other rows still apply.
  This matches spec-100 ("per-row before/after plus skipped rows with
  reasons").
* Any *unexpected* exception (DB error, bug) is not swallowed: it propagates,
  the caller's transaction is rolled back and **nothing** from the call is
  committed, so a half-applied bulk write can never be committed silently.
"""

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from app.investing.models import Company, Instrument
from app.investing.repository import (
    CompanyRepository,
    HoldingRepository,
    InstrumentRepository,
)
from app.investing.schemas import (
    CompanySectorRow,
    CompanyThemeRow,
    _CompanyIdentifierRow,
    normalize_country_code_iso2,
)
from app.investing.theme_schemas import normalize_theme


class SectorRowError(Exception):
    """A row could not be applied for a reason the caller can act on."""


def _company_values(company: Company) -> dict[str, str | None]:
    return {
        "sector": company.sector,
        "industry": company.industry,
        "country_code": company.country_code,
    }


class CompanySectorService:
    def __init__(
        self,
        holding_repo: HoldingRepository,
        instrument_repo: InstrumentRepository,
        company_repo: CompanyRepository,
    ):
        self.holding_repo = holding_repo
        self.instrument_repo = instrument_repo
        self.company_repo = company_repo

    async def set_sectors(
        self, workspace_id: int, rows: Sequence[CompanySectorRow]
    ) -> dict[str, list[dict[str, Any]]]:
        """Apply ``rows``; return ``{"updated": [...], "errors": [...]}``."""

        def apply_sector(
            company: Company, row: CompanySectorRow
        ) -> tuple[dict[str, Any], dict[str, Any]]:
            before = _company_values(company)
            company.sector = row.sector
            if row.industry is not None:
                company.industry = row.industry
            if row.country_code is not None:
                company.country_code = row.country_code
            return before, _company_values(company)

        return await self._apply_bulk_rows(workspace_id, rows, apply_sector)

    async def set_themes(
        self, workspace_id: int, rows: Sequence[CompanyThemeRow]
    ) -> dict[str, list[dict[str, Any]]]:
        """Set or clear ``company.theme`` in bulk inside per-row SAVEPOINTs."""

        def apply_theme(
            company: Company, row: CompanyThemeRow
        ) -> tuple[dict[str, Any], dict[str, Any]]:
            before = {"theme": company.theme}
            theme = row.theme
            if theme is not None:
                theme = normalize_theme(theme)
            company.theme = theme
            return before, {"theme": company.theme}

        return await self._apply_bulk_rows(workspace_id, rows, apply_theme)

    async def preview_targets(
        self, workspace_id: int, rows: Sequence[_CompanyIdentifierRow]
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Resolve targets read-only so dry-run surfaces bad keys before confirm."""
        resolved: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        for index, row in enumerate(rows):
            try:
                company, identified_via = await self._resolve_company(workspace_id, row)
                if company.workspace_id not in (None, workspace_id):
                    raise SectorRowError("company is not visible in this workspace")
                resolved.append({
                    "row_index": index,
                    "identified_via": identified_via,
                    "company_public_id": str(company.public_id),
                    "company_name": company.name,
                    "company_ticker": company.ticker,
                    "current_sector": company.sector,
                    "current_theme": company.theme,
                    "would_fork_from_global": company.workspace_id is None,
                })
            except SectorRowError as exc:
                errors.append({"row_index": index, "message": str(exc)})
        return resolved, errors

    async def _apply_bulk_rows[RowT: _CompanyIdentifierRow](
        self,
        workspace_id: int,
        rows: Sequence[RowT],
        mutator: Any,
    ) -> dict[str, list[dict[str, Any]]]:
        updated: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        for index, row in enumerate(rows):
            try:
                async with self.company_repo.session.begin_nested():
                    updated.append(await self._apply_single_row(workspace_id, index, row, mutator))
            except SectorRowError as exc:
                errors.append({"row_index": index, "message": str(exc)})
        return {"updated": updated, "errors": errors}

    async def _apply_single_row[RowT: _CompanyIdentifierRow](
        self,
        workspace_id: int,
        index: int,
        row: RowT,
        mutator: Any,
    ) -> dict[str, Any]:
        company, identified_via = await self._resolve_company(workspace_id, row)
        forked = company.workspace_id is None
        if company.workspace_id not in (None, workspace_id):
            raise SectorRowError("company is not visible in this workspace")
        try:
            company = await self.company_repo.fork_for_workspace(workspace_id, company)
        except ValueError as exc:
            raise SectorRowError(str(exc)) from exc

        before, after = mutator(company, row)
        changed = before != after
        if changed:
            company.updated_at = datetime.now(UTC)
            await self.company_repo.save(company)
        return {
            "row_index": index,
            "identified_via": identified_via,
            "company_public_id": str(company.public_id),
            "company_name": company.name,
            "company_ticker": company.ticker,
            "company_isin": company.isin,
            "forked_from_global": forked,
            "changed": changed,
            "before": before,
            "after": after,
        }

    async def _resolve_company(
        self, workspace_id: int, row: _CompanyIdentifierRow
    ) -> tuple[Company, str]:
        if row.company_id is not None:
            company = await self.company_repo.get_by_public_id(workspace_id, row.company_id)
            if company is None:
                raise SectorRowError(f"no company '{row.company_id}' visible in this workspace")
            return company, "company_id"
        if row.holding_public_id is not None:
            return await self._company_for_holding(workspace_id, row.holding_public_id), "holding"
        if row.isin is not None:
            company = await self.company_repo.get_by_isin(workspace_id, row.isin)
            if company is None:
                raise SectorRowError(f"no company with ISIN '{row.isin}' visible in this workspace")
            return company, "isin"
        assert row.ticker is not None and row.exchange is not None
        return await self._company_for_ticker(workspace_id, row.ticker, row.exchange), (
            "ticker+exchange"
        )

    async def _company_for_holding(self, workspace_id: int, public_id: uuid.UUID) -> Company:
        holding = await self.holding_repo.get_by_public_id(workspace_id, public_id)
        if holding is None:
            raise SectorRowError(f"holding '{public_id}' not found in this workspace")
        instrument: Instrument | None = None
        if holding.instrument_id is not None:
            instruments = await self.instrument_repo.get_by_ids([holding.instrument_id])
            instrument = instruments.get(holding.instrument_id)
        if instrument is None:
            instrument = await self.instrument_repo.get_by_symbol(workspace_id, holding.symbol)
        if instrument is None:
            raise SectorRowError("holding has no linked instrument")
        if instrument.company_id is None:
            raise SectorRowError(
                "holding's instrument is not linked to a company (ETFs and mutual funds "
                "have no company sector; their look-through comes from constituent snapshots)"
            )
        company = await self.company_repo.get_by_id(instrument.company_id)
        if company is None:
            raise SectorRowError("company not found")
        return company

    async def _company_for_ticker(self, workspace_id: int, ticker: str, exchange: str) -> Company:
        instruments = list(
            await self.instrument_repo.get_instruments_by_symbol_exchange(
                workspace_id, ticker, exchange
            )
        )
        if not instruments:
            raise SectorRowError(
                f"no instrument '{ticker}' on '{exchange}' visible in this workspace"
            )
        # A workspace instrument shadows the global one with the same symbol.
        workspace_scoped = [i for i in instruments if i.workspace_id == workspace_id]
        instruments = workspace_scoped or instruments
        companies = await self.company_repo.get_by_ids([
            i.company_id for i in instruments if i.company_id is not None
        ])
        if not companies:
            raise SectorRowError(f"'{ticker}' on '{exchange}' is not linked to any company")
        if len(companies) > 1:
            raise SectorRowError(
                f"'{ticker}' on '{exchange}' is ambiguous: it resolves to {len(companies)} companies"
            )
        return next(iter(companies.values()))

    async def set_company_details(
        self,
        workspace_id: int,
        company_public_id: uuid.UUID,
        *,
        name: str | None = None,
        isin: str | None = None,
        country_code: str | None = None,
    ) -> dict[str, Any]:
        """Rename, set ISIN, and/or set country code on one workspace-visible company.

        A global company is forked into a workspace copy first, so the global
        record is never mutated in place. Returns ``{"company_id",
        "company_public_id", "company_name", "company_isin",
        "company_country_code", "forked_from_global", "changed", "before",
        "after"}``. Raises :class:`SectorRowError` for a reason the caller can
        act on (company not visible, invalid country code, name/ISIN already
        taken by another company).
        """
        try:
            normalized_country = normalize_country_code_iso2(country_code)
        except ValueError as exc:
            raise SectorRowError(str(exc)) from exc

        company = await self.company_repo.get_by_public_id(workspace_id, company_public_id)
        if company is None:
            raise SectorRowError(f"company '{company_public_id}' not found in this workspace")
        assert company.id is not None
        forked = company.workspace_id is None
        if forked:
            company = await self.company_repo.fork_for_workspace(workspace_id, company)

        before = {
            "name": company.name,
            "isin": company.isin,
            "country_code": company.country_code,
        }
        changed = False
        if name is not None:
            name = name.strip()
            if name and name != company.name:
                clash = (
                    (
                        await self.company_repo.session.execute(
                            select(Company).where(
                                Company.name == name,
                                Company.id != company.id,
                                Company.workspace_id == workspace_id,
                            )
                        )
                    )
                    .scalars()
                    .first()
                )
                if clash is not None:
                    raise SectorRowError(
                        f"another company in this workspace is already named '{name}'"
                    )
                company.name = name
                changed = True
        if isin is not None:
            isin = isin.strip().upper() or None
            if isin is not None and isin != company.isin:
                existing = await self.company_repo.get_by_isin(workspace_id, isin)
                if existing is not None and existing.id != company.id:
                    raise SectorRowError(f"ISIN '{isin}' is already used by '{existing.name}'")
                company.isin = isin
                changed = True
        if normalized_country is not None and normalized_country != company.country_code:
            company.country_code = normalized_country
            changed = True
        if changed:
            company.updated_at = datetime.now(UTC)
            await self.company_repo.save(company)
        after = {
            "name": company.name,
            "isin": company.isin,
            "country_code": company.country_code,
        }
        return {
            "company_id": company.id,
            "company_public_id": str(company.public_id),
            "company_name": company.name,
            "company_isin": company.isin,
            "company_country_code": company.country_code,
            "forked_from_global": forked,
            "changed": changed,
            "before": before,
            "after": after,
        }
