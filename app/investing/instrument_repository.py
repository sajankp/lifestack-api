import re
from collections.abc import Sequence
from datetime import UTC, date, datetime
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.repository import BaseRepository
from app.investing.models import (
    Company,
    Holding,
    Instrument,
    InstrumentConstituent,
    ReferenceSecurity,
)

_PUNCTUATION_RE = re.compile(r"[^\w\s]", re.UNICODE)
_WHITESPACE_RE = re.compile(r"\s+")


def normalize_company_name(name: str) -> str:
    """Collapse "Apple Inc" / "Apple Inc." to the same key (spec-083 §4.2)."""
    stripped = _PUNCTUATION_RE.sub("", name.strip().lower())
    return _WHITESPACE_RE.sub(" ", stripped).strip()


def normalize_country_code(country_code: str | None) -> str | None:
    """Strip and uppercase an optional country code, returning ``None`` when blank."""
    if country_code is None:
        return None
    cleaned = country_code.strip().upper()
    return cleaned or None


class InstrumentRepository(BaseRepository[Instrument]):
    async def list_workspace(self, workspace_id: int) -> Sequence[Instrument]:
        result = await self.session.execute(
            select(Instrument)
            .where((Instrument.workspace_id == workspace_id) | (Instrument.workspace_id.is_(None)))
            .order_by(Instrument.workspace_id.desc().nulls_last(), Instrument.created_at.desc())
        )
        rows = result.scalars().all()
        seen = set()
        deduped = []
        for r in rows:
            if r.symbol not in seen:
                seen.add(r.symbol)
                deduped.append(r)
        return deduped

    async def get_by_public_id(self, workspace_id: int, public_id: UUID) -> Instrument | None:
        result = await self.session.execute(
            select(Instrument).where(
                (Instrument.workspace_id == workspace_id) | (Instrument.workspace_id.is_(None)),
                Instrument.public_id == public_id,
            )
        )
        return result.scalar_one_or_none()

    async def get_by_symbol(self, workspace_id: int | None, symbol: str) -> Instrument | None:
        normalized_symbol = symbol.upper()
        if workspace_id is not None:
            # Query workspace first (override)
            result = await self.session.execute(
                select(Instrument).where(
                    Instrument.workspace_id == workspace_id,
                    Instrument.symbol == normalized_symbol,
                )
            )
            val = result.scalar_one_or_none()
            if val is not None:
                return val

        # Query global
        res_global = await self.session.execute(
            select(Instrument).where(
                Instrument.workspace_id.is_(None), Instrument.symbol == normalized_symbol
            )
        )
        return res_global.scalar_one_or_none()

    async def get_by_symbols(
        self, workspace_id: int, symbols: Sequence[str]
    ) -> dict[str, Instrument]:
        normalized = {s for s in symbols if s}
        if not normalized:
            return {}
        result = await self.session.execute(
            select(Instrument)
            .where(
                (Instrument.workspace_id == workspace_id) | (Instrument.workspace_id.is_(None)),
                Instrument.symbol.in_(normalized),
            )
            .order_by(Instrument.workspace_id.desc().nulls_last())
        )
        rows = result.scalars().all()
        res = {}
        for row in rows:
            if row.symbol not in res:
                res[row.symbol] = row
        return res

    async def get_by_ids(self, ids: Sequence[int]) -> dict[int, Instrument]:
        unique_ids = {i for i in ids if i is not None}
        if not unique_ids:
            return {}
        result = await self.session.execute(select(Instrument).where(Instrument.id.in_(unique_ids)))
        rows = result.scalars().all()
        return {row.id: row for row in rows if row.id is not None}

    async def get_instruments_by_symbol_exchange(
        self, workspace_id: int | None, symbol: str, exchange: str
    ) -> Sequence[Instrument]:
        """Instruments matching symbol+exchange visible to the workspace."""
        result = await self.session.execute(
            select(Instrument).where(
                Instrument.symbol == symbol.strip().upper(),
                func.upper(Instrument.exchange) == exchange.strip().upper(),
                (Instrument.workspace_id == workspace_id) | (Instrument.workspace_id.is_(None)),
            )
        )
        return result.scalars().all()

    async def get_by_company(self, workspace_id: int, company_id: int) -> list[Instrument]:
        """Workspace-scoped instruments linked to one company."""
        result = await self.session.execute(
            select(Instrument).where(
                Instrument.workspace_id == workspace_id,
                Instrument.company_id == company_id,
            )
        )
        return list(result.scalars().all())


class CompanyRepository(BaseRepository[Company]):
    async def get_by_public_id(self, workspace_id: int, public_id: UUID) -> Company | None:
        result = await self.session.execute(
            select(Company).where(
                (Company.workspace_id == workspace_id) | (Company.workspace_id.is_(None)),
                Company.public_id == public_id,
            )
        )
        return result.scalar_one_or_none()

    async def get_by_id(self, company_id: int) -> Company | None:
        result = await self.session.execute(select(Company).where(Company.id == company_id))
        return result.scalar_one_or_none()

    async def get_by_ids(self, ids: Sequence[int]) -> dict[int, Company]:
        unique_ids = {i for i in ids if i is not None}
        if not unique_ids:
            return {}
        result = await self.session.execute(select(Company).where(Company.id.in_(unique_ids)))
        rows = result.scalars().all()
        return {row.id: row for row in rows if row.id is not None}

    async def get_by_isin(self, workspace_id: int | None, isin: str) -> Company | None:
        """Company by ISIN, visible to the workspace (workspace-scoped or global).

        A workspace-scoped copy shadows the global row (same precedent as
        instruments), so after a global company has been forked both rows
        carry the ISIN and the workspace copy wins deterministically.
        """
        result = await self.session.execute(
            select(Company)
            .where(
                Company.isin == isin.strip().upper(),
                (Company.workspace_id == workspace_id) | (Company.workspace_id.is_(None)),
            )
            .order_by(Company.workspace_id.asc().nulls_last(), Company.id.asc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def _scope_candidates(self, workspace_id: int | None) -> Sequence[Company]:
        result = await self.session.execute(
            select(Company)
            .where((Company.workspace_id == workspace_id) | (Company.workspace_id.is_(None)))
            # Workspace-scoped rows first so a forked copy always shadows the
            # global company it was copied from.
            .order_by(Company.workspace_id.asc().nulls_last(), Company.id.asc())
        )
        return result.scalars().all()

    async def fork_for_workspace(self, workspace_id: int, company: Company) -> Company:
        """Return a company this workspace may edit, forking a global one.

        Global companies (``workspace_id IS NULL``) are shared reference rows
        and are never mutated in place. The fork is idempotent: an existing
        workspace copy (same ISIN, else same name) is reused, so re-running a
        write never creates a second copy. Everything this workspace owns that
        pointed at the global row is re-pointed to the copy so reads stay
        consistent: workspace instruments, workspace holdings (via a
        workspace shadow of each global instrument) and the workspace's
        constituent rows.
        """
        if company.workspace_id == workspace_id:
            return company
        if company.workspace_id is not None:
            raise ValueError("company belongs to another workspace")
        assert company.id is not None

        copy: Company | None = None
        if company.isin:
            copy = (
                (
                    await self.session.execute(
                        select(Company).where(
                            Company.workspace_id == workspace_id, Company.isin == company.isin
                        )
                    )
                )
                .scalars()
                .first()
            )
        if copy is None:
            by_name = (
                (
                    await self.session.execute(
                        select(Company).where(
                            Company.workspace_id == workspace_id, Company.name == company.name
                        )
                    )
                )
                .scalars()
                .first()
            )
            if by_name is not None:
                if by_name.isin and company.isin and by_name.isin != company.isin:
                    raise ValueError(
                        f"workspace already has a different company named '{company.name}'"
                    )
                copy = by_name
        if copy is None:
            copy = await self.create(
                Company(
                    workspace_id=workspace_id,
                    name=company.name,
                    ticker=company.ticker,
                    isin=company.isin,
                    sector=company.sector,
                    industry=company.industry,
                    country_code=company.country_code,
                    theme=company.theme,
                )
            )
        assert copy.id is not None
        await self._repoint_workspace_to_copy(workspace_id, company.id, copy.id)
        return copy

    async def _repoint_workspace_to_copy(
        self, workspace_id: int, global_company_id: int, copy_id: int
    ) -> None:
        now = datetime.now(UTC)
        # Workspace instruments linked to the global company.
        await self.session.execute(
            update(Instrument)
            .where(
                Instrument.workspace_id == workspace_id,
                Instrument.company_id == global_company_id,
            )
            .values(company_id=copy_id, updated_at=now)
        )
        # Global instruments linked to it get a workspace shadow (reused when
        # one already exists for the symbol) and this workspace's holdings
        # move onto the shadow.
        global_instruments = (
            (
                await self.session.execute(
                    select(Instrument).where(
                        Instrument.workspace_id.is_(None),
                        Instrument.company_id == global_company_id,
                    )
                )
            )
            .scalars()
            .all()
        )
        for global_instrument in global_instruments:
            shadow = (
                await self.session.execute(
                    select(Instrument).where(
                        Instrument.workspace_id == workspace_id,
                        Instrument.symbol == global_instrument.symbol,
                    )
                )
            ).scalar_one_or_none()
            if shadow is None:
                shadow = Instrument(
                    workspace_id=workspace_id,
                    symbol=global_instrument.symbol,
                    name=global_instrument.name,
                    instrument_type=global_instrument.instrument_type,
                    isin=global_instrument.isin,
                    exchange=global_instrument.exchange,
                    exchange_country_override=global_instrument.exchange_country_override,
                    lock_in_months=global_instrument.lock_in_months,
                    provider_key=global_instrument.provider_key,
                    company_id=copy_id,
                    is_active=global_instrument.is_active,
                )
                self.session.add(shadow)
                await self.session.flush()
            await self.session.execute(
                update(Holding)
                .where(
                    Holding.workspace_id == workspace_id,
                    Holding.instrument_id == global_instrument.id,
                )
                .values(instrument_id=shadow.id, updated_at=now)
            )
        # Constituent rows of this workspace's own instruments.
        await self.session.execute(
            update(InstrumentConstituent)
            .where(
                InstrumentConstituent.constituent_company_id == global_company_id,
                InstrumentConstituent.instrument_id.in_(
                    select(Instrument.id).where(Instrument.workspace_id == workspace_id)
                ),
            )
            .values(constituent_company_id=copy_id)
        )

    async def resolve_or_create_company(
        self,
        workspace_id: int | None,
        *,
        name: str,
        ticker: str | None = None,
        isin: str | None = None,
        country_code: str | None = None,
    ) -> Company:
        """Resolve `name`/`ticker`/`isin` to a single stable `Company` row.

        Precedence: ISIN -> ticker -> normalized(name) (spec-083 §4.2). Both
        ingestion paths (CSV import, constituent API upsert) must call this
        instead of matching on raw name, or "Apple Inc"/"Apple Inc."/"AAPL"
        fragment into separate companies and understate look-through overlap.

        An explicitly supplied ISIN always wins: if it matches a company, that
        company is returned even when the ticker points elsewhere. If the ISIN
        matches nothing while the ticker matches a *different* company, the
        row is rejected instead of silently stamping the ISIN onto the
        ticker-matched company (that re-pointed IDEX Corp at INE022Q01020 and
        let a constituent write overwrite its sector).
        """
        isin = isin.strip().upper() if isin else None
        ticker = ticker.strip().upper() if ticker else None
        country_code = normalize_country_code(country_code)
        candidates = await self._scope_candidates(workspace_id)

        isin_company: Company | None = None
        if isin:
            for candidate in candidates:
                if candidate.isin and candidate.isin.strip().upper() == isin:
                    isin_company = candidate
                    break

        ticker_company: Company | None = None
        if ticker:
            for candidate in candidates:
                if not (candidate.ticker and candidate.ticker.strip().upper() == ticker):
                    continue
                # Same ticker string can denote different companies on different
                # markets (e.g. a symbol reused across exchanges); when both sides
                # know the market, require it to match so we don't false-merge.
                if (
                    country_code
                    and candidate.country_code
                    and candidate.country_code.upper() != country_code.upper()
                ):
                    continue
                ticker_company = candidate
                break

        if isin and isin_company is not None:
            # ISIN wins. A ticker that points at a different company is a
            # genuine identity conflict: reject rather than merge.
            if ticker_company is not None and ticker_company is not isin_company:
                raise ValueError(
                    f"company '{name}': ISIN '{isin}' resolves to "
                    f"'{isin_company.name}' but ticker '{ticker}' resolves to "
                    f"'{ticker_company.name}' — they denote different "
                    f"companies. Correct one record first, then re-send the row."
                )
            return isin_company

        if isin and ticker_company is not None and isin_company is None:
            # Explicit ISIN matches nothing: refuse to backfill it onto the
            # company the ticker happens to point at.
            raise ValueError(
                f"company '{name}': no company with ISIN '{isin}' is visible in "
                f"this workspace, but ticker '{ticker}' resolves to "
                f"'{ticker_company.name}'. ISIN and ticker disagree — correct "
                f"one record first (or omit the ISIN to match by ticker alone)."
            )

        if ticker and ticker_company is not None:
            return ticker_company

        normalized_target = normalize_company_name(name)
        for candidate in candidates:
            if normalize_company_name(candidate.name) == normalized_target:
                return candidate

        if country_code is None and isinstance(self.session, AsyncSession):
            country_code = await self._lookup_reference_country_code(isin=isin, ticker=ticker)

        return await self.create(
            Company(
                workspace_id=workspace_id,
                name=name,
                ticker=ticker,
                isin=isin,
                country_code=country_code,
            )
        )

    async def _lookup_reference_country_code(
        self, *, isin: str | None, ticker: str | None
    ) -> str | None:
        ref_repo = ReferenceSecurityRepository(self.session)
        if isin:
            ref = await ref_repo.get_by_isin(isin)
            if ref is not None:
                code = normalize_country_code(ref.country_code)
                if code:
                    return code
        if ticker:
            candidates = await ref_repo.list_by_ticker(ticker)
            codes = {
                code
                for candidate in candidates
                if (code := normalize_country_code(candidate.country_code)) is not None
            }
            if len(codes) == 1:
                return next(iter(codes))
        return None


class ReferenceSecurityRepository(BaseRepository[ReferenceSecurity]):
    async def get_by_isin(self, isin: str) -> ReferenceSecurity | None:
        result = await self.session.execute(
            select(ReferenceSecurity).where(ReferenceSecurity.isin == isin.strip().upper())
        )
        return result.scalar_one_or_none()

    async def get_by_ticker_exchange(
        self, ticker: str, exchange: str | None
    ) -> ReferenceSecurity | None:
        stmt = select(ReferenceSecurity).where(ReferenceSecurity.ticker == ticker.strip().upper())
        stmt = stmt.where(ReferenceSecurity.exchange == exchange) if exchange else stmt
        result = await self.session.execute(stmt)
        rows = result.scalars().all()
        return rows[0] if rows else None

    async def list_by_ticker(self, ticker: str) -> Sequence[ReferenceSecurity]:
        result = await self.session.execute(
            select(ReferenceSecurity).where(ReferenceSecurity.ticker == ticker.strip().upper())
        )
        return result.scalars().all()

    async def list_by_tickers(self, tickers: Sequence[str]) -> dict[str, list[ReferenceSecurity]]:
        """Reference rows for many tickers in one query, keyed by upper-case ticker."""
        normalized = {t.strip().upper() for t in tickers if t and t.strip()}
        if not normalized:
            return {}
        result = await self.session.execute(
            select(ReferenceSecurity).where(ReferenceSecurity.ticker.in_(normalized))
        )
        grouped: dict[str, list[ReferenceSecurity]] = {}
        for row in result.scalars().all():
            grouped.setdefault(row.ticker.upper(), []).append(row)
        return grouped

    async def get_by_amfi_code(self, amfi_code: str) -> ReferenceSecurity | None:
        result = await self.session.execute(
            select(ReferenceSecurity).where(ReferenceSecurity.amfi_code == amfi_code.strip())
        )
        return result.scalar_one_or_none()

    async def find_by_normalized_name(self, name: str) -> ReferenceSecurity | None:
        normalized_target = normalize_company_name(name)
        result = await self.session.execute(select(ReferenceSecurity))
        for row in result.scalars().all():
            if normalize_company_name(row.name) == normalized_target:
                return row
            if any(normalize_company_name(alias) == normalized_target for alias in row.aliases):
                return row
        return None

    async def upsert(self, entity: ReferenceSecurity) -> ReferenceSecurity:
        existing: ReferenceSecurity | None = None
        if entity.isin:
            existing = await self.get_by_isin(entity.isin)
        if existing is None and entity.ticker:
            existing = await self.get_by_ticker_exchange(entity.ticker, entity.exchange)
        if existing is None and entity.amfi_code:
            existing = await self.get_by_amfi_code(entity.amfi_code)

        if existing is None:
            return await self.create(entity)

        existing.isin = entity.isin or existing.isin
        existing.ticker = entity.ticker or existing.ticker
        existing.exchange = entity.exchange or existing.exchange
        existing.amfi_code = entity.amfi_code or existing.amfi_code
        existing.security_type = entity.security_type
        existing.name = entity.name
        existing.aliases = entity.aliases
        existing.country_code = entity.country_code or existing.country_code
        existing.source = entity.source
        existing.fetched_at = entity.fetched_at
        return await self.save(existing)


class InstrumentConstituentRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def delete_snapshot(self, instrument_id: int, as_of_date: date, source: str) -> int:
        result = await self.session.execute(
            select(InstrumentConstituent).where(
                InstrumentConstituent.instrument_id == instrument_id,
                InstrumentConstituent.as_of_date == as_of_date,
                InstrumentConstituent.source == source,
            )
        )
        rows = result.scalars().all()
        for row in rows:
            await self.session.delete(row)
        await self.session.flush()
        return len(rows)

    async def create_many(self, rows: list[InstrumentConstituent]) -> list[InstrumentConstituent]:
        self.session.add_all(rows)
        await self.session.flush()
        return rows

    async def list_snapshot(
        self, instrument_id: int, as_of_date: date, source: str | None = None
    ) -> Sequence[InstrumentConstituent]:
        conditions = [
            InstrumentConstituent.instrument_id == instrument_id,
            InstrumentConstituent.as_of_date == as_of_date,
        ]
        if source is not None:
            conditions.append(InstrumentConstituent.source == source)
        result = await self.session.execute(select(InstrumentConstituent).where(*conditions))
        return result.scalars().all()

    async def get_latest_on_or_before(
        self, instrument_id: int, as_of_date: date, source: str | None = None
    ) -> Sequence[InstrumentConstituent]:
        """Return the rows of exactly one snapshot per instrument.

        The snapshot is the newest by ``(as_of_date, fetched_at)`` among rows
        with ``as_of_date <= as_of_date`` (optionally pinned to ``source``).
        Every row of that snapshot is returned; rows from any other snapshot
        (older date, or same date but a different source with an older
        ``fetched_at``) are not, so look-through reads never double count.
        """
        conditions = [
            InstrumentConstituent.instrument_id == instrument_id,
            InstrumentConstituent.as_of_date <= as_of_date,
        ]
        if source is not None:
            conditions.append(InstrumentConstituent.source == source)
        result = await self.session.execute(
            select(InstrumentConstituent)
            .where(*conditions)
            .order_by(
                InstrumentConstituent.as_of_date.desc(),
                InstrumentConstituent.fetched_at.desc(),
                InstrumentConstituent.source.asc(),
            )
        )
        rows = result.scalars().all()
        if not rows:
            return []
        chosen = rows[0]
        return [
            row
            for row in rows
            if row.as_of_date == chosen.as_of_date and row.source == chosen.source
        ]

    async def get_latest_on_or_before_many(
        self, instrument_ids: Sequence[int], as_of_date: date
    ) -> dict[int, list[InstrumentConstituent]]:
        unique_ids = {i for i in instrument_ids if i is not None}
        if not unique_ids:
            return {}

        result = await self.session.execute(
            select(InstrumentConstituent)
            .where(InstrumentConstituent.instrument_id.in_(unique_ids))
            .where(InstrumentConstituent.as_of_date <= as_of_date)
            .order_by(
                InstrumentConstituent.instrument_id.asc(),
                InstrumentConstituent.as_of_date.desc(),
                InstrumentConstituent.fetched_at.desc(),
                InstrumentConstituent.source.asc(),
            )
        )
        rows = result.scalars().all()
        grouped: dict[int, list[InstrumentConstituent]] = {}
        chosen_key: dict[int, tuple[date, str]] = {}
        for row in rows:
            iid = row.instrument_id
            if iid is None:
                continue
            if iid not in chosen_key:
                # First row for this instrument is the newest snapshot by
                # (as_of_date, fetched_at); only that snapshot's rows count.
                chosen_key[iid] = (row.as_of_date, row.source)
                grouped[iid] = [row]
                continue
            if (row.as_of_date, row.source) == chosen_key[iid]:
                grouped[iid].append(row)
        return grouped

    async def get_single_latest_many(
        self, instrument_ids: Sequence[int], as_of_date: date
    ) -> dict[int, list[InstrumentConstituent]]:
        """Alias of ``get_latest_on_or_before_many``.

        Both return exactly one snapshot per instrument (newest by
        ``(as_of_date, fetched_at)`` so look-through reads never double count);
        the name mirrors ``LatestConstituentSnapshotRepository`` so the shared
        valuation engine can be built on either repository.
        """
        return await self.get_latest_on_or_before_many(instrument_ids, as_of_date)
