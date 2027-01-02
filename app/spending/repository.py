from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy import and_, case, func, literal, or_, select, union_all

from app.core.pagination import DEFAULT_LIMIT
from app.core.repository import BaseRepository
from app.finance.models import Account, CapitalTransfer
from app.investing.models import Dividend, InvestingOrder
from app.spending.models import (
    CategoryGroup,
    FinancialKpi,
    RecurringTransaction,
    SpendingBudget,
    SpendingCategory,
    SpendingTag,
    SpendingTransaction,
    SpendingTransactionTag,
    TransactionSort,
)

# Advisory-lock namespace (first int4 of pg_advisory_xact_lock(int, int)); the
# second key is the workspace id. Arbitrary but fixed.
_IDEMPOTENT_WRITE_LOCK_NAMESPACE = 1_397_772_356


def _transaction_order_by(sort: TransactionSort | None) -> list:  # type: ignore[type-arg]
    """Build the ORDER BY clause for a transaction listing.

    ``created_at`` (then ``id``) is always appended as a tiebreaker so results
    are deterministic and pagination stays stable when the primary sort key
    ties. ``sort=None`` preserves the historical default (newest-created first).
    """
    clauses = []
    if sort == TransactionSort.date_desc:
        clauses.append(SpendingTransaction.occurred_at.desc())
    elif sort == TransactionSort.date_asc:
        clauses.append(SpendingTransaction.occurred_at.asc())
    elif sort == TransactionSort.amount_desc:
        clauses.append(SpendingTransaction.amount.desc())
    elif sort == TransactionSort.amount_asc:
        clauses.append(SpendingTransaction.amount.asc())

    clauses.extend([SpendingTransaction.created_at.desc(), SpendingTransaction.id.desc()])
    return clauses


@dataclass
class LedgerRow:
    """Unified row type returned by get_ledger_page representing either a
    spending transaction, capital transfer, investing order, or dividend event."""

    id: int
    public_id: UUID
    occurred_at: datetime
    amount: Decimal
    entry_kind: str  # "transaction" | "transfer_out" | "transfer_in" | "order_buy" | "order_sell" | "dividend"
    type: str | None  # "income" | "expense" | None (None for transfers/orders/dividends)
    description: str | None
    wallet_name: str | None
    labels: str | None
    source_type: str
    category_id: int | None
    created_at: datetime


class CategoryGroupRepository(BaseRepository[CategoryGroup]):
    async def get_all(
        self, workspace_id: int, limit: int = DEFAULT_LIMIT, offset: int = 0
    ) -> tuple[Sequence[CategoryGroup], int]:
        base = select(CategoryGroup).where(CategoryGroup.workspace_id == workspace_id)
        total = (
            await self.session.execute(select(func.count()).select_from(base.subquery()))
        ).scalar_one()
        result = await self.session.execute(
            base
            .order_by(CategoryGroup.created_at.desc(), CategoryGroup.id.desc())
            .limit(limit)
            .offset(offset)
        )
        return result.scalars().all(), total

    async def get_by_public_id(self, workspace_id: int, public_id: UUID) -> CategoryGroup | None:
        result = await self.session.execute(
            select(CategoryGroup).where(
                CategoryGroup.workspace_id == workspace_id,
                CategoryGroup.public_id == public_id,
            )
        )
        return result.scalar_one_or_none()

    async def get_by_id(self, workspace_id: int, group_id: int) -> CategoryGroup | None:
        result = await self.session.execute(
            select(CategoryGroup).where(
                CategoryGroup.workspace_id == workspace_id,
                CategoryGroup.id == group_id,
            )
        )
        return result.scalar_one_or_none()

    async def get_by_normalized_name(
        self, workspace_id: int, normalized_name: str
    ) -> CategoryGroup | None:
        result = await self.session.execute(
            select(CategoryGroup).where(
                CategoryGroup.workspace_id == workspace_id,
                CategoryGroup.normalized_name == normalized_name,
            )
        )
        return result.scalar_one_or_none()

    async def get_by_ids(self, workspace_id: int, ids: set[int]) -> dict[int, CategoryGroup]:
        if not ids:
            return {}
        result = await self.session.execute(
            select(CategoryGroup).where(
                CategoryGroup.workspace_id == workspace_id,
                CategoryGroup.id.in_(ids),
            )
        )
        return {group.id: group for group in result.scalars().all() if group.id is not None}


class CategoryRepository(BaseRepository[SpendingCategory]):
    async def get_all(
        self, workspace_id: int, limit: int = DEFAULT_LIMIT, offset: int = 0
    ) -> tuple[Sequence[SpendingCategory], int]:
        base = select(SpendingCategory).where(SpendingCategory.workspace_id == workspace_id)
        total = (
            await self.session.execute(select(func.count()).select_from(base.subquery()))
        ).scalar_one()
        result = await self.session.execute(
            base
            .order_by(SpendingCategory.created_at.desc(), SpendingCategory.id.desc())
            .limit(limit)
            .offset(offset)
        )
        return result.scalars().all(), total

    async def get_by_public_id(self, workspace_id: int, public_id: UUID) -> SpendingCategory | None:
        result = await self.session.execute(
            select(SpendingCategory).where(
                SpendingCategory.workspace_id == workspace_id,
                SpendingCategory.public_id == public_id,
            )
        )
        return result.scalar_one_or_none()

    async def get_by_id(self, workspace_id: int, category_id: int) -> SpendingCategory | None:
        result = await self.session.execute(
            select(SpendingCategory).where(
                SpendingCategory.workspace_id == workspace_id,
                SpendingCategory.id == category_id,
            )
        )
        return result.scalar_one_or_none()

    async def get_by_normalized_name(
        self, workspace_id: int, normalized_name: str
    ) -> SpendingCategory | None:
        result = await self.session.execute(
            select(SpendingCategory).where(
                SpendingCategory.workspace_id == workspace_id,
                SpendingCategory.normalized_name == normalized_name,
            )
        )
        return result.scalar_one_or_none()

    async def get_by_ids(self, workspace_id: int, ids: set[int]) -> dict[int, SpendingCategory]:
        if not ids:
            return {}
        result = await self.session.execute(
            select(SpendingCategory).where(
                SpendingCategory.workspace_id == workspace_id,
                SpendingCategory.id.in_(ids),
            )
        )
        return {
            category.id: category for category in result.scalars().all() if category.id is not None
        }

    async def has_usage(self, category_id: int) -> bool:
        tx_exists = (
            await self.session.execute(
                select(SpendingTransaction.id)
                .where(SpendingTransaction.category_id == category_id)
                .limit(1)
            )
        ).scalar_one_or_none()
        if tx_exists is not None:
            return True

        budget_exists = (
            await self.session.execute(
                select(SpendingBudget.id).where(SpendingBudget.category_id == category_id).limit(1)
            )
        ).scalar_one_or_none()
        if budget_exists is not None:
            return True

        recurring_exists = (
            await self.session.execute(
                select(RecurringTransaction.id)
                .where(RecurringTransaction.category_id == category_id)
                .limit(1)
            )
        ).scalar_one_or_none()
        return recurring_exists is not None

    async def create_many(self, categories: list[SpendingCategory]) -> None:
        """Bulk insert categories (used during workspace provisioning)."""
        for category in categories:
            self.session.add(category)
        await self.session.flush()

    async def reassign_transactions(
        self, workspace_id: int, source_ids: list[int], target_id: int
    ) -> int:
        stmt = (
            sa
            .update(SpendingTransaction)
            .where(
                SpendingTransaction.workspace_id == workspace_id,
                SpendingTransaction.category_id.in_(source_ids),
            )
            .values(category_id=target_id)
        )
        result = await self.session.execute(stmt)
        return result.rowcount

    async def reassign_recurring_rules(
        self, workspace_id: int, source_ids: list[int], target_id: int
    ) -> int:
        stmt = (
            sa
            .update(RecurringTransaction)
            .where(
                RecurringTransaction.workspace_id == workspace_id,
                RecurringTransaction.category_id.in_(source_ids),
            )
            .values(category_id=target_id)
        )
        result = await self.session.execute(stmt)
        return result.rowcount

    async def ungroup_categories(self, workspace_id: int, group_id: int) -> None:
        stmt = (
            sa
            .update(SpendingCategory)
            .where(
                SpendingCategory.workspace_id == workspace_id,
                SpendingCategory.category_group_id == group_id,
            )
            .values(category_group_id=None)
        )
        await self.session.execute(stmt)


class TagRepository(BaseRepository[SpendingTag]):
    async def get_all(
        self,
        workspace_id: int,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
        search: str | None = None,
    ) -> tuple[Sequence[SpendingTag], int]:
        base = select(SpendingTag).where(SpendingTag.workspace_id == workspace_id)
        if search and search.strip():
            base = base.where(SpendingTag.name.ilike(f"%{search.strip()}%"))
        total = (
            await self.session.execute(select(func.count()).select_from(base.subquery()))
        ).scalar_one()
        result = await self.session.execute(
            base.order_by(SpendingTag.name.asc()).limit(limit).offset(offset)
        )
        return result.scalars().all(), total

    async def get_by_public_id(self, workspace_id: int, public_id: UUID) -> SpendingTag | None:
        result = await self.session.execute(
            select(SpendingTag).where(
                SpendingTag.workspace_id == workspace_id,
                SpendingTag.public_id == public_id,
            )
        )
        return result.scalar_one_or_none()

    async def get_by_normalized_name(
        self, workspace_id: int, normalized_name: str
    ) -> SpendingTag | None:
        result = await self.session.execute(
            select(SpendingTag).where(
                SpendingTag.workspace_id == workspace_id,
                SpendingTag.normalized_name == normalized_name,
            )
        )
        return result.scalar_one_or_none()

    async def get_by_ids(self, workspace_id: int, ids: set[int]) -> dict[int, SpendingTag]:
        if not ids:
            return {}
        result = await self.session.execute(
            select(SpendingTag).where(
                SpendingTag.workspace_id == workspace_id,
                SpendingTag.id.in_(ids),
            )
        )
        return {tag.id: tag for tag in result.scalars().all() if tag.id is not None}

    async def get_for_transactions(
        self, workspace_id: int, transaction_ids: set[int]
    ) -> dict[int, list[SpendingTag]]:
        if not transaction_ids:
            return {}
        result = await self.session.execute(
            select(SpendingTransactionTag.transaction_id, SpendingTag)
            .join(SpendingTag, SpendingTag.id == SpendingTransactionTag.tag_id)
            .where(
                SpendingTransactionTag.workspace_id == workspace_id,
                SpendingTransactionTag.transaction_id.in_(transaction_ids),
            )
            .order_by(SpendingTag.name.asc())
        )
        grouped: dict[int, list[SpendingTag]] = {}
        for transaction_id, tag in result.all():
            grouped.setdefault(transaction_id, []).append(tag)
        return grouped

    async def replace_transaction_tags(
        self, workspace_id: int, transaction_id: int, tag_ids: set[int]
    ) -> None:
        await self.session.execute(
            sa.delete(SpendingTransactionTag).where(
                SpendingTransactionTag.workspace_id == workspace_id,
                SpendingTransactionTag.transaction_id == transaction_id,
            )
        )
        if tag_ids:
            self.session.add_all([
                SpendingTransactionTag(
                    workspace_id=workspace_id,
                    transaction_id=transaction_id,
                    tag_id=tag_id,
                )
                for tag_id in tag_ids
            ])
        await self.session.flush()


class TransactionRepository(BaseRepository[SpendingTransaction]):
    async def get_all(
        self,
        workspace_id: int,
        category_id: int | None = None,
        account_id: int | None = None,
        unassigned_only: bool = False,
        type_filter: str | None = None,
        from_date: datetime | None = None,
        to_date: datetime | None = None,
        search: str | None = None,
        amount: Decimal | None = None,
        tag_id: int | None = None,
        sort: TransactionSort | None = None,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
    ) -> tuple[Sequence[SpendingTransaction], int]:
        base = select(SpendingTransaction).where(SpendingTransaction.workspace_id == workspace_id)
        if category_id is not None:
            base = base.where(SpendingTransaction.category_id == category_id)
        if unassigned_only:
            base = base.where(SpendingTransaction.account_id.is_(None))
        elif account_id is not None:
            base = base.where(SpendingTransaction.account_id == account_id)
        if type_filter is not None:
            base = base.where(SpendingTransaction.type == type_filter)
        if from_date is not None:
            base = base.where(SpendingTransaction.occurred_at >= from_date)
        if to_date is not None:
            base = base.where(SpendingTransaction.occurred_at <= to_date)
        if amount is not None:
            base = base.where(SpendingTransaction.amount == amount)
        if search and search.strip():
            search_pattern = f"%{search.strip()}%"
            matching_tag = (
                select(SpendingTransactionTag.transaction_id)
                .join(SpendingTag, SpendingTag.id == SpendingTransactionTag.tag_id)
                .where(
                    SpendingTransactionTag.workspace_id == workspace_id,
                    SpendingTransactionTag.transaction_id == SpendingTransaction.id,
                    SpendingTag.name.ilike(search_pattern),
                )
                .correlate(SpendingTransaction)
                .exists()
            )
            base = base.where(
                sa.or_(
                    SpendingTransaction.description.ilike(search_pattern),
                    SpendingTransaction.wallet_name.ilike(search_pattern),
                    SpendingTransaction.labels.ilike(search_pattern),
                    matching_tag,
                )
            )
        if tag_id is not None:
            base = base.where(
                select(SpendingTransactionTag.transaction_id)
                .where(
                    SpendingTransactionTag.workspace_id == workspace_id,
                    SpendingTransactionTag.transaction_id == SpendingTransaction.id,
                    SpendingTransactionTag.tag_id == tag_id,
                )
                .correlate(SpendingTransaction)
                .exists()
            )
        total = (
            await self.session.execute(select(func.count()).select_from(base.subquery()))
        ).scalar_one()
        result = await self.session.execute(
            base.order_by(*_transaction_order_by(sort)).limit(limit).offset(offset)
        )
        return result.scalars().all(), total

    async def get_by_source_ref(
        self, workspace_id: int, source_type: str, source_ref: str
    ) -> SpendingTransaction | None:
        # There is no unique index on (workspace, source_type, source_ref), so a
        # historic race could have left two rows. Return the oldest rather than
        # raising MultipleResultsFound and wedging every retry of that ref.
        result = await self.session.execute(
            select(SpendingTransaction)
            .where(
                SpendingTransaction.workspace_id == workspace_id,
                SpendingTransaction.source_type == source_type,
                SpendingTransaction.source_ref == source_ref,
            )
            .order_by(SpendingTransaction.id.asc())
            .limit(1)
        )
        return result.scalars().first()

    async def get_by_source_refs(
        self, workspace_id: int, source_type: str, source_refs: Sequence[str]
    ) -> dict[str, SpendingTransaction]:
        """Batch lookup: ``source_ref -> oldest matching transaction`` (one query)."""
        if not source_refs:
            return {}
        result = await self.session.execute(
            select(SpendingTransaction)
            .where(
                SpendingTransaction.workspace_id == workspace_id,
                SpendingTransaction.source_type == source_type,
                SpendingTransaction.source_ref.in_(list(source_refs)),
            )
            .order_by(SpendingTransaction.id.asc())
        )
        found: dict[str, SpendingTransaction] = {}
        for transaction in result.scalars().all():
            if transaction.source_ref is not None:
                found.setdefault(transaction.source_ref, transaction)
        return found

    async def lock_idempotent_writes(self, workspace_id: int) -> None:
        """Serialise idempotent spending writes for one workspace.

        ``source_ref`` and natural-key dedupe are check-then-insert, and there is
        no unique index to arbitrate a race (adding one needs a data migration).
        A transaction-scoped Postgres advisory lock closes the window instead:
        a concurrent writer blocks here until this transaction commits or rolls
        back, and under READ COMMITTED its next lookup then sees our rows.
        The lock is released automatically at transaction end.
        """
        await self.session.execute(
            select(func.pg_advisory_xact_lock(_IDEMPOTENT_WRITE_LOCK_NAMESPACE, workspace_id))
        )

    async def find_natural_key_candidates(
        self,
        workspace_id: int,
        *,
        account_ids: Sequence[int],
        amounts: Sequence[Decimal],
        transaction_types: Sequence[str],
        from_date: datetime,
        to_date: datetime,
    ) -> Sequence[SpendingTransaction]:
        """Existing transactions that could natural-key match any batch item.

        One query for the whole batch (no per-item round trip). ``to_date`` is
        exclusive. The caller buckets rows by local day + normalised
        description, because both depend on the user's timezone.
        """
        if not account_ids or not amounts:
            return []
        result = await self.session.execute(
            select(SpendingTransaction)
            .where(
                SpendingTransaction.workspace_id == workspace_id,
                SpendingTransaction.account_id.in_(list(account_ids)),
                SpendingTransaction.amount.in_(list(amounts)),
                SpendingTransaction.type.in_(list(transaction_types)),
                SpendingTransaction.occurred_at >= from_date,
                SpendingTransaction.occurred_at < to_date,
            )
            .order_by(SpendingTransaction.occurred_at.asc(), SpendingTransaction.id.asc())
        )
        return result.scalars().all()

    async def find_same_day_duplicates(
        self,
        workspace_id: int,
        *,
        category_id: int,
        account_id: int | None,
        amount: Decimal,
        from_date: datetime,
        to_date: datetime,
        description: str | None,
        transaction_type: str = "expense",
        limit: int = 10,
    ) -> Sequence[SpendingTransaction]:
        """Find likely duplicate transactions within one local calendar day."""
        where = [
            SpendingTransaction.workspace_id == workspace_id,
            SpendingTransaction.type == transaction_type,
            SpendingTransaction.category_id == category_id,
            SpendingTransaction.amount == amount,
            SpendingTransaction.occurred_at >= from_date,
            SpendingTransaction.occurred_at < to_date,
        ]
        if account_id is None:
            where.append(SpendingTransaction.account_id.is_(None))
        else:
            where.append(SpendingTransaction.account_id == account_id)

        result = await self.session.execute(
            select(SpendingTransaction)
            .where(*where)
            .order_by(SpendingTransaction.occurred_at.desc(), SpendingTransaction.id.desc())
            .limit(limit)
        )
        normalized_description = " ".join((description or "").strip().lower().split())
        return [
            transaction
            for transaction in result.scalars().all()
            if " ".join((transaction.description or "").strip().lower().split())
            == normalized_description
        ]

    async def get_sum_by_type(
        self,
        workspace_id: int,
        type_filter: str,
        from_date: datetime,
        to_date: datetime,
        category_id: int | None = None,
        account_id: int | None = None,
        category_group_id: int | None = None,
    ) -> Decimal:
        query = select(func.sum(SpendingTransaction.amount)).where(
            SpendingTransaction.workspace_id == workspace_id,
            SpendingTransaction.type == type_filter,
            SpendingTransaction.occurred_at >= from_date,
            SpendingTransaction.occurred_at <= to_date,
        )
        if category_id is not None:
            query = query.where(SpendingTransaction.category_id == category_id)
        if account_id is not None:
            query = query.where(SpendingTransaction.account_id == account_id)
        if category_group_id is not None:
            query = query.join(
                SpendingCategory, SpendingCategory.id == SpendingTransaction.category_id
            ).where(SpendingCategory.category_group_id == category_group_id)
        result = await self.session.execute(query)
        val = result.scalar_one_or_none()
        return Decimal(val or 0)

    async def get_category_totals(
        self,
        workspace_id: int,
        from_date: datetime,
        to_date: datetime,
        type_filter: str | None = None,
        account_id: int | None = None,
    ) -> Sequence[tuple[int, Decimal]]:
        query = (
            select(
                SpendingTransaction.category_id,
                func.sum(SpendingTransaction.amount).label("total"),
            )
            .where(
                SpendingTransaction.workspace_id == workspace_id,
                SpendingTransaction.occurred_at >= from_date,
                SpendingTransaction.occurred_at <= to_date,
            )
            .group_by(SpendingTransaction.category_id)
        )
        if type_filter is not None:
            query = query.where(SpendingTransaction.type == type_filter)
        if account_id is not None:
            query = query.where(SpendingTransaction.account_id == account_id)
        result = await self.session.execute(query)
        rows = result.all()
        return [(category_id, Decimal(total or 0)) for category_id, total in rows]

    async def get_by_public_id(
        self, workspace_id: int, public_id: UUID
    ) -> SpendingTransaction | None:
        result = await self.session.execute(
            select(SpendingTransaction).where(
                SpendingTransaction.workspace_id == workspace_id,
                SpendingTransaction.public_id == public_id,
            )
        )
        return result.scalar_one_or_none()

    async def get_ledger_page(
        self,
        workspace_id: int,
        account_id: int,
        from_date: datetime | None = None,
        to_date: datetime | None = None,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
        is_brokerage: bool = False,
    ) -> tuple[list[LedgerRow], int]:
        """Return paginated ledger entries for an account ordered by occurred_at DESC.

        Includes spending_transactions and capital_transfers, and when is_brokerage=True,
        also includes investing orders and dividends in the same timeline:
          - ``transaction``  : spending income/expense row
          - ``transfer_out`` : capital transfer leaving this account
          - ``transfer_in``  : capital transfer arriving at this account
          - ``order_buy``    : investing buy order debiting cash
          - ``order_sell``   : investing sell order crediting cash
          - ``dividend``     : dividend/income crediting cash

        Returns (ledger_rows, total_count_for_account).
        """
        # --- Leg 1: spending transactions for this account ------------------
        tx_where = [
            SpendingTransaction.workspace_id == workspace_id,
            SpendingTransaction.account_id == account_id,
        ]
        if from_date is not None:
            tx_where.append(SpendingTransaction.occurred_at >= from_date)
        if to_date is not None:
            tx_where.append(SpendingTransaction.occurred_at <= to_date)

        tx_select = select(
            SpendingTransaction.id.label("id"),
            SpendingTransaction.public_id.label("public_id"),
            SpendingTransaction.occurred_at.label("occurred_at"),
            SpendingTransaction.amount.label("amount"),
            literal("transaction", type_=sa.String()).label("entry_kind"),
            SpendingTransaction.type.label("type"),
            SpendingTransaction.description.label("description"),
            SpendingTransaction.wallet_name.label("wallet_name"),
            SpendingTransaction.labels.label("labels"),
            SpendingTransaction.source_type.label("source_type"),
            SpendingTransaction.category_id.label("category_id"),
            SpendingTransaction.created_at.label("created_at"),
        ).where(*tx_where)

        # --- Leg 2: capital transfers involving this account -----------------
        xfer_where = [
            CapitalTransfer.workspace_id == workspace_id,
            or_(
                CapitalTransfer.from_account_id == account_id,
                CapitalTransfer.to_account_id == account_id,
            ),
        ]
        if from_date is not None:
            xfer_where.append(CapitalTransfer.occurred_at >= from_date)
        if to_date is not None:
            xfer_where.append(CapitalTransfer.occurred_at <= to_date)

        xfer_select = select(
            CapitalTransfer.id.label("id"),
            CapitalTransfer.public_id.label("public_id"),
            CapitalTransfer.occurred_at.label("occurred_at"),
            # net_amount_received: what the destination account actually received,
            # in to_currency (correct for the receiving leg). gross_amount is in
            # from_currency and is only correct for the leg that lost it. See the
            # matching comment in app/finance/repository.py's reconciliation query.
            case(
                (CapitalTransfer.from_account_id == account_id, CapitalTransfer.gross_amount),
                else_=CapitalTransfer.net_amount_received,
            ).label("amount"),
            case(
                (CapitalTransfer.from_account_id == account_id, literal("transfer_out")),
                else_=literal("transfer_in"),
            ).label("entry_kind"),
            # Transfers don't have a transaction type; service uses entry_kind instead
            literal(None, type_=sa.String()).label("type"),
            CapitalTransfer.notes.label("description"),
            literal(None, type_=sa.String()).label("wallet_name"),
            literal(None, type_=sa.String()).label("labels"),
            CapitalTransfer.source_type.label("source_type"),
            literal(None, type_=sa.Integer()).label("category_id"),
            CapitalTransfer.created_at.label("created_at"),
        ).where(*xfer_where)

        selects = [tx_select, xfer_select]

        if is_brokerage:
            # --- Leg 3: investing orders for this brokerage account ----------
            order_where = [
                InvestingOrder.workspace_id == workspace_id,
                InvestingOrder.account_id == account_id,
            ]
            if from_date is not None:
                order_where.append(InvestingOrder.occurred_at >= from_date)
            if to_date is not None:
                order_where.append(InvestingOrder.occurred_at <= to_date)

            order_select = select(
                InvestingOrder.id.label("id"),
                InvestingOrder.public_id.label("public_id"),
                InvestingOrder.occurred_at.label("occurred_at"),
                InvestingOrder.net_amount.label("amount"),
                case(
                    (InvestingOrder.order_type == "buy", literal("order_buy")),
                    else_=literal("order_sell"),
                ).label("entry_kind"),
                literal(None, type_=sa.String()).label("type"),
                func.coalesce(
                    func.nullif(InvestingOrder.notes, ""),
                    func.concat(
                        case(
                            (InvestingOrder.order_type == "buy", literal("BUY")),
                            else_=literal("SELL"),
                        ),
                        " ",
                        InvestingOrder.symbol,
                    ),
                ).label("description"),
                literal(None, type_=sa.String()).label("wallet_name"),
                literal(None, type_=sa.String()).label("labels"),
                InvestingOrder.source_type.label("source_type"),
                literal(None, type_=sa.Integer()).label("category_id"),
                InvestingOrder.created_at.label("created_at"),
            ).where(*order_where)

            # --- Leg 4: dividends credited to this brokerage account ---------
            div_where = [
                Dividend.workspace_id == workspace_id,
                func.coalesce(Dividend.credit_account_id, Dividend.account_id) == account_id,
            ]
            if from_date is not None:
                div_where.append(
                    sa.cast(Dividend.pay_date, sa.DateTime(timezone=True)) >= from_date
                )
            if to_date is not None:
                div_where.append(sa.cast(Dividend.pay_date, sa.DateTime(timezone=True)) <= to_date)

            div_select = select(
                Dividend.id.label("id"),
                Dividend.public_id.label("public_id"),
                sa.cast(Dividend.pay_date, sa.DateTime(timezone=True)).label("occurred_at"),
                Dividend.net_amount.label("amount"),
                literal("dividend", type_=sa.String()).label("entry_kind"),
                literal(None, type_=sa.String()).label("type"),
                func.coalesce(
                    func.nullif(Dividend.notes, ""),
                    case(
                        (Dividend.symbol.isnot(None), func.concat("Dividend: ", Dividend.symbol)),
                        else_="Dividend income",
                    ),
                ).label("description"),
                literal(None, type_=sa.String()).label("wallet_name"),
                literal(None, type_=sa.String()).label("labels"),
                literal("investing", type_=sa.String()).label("source_type"),
                literal(None, type_=sa.Integer()).label("category_id"),
                Dividend.created_at.label("created_at"),
            ).where(*div_where)

            selects.extend([order_select, div_select])

        combined = union_all(*selects).alias("ledger_entries")

        # Total count (without pagination)
        total = (
            await self.session.execute(select(func.count()).select_from(combined))
        ).scalar_one()

        # Paged result ordered most-recent first
        paged = (
            select(combined)
            .order_by(
                combined.c.occurred_at.desc(),
                combined.c.entry_kind.desc(),
                combined.c.id.desc(),
            )
            .limit(limit)
            .offset(offset)
        )

        rows = (await self.session.execute(paged)).mappings().all()

        result: list[LedgerRow] = [
            LedgerRow(
                id=int(r["id"]),
                public_id=r["public_id"],
                occurred_at=r["occurred_at"],
                amount=Decimal(str(r["amount"])),
                entry_kind=str(r["entry_kind"]),
                type=r["type"],
                description=r["description"],
                wallet_name=r["wallet_name"],
                labels=r["labels"],
                source_type=str(r["source_type"]),
                category_id=r["category_id"],
                created_at=r["created_at"],
            )
            for r in rows
        ]
        return result, int(total)

    async def get_account_net_balance(
        self,
        workspace_id: int,
        account_id: int,
        from_date: datetime | None = None,
        to_date: datetime | None = None,
        before_row: LedgerRow | None = None,
        is_brokerage: bool = False,
    ) -> Decimal:
        """Return the net balance of an account including spending transactions,
        capital transfer contributions, and for brokerage accounts, investing
        orders and dividends.

        balance = SUM(income txns) - SUM(expense txns)
                + SUM(transfer_in net_amount_received) - SUM(transfer_out gross_amount)
                + SUM(sell net_amount) - SUM(buy net_amount)
                + SUM(dividend net_amount)

        ``before_row`` restricts the query to entries strictly preceding that row
        (used for computing the running balance tail in paginated ledger views).
        """
        # --- Leg 1: spending transactions for this account ---
        tx_where = [
            SpendingTransaction.workspace_id == workspace_id,
            SpendingTransaction.account_id == account_id,
        ]
        if from_date is not None:
            tx_where.append(SpendingTransaction.occurred_at >= from_date)
        if to_date is not None:
            tx_where.append(SpendingTransaction.occurred_at <= to_date)

        tx_select = select(
            SpendingTransaction.id.label("id"),
            SpendingTransaction.occurred_at.label("occurred_at"),
            case(
                (SpendingTransaction.type == "income", SpendingTransaction.amount),
                else_=SpendingTransaction.amount * -1,
            ).label("net_amount"),
            literal("transaction", type_=sa.String()).label("entry_kind"),
        ).where(*tx_where)

        # --- Leg 2: capital transfers involving this account ---
        xfer_where = [
            CapitalTransfer.workspace_id == workspace_id,
            or_(
                CapitalTransfer.from_account_id == account_id,
                CapitalTransfer.to_account_id == account_id,
            ),
        ]
        if from_date is not None:
            xfer_where.append(CapitalTransfer.occurred_at >= from_date)
        if to_date is not None:
            xfer_where.append(CapitalTransfer.occurred_at <= to_date)

        xfer_select = select(
            CapitalTransfer.id.label("id"),
            CapitalTransfer.occurred_at.label("occurred_at"),
            case(
                (CapitalTransfer.to_account_id == account_id, CapitalTransfer.net_amount_received),
                else_=CapitalTransfer.gross_amount * -1,
            ).label("net_amount"),
            case(
                (CapitalTransfer.from_account_id == account_id, literal("transfer_out")),
                else_=literal("transfer_in"),
            ).label("entry_kind"),
        ).where(*xfer_where)

        selects = [tx_select, xfer_select]

        if is_brokerage:
            # --- Leg 3: investing orders for this brokerage account ----------
            order_where = [
                InvestingOrder.workspace_id == workspace_id,
                InvestingOrder.account_id == account_id,
            ]
            if from_date is not None:
                order_where.append(InvestingOrder.occurred_at >= from_date)
            if to_date is not None:
                order_where.append(InvestingOrder.occurred_at <= to_date)

            order_select = select(
                InvestingOrder.id.label("id"),
                InvestingOrder.occurred_at.label("occurred_at"),
                case(
                    (InvestingOrder.order_type == "sell", InvestingOrder.net_amount),
                    else_=-InvestingOrder.net_amount,
                ).label("net_amount"),
                case(
                    (InvestingOrder.order_type == "buy", literal("order_buy")),
                    else_=literal("order_sell"),
                ).label("entry_kind"),
            ).where(*order_where)

            # --- Leg 4: dividends credited to this brokerage account ---------
            div_where = [
                Dividend.workspace_id == workspace_id,
                func.coalesce(Dividend.credit_account_id, Dividend.account_id) == account_id,
            ]
            if from_date is not None:
                div_where.append(
                    sa.cast(Dividend.pay_date, sa.DateTime(timezone=True)) >= from_date
                )
            if to_date is not None:
                div_where.append(sa.cast(Dividend.pay_date, sa.DateTime(timezone=True)) <= to_date)

            div_select = select(
                Dividend.id.label("id"),
                sa.cast(Dividend.pay_date, sa.DateTime(timezone=True)).label("occurred_at"),
                Dividend.net_amount.label("net_amount"),
                literal("dividend", type_=sa.String()).label("entry_kind"),
            ).where(*div_where)

            selects.extend([order_select, div_select])

        combined = union_all(*selects).alias("ledger_entries_balance")

        stmt = select(func.coalesce(func.sum(combined.c.net_amount), Decimal("0"))).select_from(
            combined
        )

        if before_row is not None:
            stmt = stmt.where(
                or_(
                    combined.c.occurred_at < before_row.occurred_at,
                    and_(
                        combined.c.occurred_at == before_row.occurred_at,
                        combined.c.entry_kind < before_row.entry_kind,
                    ),
                    and_(
                        combined.c.occurred_at == before_row.occurred_at,
                        combined.c.entry_kind == before_row.entry_kind,
                        combined.c.id < before_row.id,
                    ),
                )
            )

        total = Decimal(str((await self.session.execute(stmt)).scalar_one() or Decimal("0")))
        if from_date is None:
            opening_row = await self.session.execute(
                select(Account.opening_balance).where(
                    Account.workspace_id == workspace_id,
                    Account.id == account_id,
                )
            )
            total += Decimal(str(opening_row.scalar_one_or_none() or Decimal("0")))
        return total


class BudgetRepository(BaseRepository[SpendingBudget]):
    async def get_all(
        self,
        workspace_id: int,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
        month_start: date | None = None,
    ) -> tuple[Sequence[SpendingBudget], int]:
        base = select(SpendingBudget).where(SpendingBudget.workspace_id == workspace_id)
        if month_start is not None:
            base = base.where(
                and_(
                    SpendingBudget.start_month <= month_start,
                    or_(
                        SpendingBudget.end_month.is_(None),
                        SpendingBudget.end_month >= month_start,
                    ),
                )
            )
        total = (
            await self.session.execute(select(func.count()).select_from(base.subquery()))
        ).scalar_one()
        result = await self.session.execute(
            base.order_by(SpendingBudget.created_at.desc()).limit(limit).offset(offset)
        )
        return result.scalars().all(), total

    async def get_by_public_id(self, workspace_id: int, public_id: UUID) -> SpendingBudget | None:
        result = await self.session.execute(
            select(SpendingBudget).where(
                SpendingBudget.workspace_id == workspace_id,
                SpendingBudget.public_id == public_id,
            )
        )
        return result.scalar_one_or_none()

    async def get_by_category_and_month(
        self, workspace_id: int, category_id: int, month_start: date
    ) -> SpendingBudget | None:
        result = await self.session.execute(
            select(SpendingBudget).where(
                SpendingBudget.workspace_id == workspace_id,
                SpendingBudget.category_id == category_id,
                SpendingBudget.start_month <= month_start,
                or_(
                    SpendingBudget.end_month.is_(None),
                    SpendingBudget.end_month >= month_start,
                ),
            )
        )
        return result.scalar_one_or_none()

    async def get_by_group_and_month(
        self, workspace_id: int, category_group_id: int, month_start: date
    ) -> SpendingBudget | None:
        result = await self.session.execute(
            select(SpendingBudget).where(
                SpendingBudget.workspace_id == workspace_id,
                SpendingBudget.category_group_id == category_group_id,
                SpendingBudget.start_month <= month_start,
                or_(
                    SpendingBudget.end_month.is_(None),
                    SpendingBudget.end_month >= month_start,
                ),
            )
        )
        return result.scalar_one_or_none()

    async def get_overlapping_budgets(
        self,
        workspace_id: int,
        category_id: int | None,
        category_group_id: int | None,
        start_month: date,
        end_month: date | None,
        exclude_id: int | None = None,
    ) -> list[SpendingBudget]:
        conds = [SpendingBudget.workspace_id == workspace_id]
        if category_id is not None:
            conds.append(SpendingBudget.category_id == category_id)
        elif category_group_id is not None:
            conds.append(SpendingBudget.category_group_id == category_group_id)
        else:  # the overall limit: only other overall rows compete with it
            conds.append(SpendingBudget.category_id.is_(None))
            conds.append(SpendingBudget.category_group_id.is_(None))

        overlap_conds = [
            or_(
                SpendingBudget.end_month.is_(None),
                SpendingBudget.end_month >= start_month,
            )
        ]
        if end_month is not None:
            overlap_conds.append(SpendingBudget.start_month <= end_month)

        conds.append(and_(*overlap_conds))

        if exclude_id is not None:
            conds.append(SpendingBudget.id != exclude_id)

        result = await self.session.execute(select(SpendingBudget).where(*conds))
        return list(result.scalars().all())

    async def get_by_category_ids(
        self, workspace_id: int, category_ids: list[int]
    ) -> list[SpendingBudget]:
        result = await self.session.execute(
            select(SpendingBudget).where(
                SpendingBudget.workspace_id == workspace_id,
                SpendingBudget.category_id.in_(category_ids),
            )
        )
        return list(result.scalars().all())

    async def delete_by_category_ids(self, workspace_id: int, category_ids: list[int]) -> None:
        if workspace_id is None or not category_ids:
            return
        stmt = sa.delete(SpendingBudget).where(
            SpendingBudget.workspace_id == workspace_id,
            SpendingBudget.category_id.in_(category_ids),
        )
        await self.session.execute(stmt)

    async def delete_by_group_id(self, workspace_id: int, category_group_id: int) -> None:
        if workspace_id is None or category_group_id is None:
            return
        stmt = sa.delete(SpendingBudget).where(
            SpendingBudget.workspace_id == workspace_id,
            SpendingBudget.category_group_id == category_group_id,
        )
        await self.session.execute(stmt)

    async def has_current_or_future_budget(self, workspace_id: int, category_group_id: int) -> bool:
        today = date.today()
        first_of_month = date(today.year, today.month, 1)
        result = await self.session.execute(
            select(SpendingBudget.id)
            .where(
                SpendingBudget.workspace_id == workspace_id,
                SpendingBudget.category_group_id == category_group_id,
                or_(
                    SpendingBudget.end_month.is_(None),
                    SpendingBudget.end_month >= first_of_month,
                ),
            )
            .limit(1)
        )
        return result.scalar_one_or_none() is not None

    async def get_overall_for_month(
        self, workspace_id: int, month_start: date
    ) -> SpendingBudget | None:
        """The overall monthly limit covering ``month_start`` (spec-113 §4.2), if there is one."""
        result = await self.session.execute(
            select(SpendingBudget).where(
                SpendingBudget.workspace_id == workspace_id,
                SpendingBudget.category_id.is_(None),
                SpendingBudget.category_group_id.is_(None),
                SpendingBudget.start_month <= month_start,
                or_(
                    SpendingBudget.end_month.is_(None),
                    SpendingBudget.end_month >= month_start,
                ),
            )
        )
        return result.scalars().first()

    async def get_month_total(self, workspace_id: int, month_start: date) -> Decimal:
        query = select(func.sum(SpendingBudget.amount)).where(
            SpendingBudget.workspace_id == workspace_id,
            SpendingBudget.category_id.is_not(None),
            SpendingBudget.start_month <= month_start,
            or_(
                SpendingBudget.end_month.is_(None),
                SpendingBudget.end_month >= month_start,
            ),
        )
        result = await self.session.execute(query)
        total = result.scalar_one_or_none()
        return Decimal(total or 0)


class RecurringTransactionRepository(BaseRepository[RecurringTransaction]):
    async def get_all(
        self,
        workspace_id: int,
        is_active: bool | None = True,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
    ) -> tuple[Sequence[RecurringTransaction], int]:
        base = select(RecurringTransaction).where(RecurringTransaction.workspace_id == workspace_id)
        if is_active is not None:
            base = base.where(RecurringTransaction.is_active == is_active)
        total = (
            await self.session.execute(select(func.count()).select_from(base.subquery()))
        ).scalar_one()
        result = await self.session.execute(
            base.order_by(RecurringTransaction.created_at.desc()).limit(limit).offset(offset)
        )
        return result.scalars().all(), int(total)

    async def get_by_public_id(
        self, workspace_id: int, public_id: UUID
    ) -> RecurringTransaction | None:
        return (
            await self.session.execute(
                select(RecurringTransaction).where(
                    RecurringTransaction.workspace_id == workspace_id,
                    RecurringTransaction.public_id == public_id,
                )
            )
        ).scalar_one_or_none()

    async def get_due_between(
        self, workspace_id: int, start_date: date, end_date: date
    ) -> Sequence[RecurringTransaction]:
        """Active recurring rules whose next occurrence falls in [start_date,
        end_date] — used by the morning briefing's "recurring due soon" line
        (spec-067). Ordered by next_due_date so the earliest is named first."""
        result = await self.session.execute(
            select(RecurringTransaction)
            .where(
                RecurringTransaction.workspace_id == workspace_id,
                RecurringTransaction.is_active == True,  # noqa: E712
                RecurringTransaction.next_due_date >= start_date,
                RecurringTransaction.next_due_date <= end_date,
            )
            .order_by(RecurringTransaction.next_due_date.asc())
        )
        return result.scalars().all()


class KpiRepository(BaseRepository[FinancialKpi]):
    async def get_all(
        self,
        workspace_id: int,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
    ) -> tuple[Sequence[FinancialKpi], int]:
        base = select(FinancialKpi).where(FinancialKpi.workspace_id == workspace_id)
        total = (
            await self.session.execute(select(func.count()).select_from(base.subquery()))
        ).scalar_one()
        result = await self.session.execute(
            base.order_by(FinancialKpi.created_at.desc()).limit(limit).offset(offset)
        )
        return result.scalars().all(), total

    async def get_active(self, workspace_id: int) -> Sequence[FinancialKpi]:
        result = await self.session.execute(
            select(FinancialKpi).where(
                FinancialKpi.workspace_id == workspace_id,
                FinancialKpi.is_active == True,  # noqa: E712
            )
        )
        return result.scalars().all()

    async def get_by_public_id(self, workspace_id: int, public_id: UUID) -> FinancialKpi | None:
        result = await self.session.execute(
            select(FinancialKpi).where(
                FinancialKpi.workspace_id == workspace_id,
                FinancialKpi.public_id == public_id,
            )
        )
        return result.scalar_one_or_none()
