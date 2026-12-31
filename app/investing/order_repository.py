from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.pagination import DEFAULT_LIMIT
from app.core.repository import BaseRepository
from app.investing.models import (
    CorporateAction,
    HoldingVerification,
    Instrument,
    InvestingOrder,
    LotConsumption,
    OrderLot,
)

# Advisory-lock namespace for order writes (first int4 of pg_advisory_xact_lock(int, int)).
_ORDER_WRITE_LOCK_NAMESPACE = 1_330_597_700


class InvestingOrderRepository(BaseRepository[InvestingOrder]):
    async def get_by_public_id(self, workspace_id: int, public_id: UUID) -> InvestingOrder | None:
        result = await self.session.execute(
            select(InvestingOrder).where(
                InvestingOrder.workspace_id == workspace_id,
                InvestingOrder.public_id == public_id,
            )
        )
        return result.scalar_one_or_none()

    async def get_by_source_ref(self, workspace_id: int, source_ref: str) -> InvestingOrder | None:
        result = await self.session.execute(
            select(InvestingOrder)
            .where(
                InvestingOrder.workspace_id == workspace_id,
                InvestingOrder.source_ref == source_ref,
            )
            .order_by(InvestingOrder.id.asc())
            .limit(1)
        )
        return result.scalars().first()

    async def lock_idempotent_writes(self, workspace_id: int) -> None:
        """Serialise order creates per workspace (transaction-scoped advisory lock).

        ``source_ref`` has no unique index, so check-then-insert is otherwise
        racy. See ``TransactionRepository.lock_idempotent_writes``.
        """
        await self.session.execute(
            select(func.pg_advisory_xact_lock(_ORDER_WRITE_LOCK_NAMESPACE, workspace_id))
        )

    async def find_possible_duplicate_orders(
        self,
        workspace_id: int,
        *,
        account_id: int,
        symbol: str,
        order_type: str,
        quantity: Decimal,
        price_per_unit: Decimal,
        from_date: datetime,
        to_date: datetime,
    ) -> Sequence[InvestingOrder]:
        """Orders matching account + symbol + side + quantity + price in a window.

        ``to_date`` is exclusive; callers pass the workspace-local calendar day
        converted to UTC. Used only to surface a ``possible_duplicate`` warning,
        never to skip a write silently (fees and rounding differ too much).
        """
        result = await self.session.execute(
            select(InvestingOrder)
            .where(
                InvestingOrder.workspace_id == workspace_id,
                InvestingOrder.account_id == account_id,
                InvestingOrder.symbol == symbol.strip().upper(),
                InvestingOrder.order_type == order_type,
                InvestingOrder.quantity == quantity,
                InvestingOrder.price_per_unit == price_per_unit,
                InvestingOrder.occurred_at >= from_date,
                InvestingOrder.occurred_at < to_date,
            )
            .order_by(InvestingOrder.id.asc())
        )
        return result.scalars().all()

    async def list_by_workspace(
        self,
        workspace_id: int,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
        symbol: str | None = None,
        account_id: int | None = None,
        order_type: str | None = None,
        search: str | None = None,
        sort_by: str = "occurred_at",
        sort_dir: str = "desc",
    ) -> tuple[Sequence[InvestingOrder], int]:
        base = select(InvestingOrder).where(InvestingOrder.workspace_id == workspace_id)
        if symbol is not None:
            base = base.where(InvestingOrder.symbol == symbol.upper())
        if search and search.strip():
            like = f"%{search.strip()}%"
            # Match the order's own symbol or the joined instrument's name so a
            # mutual fund with a numeric folio symbol is searchable by name.
            base = base.outerjoin(Instrument, InvestingOrder.instrument_id == Instrument.id).where(
                or_(InvestingOrder.symbol.ilike(like), Instrument.name.ilike(like))
            )
        if account_id is not None:
            base = base.where(InvestingOrder.account_id == account_id)
        if order_type is not None:
            base = base.where(InvestingOrder.order_type == order_type)
        total = (
            await self.session.execute(select(func.count()).select_from(base.subquery()))
        ).scalar_one()
        sort_column = InvestingOrder.symbol if sort_by == "symbol" else InvestingOrder.occurred_at
        primary_sort = sort_column.asc() if sort_dir == "asc" else sort_column.desc()
        id_sort = InvestingOrder.id.asc() if sort_dir == "asc" else InvestingOrder.id.desc()
        result = await self.session.execute(
            base.order_by(primary_sort, id_sort).limit(limit).offset(offset)
        )
        return result.scalars().all(), total

    async def list_foreign_since(
        self, workspace_id: int, since: datetime
    ) -> Sequence[InvestingOrder]:
        """Non-INR orders on or after ``since``, oldest first (the LRS 180-day marks)."""
        result = await self.session.execute(
            select(InvestingOrder)
            .where(
                InvestingOrder.workspace_id == workspace_id,
                InvestingOrder.occurred_at >= since,
                InvestingOrder.currency != "INR",
            )
            .order_by(InvestingOrder.occurred_at.asc(), InvestingOrder.id.asc())
        )
        return result.scalars().all()

    async def list_by_holding(
        self, workspace_id: int, symbol: str, account_id: int
    ) -> Sequence[InvestingOrder]:
        result = await self.session.execute(
            select(InvestingOrder)
            .where(
                InvestingOrder.workspace_id == workspace_id,
                InvestingOrder.symbol == symbol.upper(),
                InvestingOrder.account_id == account_id,
            )
            .order_by(InvestingOrder.occurred_at.asc(), InvestingOrder.id.asc())
        )
        return result.scalars().all()

    async def bulk_create(self, orders: list[InvestingOrder]) -> list[InvestingOrder]:
        self.session.add_all(orders)
        await self.session.flush()
        for o in orders:
            await self.session.refresh(o)
        return orders

    async def rename_symbol(
        self, workspace_id: int, account_id: int, old_symbol: str, new_symbol: str
    ) -> int:
        result = await self.session.execute(
            update(InvestingOrder)
            .where(
                InvestingOrder.workspace_id == workspace_id,
                InvestingOrder.account_id == account_id,
                InvestingOrder.symbol == old_symbol.upper(),
            )
            .values(symbol=new_symbol.upper(), instrument_id=None, updated_at=datetime.now(UTC))
        )
        await self.session.flush()
        return result.rowcount or 0


class LotRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def delete_for_holding(self, holding_id: int) -> None:
        if holding_id is None:
            raise ValueError("holding_id must not be None")
        await self.session.execute(delete(OrderLot).where(OrderLot.holding_id == holding_id))
        await self.session.flush()

    async def list_open_for_holdings(
        self, workspace_id: int, holding_ids: Sequence[int]
    ) -> dict[int, list[OrderLot]]:
        """Open lots (``remaining_quantity > 0``) for many holdings in ONE query.

        Workspace-scoped on the lot row itself, oldest acquisition first
        (FIFO), so a caller never issues one query per holding.
        """
        ids = {i for i in holding_ids if i is not None}
        if not ids:
            return {}
        rows = (
            (
                await self.session.execute(
                    select(OrderLot)
                    .where(
                        OrderLot.workspace_id == workspace_id,
                        OrderLot.holding_id.in_(ids),
                        OrderLot.remaining_quantity > 0,
                    )
                    .order_by(OrderLot.holding_id, OrderLot.acquired_at, OrderLot.id)
                )
            )
            .scalars()
            .all()
        )
        by_holding: dict[int, list[OrderLot]] = {}
        for row in rows:
            by_holding.setdefault(row.holding_id, []).append(row)
        return by_holding

    async def create_lots(self, lots: list[OrderLot]) -> list[OrderLot]:
        # flush() already populates auto-generated PKs; no refresh() needed.
        self.session.add_all(lots)
        await self.session.flush()
        return lots

    async def create_consumptions(self, consumptions: list[LotConsumption]) -> list[LotConsumption]:
        self.session.add_all(consumptions)
        await self.session.flush()
        return consumptions


class CorporateActionRepository(BaseRepository[CorporateAction]):
    async def get_by_public_id(self, workspace_id: int, public_id: UUID) -> CorporateAction | None:
        result = await self.session.execute(
            select(CorporateAction).where(
                CorporateAction.workspace_id == workspace_id,
                CorporateAction.public_id == public_id,
            )
        )
        return result.scalar_one_or_none()

    async def list_by_holding(
        self, workspace_id: int, symbol: str, account_id: int
    ) -> Sequence[CorporateAction]:
        result = await self.session.execute(
            select(CorporateAction)
            .where(
                CorporateAction.workspace_id == workspace_id,
                CorporateAction.symbol == symbol.upper(),
                CorporateAction.account_id == account_id,
            )
            .order_by(CorporateAction.ex_date.asc(), CorporateAction.id.asc())
        )
        return result.scalars().all()

    async def list_by_workspace(
        self,
        workspace_id: int,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
        symbol: str | None = None,
        account_id: int | None = None,
    ) -> tuple[Sequence[CorporateAction], int]:
        base = select(CorporateAction).where(CorporateAction.workspace_id == workspace_id)
        if symbol is not None:
            base = base.where(CorporateAction.symbol == symbol.upper())
        if account_id is not None:
            base = base.where(CorporateAction.account_id == account_id)
        total = (
            await self.session.execute(select(func.count()).select_from(base.subquery()))
        ).scalar_one()
        result = await self.session.execute(
            base.order_by(CorporateAction.ex_date.desc()).limit(limit).offset(offset)
        )
        return result.scalars().all(), total


class HoldingVerificationRepository(BaseRepository[HoldingVerification]):
    async def list_by_workspace(
        self,
        workspace_id: int,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
        account_id: int | None = None,
    ) -> tuple[Sequence[HoldingVerification], int]:
        base = select(HoldingVerification).where(HoldingVerification.workspace_id == workspace_id)
        if account_id is not None:
            base = base.where(HoldingVerification.account_id == account_id)
        total = (
            await self.session.execute(select(func.count()).select_from(base.subquery()))
        ).scalar_one()
        result = await self.session.execute(
            base
            .order_by(HoldingVerification.created_at.desc(), HoldingVerification.id.desc())
            .limit(limit)
            .offset(offset)
        )
        return result.scalars().all(), total

    async def delete_for_import_batch(self, workspace_id: int, source_import_id: int) -> int:
        result = await self.session.execute(
            delete(HoldingVerification).where(
                HoldingVerification.workspace_id == workspace_id,
                HoldingVerification.source_import_id == source_import_id,
            )
        )
        return result.rowcount or 0
