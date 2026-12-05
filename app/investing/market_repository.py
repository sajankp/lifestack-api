from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import delete, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.pagination import DEFAULT_LIMIT
from app.core.repository import BaseRepository
from app.investing.models import (
    Dividend,
    HoldingPrice,
    PortfolioReport,
    PortfolioSnapshot,
)


class HoldingPriceRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def upsert_price(
        self,
        workspace_id: int,
        holding_id: int,
        price_date: date,
        unit_price,
        source: str = "manual",
    ) -> HoldingPrice:
        existing = (
            await self.session.execute(
                select(HoldingPrice).where(
                    HoldingPrice.workspace_id == workspace_id,
                    HoldingPrice.holding_id == holding_id,
                    HoldingPrice.price_date == price_date,
                )
            )
        ).scalar_one_or_none()
        if existing:
            existing.unit_price = unit_price
            existing.source = source
            self.session.add(existing)
            await self.session.flush()
            return existing
        row = HoldingPrice(
            workspace_id=workspace_id,
            holding_id=holding_id,
            price_date=price_date,
            unit_price=unit_price,
            source=source,
        )
        self.session.add(row)
        await self.session.flush()
        return row

    async def bulk_upsert_prices(
        self,
        workspace_id: int,
        price_date: date,
        prices: list[tuple[int, object]],
        source: str = "manual",
    ) -> None:
        if not prices:
            return
        holding_ids = [holding_id for holding_id, _ in prices]
        existing = (
            (
                await self.session.execute(
                    select(HoldingPrice).where(
                        HoldingPrice.workspace_id == workspace_id,
                        HoldingPrice.holding_id.in_(holding_ids),
                        HoldingPrice.price_date == price_date,
                    )
                )
            )
            .scalars()
            .all()
        )
        existing_map = {row.holding_id: row for row in existing}
        for holding_id, unit_price in prices:
            row = existing_map.get(holding_id)
            if row is not None:
                row.unit_price = unit_price
                row.source = source
                self.session.add(row)
                continue
            self.session.add(
                HoldingPrice(
                    workspace_id=workspace_id,
                    holding_id=holding_id,
                    price_date=price_date,
                    unit_price=unit_price,
                    source=source,
                )
            )
        await self.session.flush()

    async def list_prices(
        self, workspace_id: int, holding_id: int, from_date: date, to_date: date
    ) -> list[HoldingPrice]:
        return list(
            (
                await self.session.execute(
                    select(HoldingPrice)
                    .where(
                        HoldingPrice.workspace_id == workspace_id,
                        HoldingPrice.holding_id == holding_id,
                        HoldingPrice.price_date >= from_date,
                        HoldingPrice.price_date <= to_date,
                    )
                    .order_by(HoldingPrice.price_date.asc())
                )
            )
            .scalars()
            .all()
        )

    async def delete_for_holding(self, workspace_id: int, holding_id: int) -> None:
        if workspace_id is None or holding_id is None:
            raise ValueError("workspace_id and holding_id must not be None")
        await self.session.execute(
            delete(HoldingPrice).where(
                HoldingPrice.workspace_id == workspace_id,
                HoldingPrice.holding_id == holding_id,
            )
        )
        await self.session.flush()

    async def latest_price_on_or_before(
        self, workspace_id: int, holding_id: int, as_of: date
    ) -> HoldingPrice | None:
        return (
            await self.session.execute(
                select(HoldingPrice)
                .where(
                    HoldingPrice.workspace_id == workspace_id,
                    HoldingPrice.holding_id == holding_id,
                    HoldingPrice.price_date <= as_of,
                )
                .order_by(HoldingPrice.price_date.desc())
                .limit(1)
            )
        ).scalar_one_or_none()

    async def latest_prices_on_or_before_bulk(
        self, workspace_id: int, holding_ids: list[int], as_of: date
    ) -> dict[int, HoldingPrice]:
        if not holding_ids:
            return {}
        latest_dates_subquery = (
            select(
                HoldingPrice.holding_id.label("holding_id"),
                func.max(HoldingPrice.price_date).label("max_price_date"),
            )
            .where(
                HoldingPrice.workspace_id == workspace_id,
                HoldingPrice.holding_id.in_(holding_ids),
                HoldingPrice.price_date <= as_of,
            )
            .group_by(HoldingPrice.holding_id)
            .subquery()
        )
        rows = (
            (
                await self.session.execute(
                    select(HoldingPrice)
                    .join(
                        latest_dates_subquery,
                        (HoldingPrice.holding_id == latest_dates_subquery.c.holding_id)
                        & (HoldingPrice.price_date == latest_dates_subquery.c.max_price_date),
                    )
                    .where(HoldingPrice.workspace_id == workspace_id)
                )
            )
            .scalars()
            .all()
        )
        return {row.holding_id: row for row in rows}


class PortfolioSnapshotRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def upsert(self, snapshot: PortfolioSnapshot) -> PortfolioSnapshot:
        """Atomic upsert on (workspace_id, snapshot_date) via ON CONFLICT DO
        UPDATE. Plain check-then-insert let two unlocked callers (e.g. a
        dashboard request and morning_briefing_job) both find no row for
        today and both INSERT, raising IntegrityError on
        uq_snapshot_workspace_date (prod incident 2026-07-18/19)."""
        stmt = pg_insert(PortfolioSnapshot).values(
            workspace_id=snapshot.workspace_id,
            snapshot_date=snapshot.snapshot_date,
            total_value=snapshot.total_value,
            total_cost=snapshot.total_cost,
            holdings_value=snapshot.holdings_value,
            cash_value=snapshot.cash_value,
            currency_code=snapshot.currency_code,
            fx_rates_used=snapshot.fx_rates_used,
            created_at=snapshot.created_at,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["workspace_id", "snapshot_date"],
            set_={
                "total_value": stmt.excluded.total_value,
                "total_cost": stmt.excluded.total_cost,
                "holdings_value": stmt.excluded.holdings_value,
                "cash_value": stmt.excluded.cash_value,
                "currency_code": stmt.excluded.currency_code,
                "fx_rates_used": stmt.excluded.fx_rates_used,
            },
        )
        await self.session.execute(stmt)
        # populate_existing=True: the ON CONFLICT UPDATE above is raw Core DML
        # and bypasses the unit-of-work, so a PortfolioSnapshot already in this
        # session's identity map (e.g. loaded earlier via `latest()`) would
        # otherwise be returned with its stale pre-conflict attribute values.
        return (
            await self.session.execute(
                select(PortfolioSnapshot)
                .where(
                    PortfolioSnapshot.workspace_id == snapshot.workspace_id,
                    PortfolioSnapshot.snapshot_date == snapshot.snapshot_date,
                )
                .execution_options(populate_existing=True)
            )
        ).scalar_one()

    async def delete_for_date(self, workspace_id: int, snapshot_date: date) -> None:
        await self.session.execute(
            delete(PortfolioSnapshot).where(
                PortfolioSnapshot.workspace_id == workspace_id,
                PortfolioSnapshot.snapshot_date == snapshot_date,
            )
        )
        await self.session.flush()

    async def latest(self, workspace_id: int) -> PortfolioSnapshot | None:
        return (
            await self.session.execute(
                select(PortfolioSnapshot)
                .where(PortfolioSnapshot.workspace_id == workspace_id)
                .order_by(PortfolioSnapshot.snapshot_date.desc())
                .limit(1)
            )
        ).scalar_one_or_none()

    async def latest_before(
        self, workspace_id: int, snapshot_date: date
    ) -> PortfolioSnapshot | None:
        return (
            await self.session.execute(
                select(PortfolioSnapshot)
                .where(
                    PortfolioSnapshot.workspace_id == workspace_id,
                    PortfolioSnapshot.snapshot_date < snapshot_date,
                )
                .order_by(PortfolioSnapshot.snapshot_date.desc())
                .limit(1)
            )
        ).scalar_one_or_none()

    async def list_range(
        self,
        workspace_id: int,
        from_date: date | None = None,
        to_date: date | None = None,
    ) -> list[PortfolioSnapshot]:
        query = select(PortfolioSnapshot).where(PortfolioSnapshot.workspace_id == workspace_id)
        if from_date is not None:
            query = query.where(PortfolioSnapshot.snapshot_date >= from_date)
        if to_date is not None:
            query = query.where(PortfolioSnapshot.snapshot_date <= to_date)
        query = query.order_by(PortfolioSnapshot.snapshot_date.asc())
        return list((await self.session.execute(query)).scalars().all())


class DividendRepository(BaseRepository[Dividend]):
    async def get_by_public_id(self, workspace_id: int, public_id: UUID) -> Dividend | None:
        result = await self.session.execute(
            select(Dividend).where(
                Dividend.workspace_id == workspace_id,
                Dividend.public_id == public_id,
            )
        )
        return result.scalar_one_or_none()

    async def get_by_external_ref(
        self, workspace_id: int, account_id: int, external_ref: str
    ) -> Dividend | None:
        result = await self.session.execute(
            select(Dividend).where(
                Dividend.workspace_id == workspace_id,
                Dividend.account_id == account_id,
                Dividend.external_ref == external_ref,
            )
        )
        return result.scalar_one_or_none()

    async def get_by_fallback_key(
        self, workspace_id: int, account_id: int, symbol: str | None, pay_date: date
    ) -> Dividend | None:
        """Fallback import identity for rows without external_ref (spec-073
        INV-5): (workspace, account, symbol, pay_date). symbol is normalized
        upper() by the caller; None matches account-level income rows."""
        result = await self.session.execute(
            select(Dividend).where(
                Dividend.workspace_id == workspace_id,
                Dividend.account_id == account_id,
                Dividend.symbol == symbol,
                Dividend.pay_date == pay_date,
                Dividend.external_ref.is_(None),
            )
        )
        return result.scalar_one_or_none()

    async def list_by_workspace(
        self,
        workspace_id: int,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
        account_id: int | None = None,
        symbol: str | None = None,
    ) -> tuple[Sequence[Dividend], int]:
        base = select(Dividend).where(Dividend.workspace_id == workspace_id)
        if account_id is not None:
            base = base.where(
                or_(
                    Dividend.account_id == account_id,
                    Dividend.credit_account_id == account_id,
                )
            )
        if symbol is not None:
            base = base.where(Dividend.symbol == symbol.upper())
        total = (
            await self.session.execute(select(func.count()).select_from(base.subquery()))
        ).scalar_one()
        result = await self.session.execute(
            base.order_by(Dividend.pay_date.desc(), Dividend.id.desc()).limit(limit).offset(offset)
        )
        return result.scalars().all(), total

    async def sum_gross_by_holding(
        self,
        workspace_id: int,
        holding_id: int,
        *,
        from_date: date | None = None,
        to_date: date | None = None,
    ) -> list[tuple[str, int, Decimal]]:
        """Return ``(currency, event_count, gross_total)`` per currency for one holding.

        Aggregated in SQL (one query, no per-dividend loading).
        """
        query = (
            select(Dividend.currency, func.count(Dividend.id), func.sum(Dividend.gross_amount))
            .where(Dividend.workspace_id == workspace_id, Dividend.holding_id == holding_id)
            .group_by(Dividend.currency)
            .order_by(Dividend.currency)
        )
        if from_date is not None:
            query = query.where(Dividend.pay_date >= from_date)
        if to_date is not None:
            query = query.where(Dividend.pay_date <= to_date)
        rows = (await self.session.execute(query)).all()
        return [(row[0], int(row[1]), Decimal(row[2])) for row in rows]


class PortfolioReportRepository:
    """Append-only report history (spec-107).

    ``create`` upserts with ON CONFLICT DO NOTHING on
    ``(workspace_id, as_of, run_id)``: a biweekly re-run never overwrites an
    existing row, and returns the existing record when present.
    """

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create_if_absent(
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
    ) -> tuple[PortfolioReport, bool]:
        """Insert one report row, or return the existing one for the run.

        Returns ``(row, created)``; ``created`` is False when the run already existed.

        Idempotent on ``(workspace_id, as_of, run_id)`` — append-only
        semantics: conflicting inserts are silently dropped, so a biweekly
        re-run never overwrites an existing row.
        """
        stmt = (
            pg_insert(PortfolioReport)
            .values(
                workspace_id=workspace_id,
                as_of=as_of,
                run_id=run_id,
                scalars_json=scalars_json if scalars_json is not None else {},
                foundation_json=foundation_json if foundation_json is not None else {},
                actions_md=actions_md,
                theme_weights=theme_weights if theme_weights is not None else {},
                harvest_candidates=harvest_candidates if harvest_candidates is not None else [],
                lrs_headroom_inr=lrs_headroom_inr,
                tax_buckets=tax_buckets if tax_buckets is not None else {},
            )
            .on_conflict_do_nothing(index_elements=["workspace_id", "as_of", "run_id"])
            .returning(PortfolioReport.id)
        )
        created = (await self.session.execute(stmt)).scalar_one_or_none() is not None
        # populate_existing: ON CONFLICT DO NOTHING is raw Core DML that
        # bypasses the unit-of-work, so re-select to return the row that
        # actually landed (new or pre-existing), complete with server-side
        # defaults (id, public_id, created_at).
        result = await self.session.execute(
            select(PortfolioReport)
            .where(
                PortfolioReport.workspace_id == workspace_id,
                PortfolioReport.as_of == as_of,
                PortfolioReport.run_id == run_id,
            )
            .execution_options(populate_existing=True)
        )
        return result.scalar_one(), created

    async def create(self, **fields: Any) -> PortfolioReport:
        """Insert one report row, or return the existing one (see ``create_if_absent``)."""
        row, _ = await self.create_if_absent(**fields)
        return row

    async def get_by_public_id(self, workspace_id: int, public_id: UUID) -> PortfolioReport | None:
        result = await self.session.execute(
            select(PortfolioReport).where(
                PortfolioReport.workspace_id == workspace_id,
                PortfolioReport.public_id == public_id,
            )
        )
        return result.scalar_one_or_none()

    async def list_by_workspace_range(
        self,
        workspace_id: int,
        from_date: date | None = None,
        to_date: date | None = None,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
    ) -> tuple[Sequence[PortfolioReport], int]:
        base = select(PortfolioReport).where(PortfolioReport.workspace_id == workspace_id)
        if from_date is not None:
            base = base.where(PortfolioReport.as_of >= from_date)
        if to_date is not None:
            base = base.where(PortfolioReport.as_of <= to_date)
        total = (
            await self.session.execute(select(func.count()).select_from(base.subquery()))
        ).scalar_one()
        result = await self.session.execute(
            base
            .order_by(PortfolioReport.as_of.desc(), PortfolioReport.id.desc())
            .limit(limit)
            .offset(offset)
        )
        return result.scalars().all(), total
