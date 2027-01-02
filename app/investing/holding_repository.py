from collections.abc import Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.core.pagination import DEFAULT_LIMIT
from app.core.repository import BaseRepository
from app.investing.models import (
    CashBalance,
    Holding,
    HoldingCompliance,
    Instrument,
)


class HoldingRepository(BaseRepository[Holding]):
    @staticmethod
    def _filtered_query(
        workspace_id: int,
        *,
        quantity_state: str = "all",
        symbol: str | None = None,
        account_id: int | None = None,
        currency: str | None = None,
        instrument_type: str | None = None,
    ):
        """Build the filtered holdings SELECT shared by the counted and row-only reads."""
        base = select(Holding).where(Holding.workspace_id == workspace_id)
        if quantity_state == "nonzero":
            base = base.where(Holding.quantity != 0)
        elif quantity_state == "zero":
            base = base.where(Holding.quantity == 0)
        elif quantity_state != "all":
            raise ValueError("quantity_state must be one of: all, nonzero, zero")
        if symbol:
            base = base.where(Holding.symbol == symbol.upper().strip())
        if account_id is not None:
            base = base.where(Holding.account_id == account_id)
        if currency:
            base = base.where(Holding.currency == currency.upper().strip())
        if instrument_type:
            base = base.where(
                Holding.instrument_id.in_(
                    select(Instrument.id).where(Instrument.instrument_type == instrument_type)
                )
            )
        return base

    @staticmethod
    def _order_by(sort_by: str, sort_direction: str):
        sort_columns = {
            "symbol": Holding.symbol,
            "quantity": Holding.quantity,
            "book_value": Holding.quantity * Holding.avg_cost,
            "created_at": Holding.created_at,
            "updated_at": Holding.updated_at,
        }
        if sort_by not in sort_columns:
            raise ValueError(
                "sort_by must be one of: symbol, quantity, book_value, created_at, updated_at"
            )
        if sort_direction not in {"asc", "desc"}:
            raise ValueError("sort_direction must be either asc or desc")
        sort_column = sort_columns[sort_by]
        return sort_column.asc() if sort_direction == "asc" else sort_column.desc()

    async def get_all(
        self,
        workspace_id: int,
        limit: int | None = DEFAULT_LIMIT,
        offset: int = 0,
        *,
        quantity_state: str = "all",
        symbol: str | None = None,
        account_id: int | None = None,
        currency: str | None = None,
        instrument_type: str | None = None,
        sort_by: str = "created_at",
        sort_direction: str = "desc",
    ) -> tuple[Sequence[Holding], int]:
        base = self._filtered_query(
            workspace_id,
            quantity_state=quantity_state,
            symbol=symbol,
            account_id=account_id,
            currency=currency,
            instrument_type=instrument_type,
        )

        total = (
            await self.session.execute(select(func.count()).select_from(base.subquery()))
        ).scalar_one()
        order_by = self._order_by(sort_by, sort_direction)
        result = await self.session.execute(
            base.order_by(order_by, Holding.public_id.asc()).limit(limit).offset(offset)
        )
        return result.scalars().all(), total

    async def get_all_rows(
        self,
        workspace_id: int,
        limit: int | None = DEFAULT_LIMIT,
        offset: int = 0,
        *,
        quantity_state: str = "all",
        symbol: str | None = None,
        account_id: int | None = None,
        currency: str | None = None,
        instrument_type: str | None = None,
        sort_by: str = "created_at",
        sort_direction: str = "desc",
    ) -> Sequence[Holding]:
        """Holding rows without the total count.

        ``get_all`` always runs a ``count(*)`` sub-query for the paginated
        router paths. Every internal caller discards the total
        (``holdings, _ = await ...``), so for them that second round trip is
        pure waste. spec-118.
        """
        base = self._filtered_query(
            workspace_id,
            quantity_state=quantity_state,
            symbol=symbol,
            account_id=account_id,
            currency=currency,
            instrument_type=instrument_type,
        )
        order_by = self._order_by(sort_by, sort_direction)
        result = await self.session.execute(
            base.order_by(order_by, Holding.public_id.asc()).limit(limit).offset(offset)
        )
        return result.scalars().all()

    async def get_by_public_id(self, workspace_id: int, public_id: UUID) -> Holding | None:
        result = await self.session.execute(
            select(Holding).where(
                Holding.workspace_id == workspace_id,
                Holding.public_id == public_id,
            )
        )
        return result.scalar_one_or_none()

    async def get_by_id_in_workspace(self, workspace_id: int, holding_id: int) -> Holding | None:
        result = await self.session.execute(
            select(Holding).where(
                Holding.workspace_id == workspace_id,
                Holding.id == holding_id,
            )
        )
        return result.scalar_one_or_none()

    async def get_by_unique_key(
        self, workspace_id: int, symbol: str, account_id: int
    ) -> Holding | None:
        result = await self.session.execute(
            select(Holding).where(
                Holding.workspace_id == workspace_id,
                Holding.symbol == symbol,
                Holding.account_id == account_id,
            )
        )
        return result.scalar_one_or_none()

    async def upsert(
        self,
        holding: Holding,
    ) -> Holding:
        """Atomic upsert on (workspace_id, symbol, account_id).

        Plain check-then-insert let two concurrent order placements for the
        same symbol and account both find no existing holding and both
        INSERT, raising IntegrityError on uq_holding_workspace_symbol_account
        and returning 500 to the caller. The ON CONFLICT DO UPDATE makes the
        write idempotent under concurrency.
        """
        stmt = pg_insert(Holding).values(
            public_id=holding.public_id,
            workspace_id=holding.workspace_id,
            user_id=holding.user_id,
            instrument_id=holding.instrument_id,
            symbol=holding.symbol,
            account_id=holding.account_id,
            quantity=holding.quantity,
            avg_cost=holding.avg_cost,
            currency=holding.currency,
            source_type=holding.source_type,
            source_ref=holding.source_ref,
            source_import_id=holding.source_import_id,
            created_at=holding.created_at,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["workspace_id", "symbol", "account_id"],
            set_={
                "quantity": stmt.excluded.quantity,
                "avg_cost": stmt.excluded.avg_cost,
                "instrument_id": stmt.excluded.instrument_id,
                "updated_at": func.now(),
            },
        )
        await self.session.execute(stmt)
        # The ON CONFLICT UPDATE above is raw Core DML and bypasses the
        # unit-of-work, so a Holding already in this session's identity map
        # would otherwise be returned with its stale pre-conflict values.
        result = await self.session.execute(
            select(Holding)
            .where(
                Holding.workspace_id == holding.workspace_id,
                Holding.symbol == holding.symbol,
                Holding.account_id == holding.account_id,
            )
            .execution_options(populate_existing=True)
        )
        return result.scalar_one()


class CashBalanceRepository(BaseRepository[CashBalance]):
    async def get_all(
        self,
        workspace_id: int,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
        account_id: int | None = None,
    ) -> tuple[Sequence[CashBalance], int]:
        base = select(CashBalance).where(CashBalance.workspace_id == workspace_id)
        if account_id is not None:
            base = base.where(CashBalance.account_id == account_id)
        total = (
            await self.session.execute(select(func.count()).select_from(base.subquery()))
        ).scalar_one()
        result = await self.session.execute(
            base.order_by(CashBalance.as_of.desc()).limit(limit).offset(offset)
        )
        return result.scalars().all(), total

    async def get_by_public_id(self, workspace_id: int, public_id: UUID) -> CashBalance | None:
        result = await self.session.execute(
            select(CashBalance).where(
                CashBalance.workspace_id == workspace_id,
                CashBalance.public_id == public_id,
            )
        )
        return result.scalar_one_or_none()

    async def get_by_trigger_ref(self, workspace_id: int, trigger_ref: UUID) -> CashBalance | None:
        result = await self.session.execute(
            select(CashBalance).where(
                CashBalance.workspace_id == workspace_id,
                CashBalance.trigger_ref == trigger_ref,
            )
        )
        return result.scalar_one_or_none()

    async def get_by_trigger_ref_and_account(
        self, workspace_id: int, trigger_ref: UUID, account_id: int
    ) -> CashBalance | None:
        """Account-scoped variant of get_by_trigger_ref.

        A single capital transfer can produce two snapshots sharing one
        trigger_ref (an investing-to-investing transfer writes both a
        from-side and a to-side snapshot), so callers that need one specific
        side must disambiguate by account_id.
        """
        result = await self.session.execute(
            select(CashBalance).where(
                CashBalance.workspace_id == workspace_id,
                CashBalance.trigger_ref == trigger_ref,
                CashBalance.account_id == account_id,
            )
        )
        return result.scalar_one_or_none()

    async def count_newer_than(
        self, workspace_id: int, account_id: int, currency: str, created_after: datetime
    ) -> int:
        result = await self.session.execute(
            select(func.count()).where(
                CashBalance.workspace_id == workspace_id,
                CashBalance.account_id == account_id,
                CashBalance.currency == currency,
                CashBalance.created_at > created_after,
            )
        )
        return result.scalar_one()

    async def get_latest_for_account_currency(
        self, workspace_id: int, account_id: int, currency: str
    ) -> CashBalance | None:
        result = await self.session.execute(
            select(CashBalance)
            .where(
                CashBalance.workspace_id == workspace_id,
                CashBalance.account_id == account_id,
                CashBalance.currency == currency,
            )
            .order_by(CashBalance.created_at.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def get_latest_per_account_currency(
        self, workspace_id: int, as_of: datetime | None = None
    ) -> Sequence[CashBalance]:
        """Return the single latest CashBalance row per (account_id, currency) pair."""
        order_by_clause = [CashBalance.created_at.desc(), CashBalance.as_of.desc()]
        subq_stmt = select(
            CashBalance.id,
            func
            .row_number()
            .over(
                partition_by=[CashBalance.account_id, CashBalance.currency],
                order_by=order_by_clause,
            )
            .label("rn"),
        ).where(CashBalance.workspace_id == workspace_id)

        if as_of is not None:
            subq_stmt = subq_stmt.where(CashBalance.as_of <= as_of)

        subq = subq_stmt.subquery()
        result = await self.session.execute(
            select(CashBalance)
            .join(subq, CashBalance.id == subq.c.id)
            .where(CashBalance.workspace_id == workspace_id, subq.c.rn == 1)
        )
        return result.scalars().all()

    async def get_derived_for_account_currency(
        self,
        workspace_id: int,
        account_id: int,
        currency: str,
        as_of: datetime | None = None,
    ) -> Decimal:
        """Compute live (or as-of) derived brokerage cash from opening_balance + events (spec-122)."""
        from app.application.cash_balance import compute_account_cash_balance  # noqa: PLC0415

        _ = currency
        return await compute_account_cash_balance(
            self.session, workspace_id, account_id, as_of=as_of
        )

    async def get_derived_per_account_currency(
        self,
        workspace_id: int,
        as_of: datetime | None = None,
        accounts: Sequence | None = None,
    ):
        """Compute derived cash rows for brokerage accounts (spec-122)."""
        from app.application.cash_balance import compute_brokerage_cash_balances  # noqa: PLC0415

        return await compute_brokerage_cash_balances(
            self.session, workspace_id, as_of=as_of, accounts=accounts
        )


class HoldingComplianceRepository(BaseRepository[HoldingCompliance]):
    async def get_by_holding(self, workspace_id: int, holding_id: int) -> HoldingCompliance | None:
        result = await self.session.execute(
            select(HoldingCompliance).where(
                HoldingCompliance.workspace_id == workspace_id,
                HoldingCompliance.holding_id == holding_id,
            )
        )
        return result.scalar_one_or_none()

    async def get_by_holdings(
        self, workspace_id: int, holding_ids: Sequence[int]
    ) -> dict[int, HoldingCompliance]:
        """Compliance rows for the given holding ids, one query for all of them."""
        ids = set(holding_ids)
        if not ids:
            return {}
        result = await self.session.execute(
            select(HoldingCompliance).where(
                HoldingCompliance.workspace_id == workspace_id,
                HoldingCompliance.holding_id.in_(ids),
            )
        )
        return {row.holding_id: row for row in result.scalars().all()}

    async def upsert(
        self,
        workspace_id: int,
        holding_id: int,
        *,
        verdict: str,
        sources: list[dict[str, Any]],
        as_of_date: date,
        impure_income_pct: Decimal | None,
    ) -> HoldingCompliance:
        """Atomically insert or replace the single compliance row for a holding.

        Uses ``INSERT .. ON CONFLICT DO UPDATE`` on the
        ``(workspace_id, holding_id)`` unique key so two concurrent first
        writes cannot raise an IntegrityError or create duplicates.
        """
        now = datetime.now(UTC)
        values = {
            "verdict": verdict,
            "sources": sources,
            "as_of_date": as_of_date,
            "impure_income_pct": impure_income_pct,
        }
        stmt = (
            pg_insert(HoldingCompliance)
            .values(
                public_id=uuid4(),
                workspace_id=workspace_id,
                holding_id=holding_id,
                created_at=now,
                updated_at=now,
                **values,
            )
            .on_conflict_do_update(
                constraint="uq_investing_holding_compliance_workspace_holding",
                set_={**values, "updated_at": now},
            )
            .returning(HoldingCompliance)
            .execution_options(populate_existing=True)
        )
        return (await self.session.execute(stmt)).scalar_one()
