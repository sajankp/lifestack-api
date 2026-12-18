"""Spending transaction CRUD, ledger, and analytics."""

import uuid
from collections.abc import Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import case, desc, func, select

from app.imports.repository import ImportRepository
from app.spending.response_helpers import (
    transaction_response,
)

if TYPE_CHECKING:
    from app.imports.models import ImportBatch

from app.core.audit import AuditLogger, snapshot_columns
from app.core.exceptions import (
    ConflictError,
    NotFoundError,
    ValidationError,
)
from app.core.pagination import DEFAULT_LIMIT
from app.finance.repository import AccountRepository, FinanceSettingRepository
from app.finance.statement_service import StatementService
from app.spending.models import (
    SpendingCategory,
    SpendingTag,
    SpendingTransaction,
    SpendingTransactionTag,
    TransactionSort,
    TransactionSourceType,
    TransactionType,
)
from app.spending.repository import (
    CategoryRepository,
    LedgerRow,
    TagRepository,
    TransactionRepository,
)
from app.spending.schemas import (
    CategoryBreakdownItem,
    CategoryBreakdownOther,
    CategoryBreakdownResponse,
    LedgerEntry,
    LedgerResponse,
    SavingsRatePoint,
    SavingsRateResponse,
    SavingsRateTotals,
    SpendingTrendPoint,
    SpendingTrendResponse,
    TagBreakdownItem,
    TagBreakdownResponse,
    TransactionCreate,
    TransactionResponse,
    TransactionUpdate,
)

_TRANSACTION_AUDIT_FIELDS = (
    "category_id",
    "account_id",
    "amount",
    "type",
    "occurred_at",
    "description",
    "wallet_name",
    "labels",
    "source_type",
    "source_ref",
)


def _snapshot_transaction(transaction: SpendingTransaction) -> dict:
    data = snapshot_columns(transaction, _TRANSACTION_AUDIT_FIELDS)
    # Convert Decimal and datetime fields for JSON serialization
    if data.get("amount") is not None:
        data["amount"] = str(data["amount"])
    if data.get("occurred_at") is not None:
        data["occurred_at"] = data["occurred_at"].isoformat()
    return data


async def resolve_account_id(
    account_repo: AccountRepository, workspace_id: int, account_public_id: uuid.UUID | None
) -> int | None:
    if account_public_id is None:
        return None
    account = await account_repo.get_by_public_id(workspace_id, account_public_id)
    if not account:
        raise NotFoundError(
            detail=f"Account with id {account_public_id} not found in this workspace"
        )
    return account.id


async def resolve_create_account_id(
    account_repo: AccountRepository,
    setting_repo: FinanceSettingRepository | None,
    workspace_id: int,
    account_public_id: uuid.UUID | None,
) -> int:
    """Every new transaction must resolve to an account (spec-054, extended to
    recurring transactions by spec-084): explicit account_id, else the
    workspace default, else a 422 telling the caller how to fix it. Historical
    NULL-account rows are untouched — this only governs creates."""
    if account_public_id is not None:
        account = await account_repo.get_by_public_id(workspace_id, account_public_id)
        if not account or not account.is_active:
            raise NotFoundError(
                detail=(
                    f"Account with id {account_public_id} not found in this workspace. "
                    "Cross-workspace account references are not permitted."
                )
            )
        return account.id  # type: ignore[return-value]

    if setting_repo is not None:
        setting = await setting_repo.get_by_workspace(workspace_id)
        if setting and setting.default_spending_account_id is not None:
            # Defense in depth: the default is cleared when its account
            # is deactivated through the API (AccountService.update_account),
            # but don't trust that path alone — re-check is_active here.
            default_account = await account_repo.get_by_id(
                workspace_id, setting.default_spending_account_id
            )
            if default_account and default_account.is_active:
                return setting.default_spending_account_id

    raise ValidationError(
        detail=("Provide account_id or set a default spending account in Finance Settings.")
    )


class TransactionService:
    def __init__(
        self,
        transaction_repo: TransactionRepository,
        category_repo: CategoryRepository,
        account_repo: AccountRepository,
        setting_repo: FinanceSettingRepository | None = None,
        tag_repo: TagRepository | None = None,
    ):
        self.transaction_repo = transaction_repo
        self.category_repo = category_repo
        self.account_repo = account_repo
        self.setting_repo = setting_repo
        self.tag_repo = tag_repo or TagRepository(transaction_repo.session)

    async def _build_category_cache(self, workspace_id: int) -> dict[int, uuid.UUID]:
        cats, _ = await self.category_repo.get_all(workspace_id, limit=10000, offset=0)
        return {c.id: c.public_id for c in cats}

    async def _build_account_cache(self, workspace_id: int) -> dict[int, uuid.UUID]:
        accounts = await self.account_repo.list_workspace_account_rows(
            workspace_id, limit=10000, offset=0
        )
        return {a.id: a.public_id for a in accounts}

    async def _build_import_batch_cache(
        self, workspace_id: int, transactions: Sequence[SpendingTransaction]
    ) -> dict[int, "ImportBatch"]:
        import_batch_ids = {
            tx.source_import_id for tx in transactions if tx.source_import_id is not None
        }
        if not import_batch_ids:
            return {}
        import_repo = ImportRepository(self.transaction_repo.session)
        return await import_repo.get_by_ids(workspace_id, import_batch_ids)

    async def list_transactions_with_details(
        self,
        workspace_id: int,
        category_public_id: uuid.UUID | None = None,
        account_public_id: uuid.UUID | None = None,
        unassigned_only: bool = False,
        type_filter: TransactionType | None = None,
        from_date: datetime | None = None,
        to_date: datetime | None = None,
        search: str | None = None,
        amount: Decimal | None = None,
        tag_public_id: uuid.UUID | None = None,
        sort: TransactionSort | None = None,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
    ) -> tuple[list[TransactionResponse], int]:
        txs, total = await self.list_transactions(
            workspace_id,
            category_public_id=category_public_id,
            account_public_id=account_public_id,
            unassigned_only=unassigned_only,
            type_filter=type_filter,
            from_date=from_date,
            to_date=to_date,
            search=search,
            amount=amount,
            tag_public_id=tag_public_id,
            sort=sort,
            limit=limit,
            offset=offset,
        )
        cat_cache = await self._build_category_cache(workspace_id)
        account_cache = await self._build_account_cache(workspace_id)
        import_cache = await self._build_import_batch_cache(workspace_id, txs)
        tag_cache = await self.tag_repo.get_for_transactions(
            workspace_id, {tx.id for tx in txs if tx.id is not None}
        )

        missing_category_ids = {tx.category_id for tx in txs if tx.category_id not in cat_cache}
        if missing_category_ids:
            raise NotFoundError(detail="One or more transaction categories were not found")

        detailed_items = [
            transaction_response(
                tx,
                cat_cache[tx.category_id],
                account_cache.get(tx.account_id) if tx.account_id is not None else None,
                import_cache.get(tx.source_import_id) if tx.source_import_id is not None else None,
                tag_cache.get(tx.id, []),
            )
            for tx in txs
        ]
        return detailed_items, total

    async def get_transaction_with_details(
        self, workspace_id: int, public_id: uuid.UUID
    ) -> TransactionResponse:
        tx = await self.get_transaction(workspace_id, public_id)
        cat_cache = await self._build_category_cache(workspace_id)
        account_cache = await self._build_account_cache(workspace_id)
        import_cache = await self._build_import_batch_cache(workspace_id, [tx])
        tag_cache = await self.tag_repo.get_for_transactions(workspace_id, {tx.id}) if tx.id else {}

        category_public_id = cat_cache.get(tx.category_id)
        if category_public_id is None:
            raise NotFoundError(detail="Transaction category was not found")

        return transaction_response(
            tx,
            category_public_id,
            account_cache.get(tx.account_id) if tx.account_id is not None else None,
            import_cache.get(tx.source_import_id) if tx.source_import_id is not None else None,
            tag_cache.get(tx.id, []),
        )

    async def create_transaction_with_details(
        self,
        actor_id: int,
        workspace_id: int,
        tx_in: TransactionCreate,
        audit_logger: AuditLogger | None = None,
        source_type: TransactionSourceType = TransactionSourceType.manual,
        source_ref: str | None = None,
    ) -> TransactionResponse:
        tx = await self.create_transaction(
            actor_id,
            workspace_id,
            tx_in,
            audit_logger,
            source_type=source_type,
            source_ref=source_ref,
        )
        account_public_id = None
        if tx.account_id is not None:
            if tx_in.account_id is not None:
                account_public_id = tx_in.account_id
            else:
                account = await self.account_repo.get_by_id(workspace_id, tx.account_id)
                account_public_id = account.public_id if account else None

        tags = await self.tag_repo.get_for_transactions(workspace_id, {tx.id}) if tx.id else {}
        return transaction_response(
            tx, tx_in.category_id, account_public_id, tags=tags.get(tx.id, [])
        )

    async def update_transaction_with_details(
        self,
        workspace_id: int,
        transaction_id: uuid.UUID,
        tx_in: TransactionUpdate,
        actor_id: int,
        audit_logger: AuditLogger | None = None,
    ) -> TransactionResponse:
        tx = await self.update_transaction(
            workspace_id, transaction_id, tx_in, actor_id=actor_id, audit_logger=audit_logger
        )
        category = await self.category_repo.get_by_id(workspace_id, tx.category_id)
        if not category:
            raise NotFoundError(detail="Transaction category was not found")

        account_public_id = None
        if tx.account_id is not None:
            account = await self.account_repo.get_by_id(workspace_id, tx.account_id)
            account_public_id = account.public_id if account else None

        import_cache = await self._build_import_batch_cache(workspace_id, [tx])
        import_batch = (
            import_cache.get(tx.source_import_id) if tx.source_import_id is not None else None
        )
        tag_cache = await self.tag_repo.get_for_transactions(workspace_id, {tx.id}) if tx.id else {}

        return transaction_response(
            tx,
            category.public_id,
            account_public_id,
            import_batch,
            tag_cache.get(tx.id, []),
        )

    async def _resolve_category(
        self, workspace_id: int, category_public_id: uuid.UUID
    ) -> SpendingCategory:
        """Resolve a category by public_id, enforcing workspace boundary."""
        category = await self.category_repo.get_by_public_id(workspace_id, category_public_id)
        if not category:
            raise NotFoundError(
                detail=(
                    f"Category with id {category_public_id} not found in this workspace. "
                    "Cross-workspace category references are not permitted."
                )
            )
        return category

    async def _resolve_account_id(
        self, workspace_id: int, account_public_id: uuid.UUID | None
    ) -> int | None:
        return await resolve_account_id(self.account_repo, workspace_id, account_public_id)

    async def _resolve_create_account_id(
        self, workspace_id: int, account_public_id: uuid.UUID | None
    ) -> int:
        return await resolve_create_account_id(
            self.account_repo, self.setting_repo, workspace_id, account_public_id
        )

    async def _resolve_tag_ids(
        self, workspace_id: int, tag_public_ids: list[uuid.UUID]
    ) -> set[int]:
        if not tag_public_ids:
            return set()
        unique_public_ids = set(tag_public_ids)
        tags, _ = await self.tag_repo.get_all(workspace_id, limit=10000, offset=0)
        by_public_id = {tag.public_id: tag for tag in tags}
        missing = unique_public_ids - set(by_public_id)
        if missing:
            raise NotFoundError(detail="One or more tags were not found in this workspace.")
        return {by_public_id[tag_id].id for tag_id in unique_public_ids}  # type: ignore[misc]

    async def list_transactions(
        self,
        workspace_id: int,
        category_public_id: uuid.UUID | None = None,
        account_public_id: uuid.UUID | None = None,
        unassigned_only: bool = False,
        type_filter: TransactionType | None = None,
        from_date: datetime | None = None,
        to_date: datetime | None = None,
        search: str | None = None,
        amount: Decimal | None = None,
        tag_public_id: uuid.UUID | None = None,
        sort: TransactionSort | None = None,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
    ) -> tuple[Sequence[SpendingTransaction], int]:
        category_id: int | None = None
        if category_public_id is not None:
            cat = await self._resolve_category(workspace_id, category_public_id)
            category_id = cat.id  # type: ignore[assignment]
        account_id = await self._resolve_account_id(workspace_id, account_public_id)
        tag_id = None
        if tag_public_id is not None:
            tag = await self.tag_repo.get_by_public_id(workspace_id, tag_public_id)
            if not tag:
                raise NotFoundError(detail="Tag not found in this workspace")
            tag_id = tag.id

        return await self.transaction_repo.get_all(
            workspace_id,
            category_id=category_id,
            account_id=account_id,
            unassigned_only=unassigned_only,
            type_filter=type_filter,
            from_date=from_date,
            to_date=to_date,
            search=search,
            amount=amount,
            tag_id=tag_id,
            sort=sort,
            limit=limit,
            offset=offset,
        )

    async def get_sum_by_type(
        self,
        workspace_id: int,
        type_filter: str,
        from_date: datetime,
        to_date: datetime,
        category_public_id: uuid.UUID | None = None,
        account_public_id: uuid.UUID | None = None,
    ) -> Decimal:
        category_id: int | None = None
        if category_public_id is not None:
            cat = await self._resolve_category(workspace_id, category_public_id)
            category_id = cat.id  # type: ignore[assignment]
        account_id = await self._resolve_account_id(workspace_id, account_public_id)
        return await self.transaction_repo.get_sum_by_type(
            workspace_id,
            type_filter,
            from_date,
            to_date,
            category_id=category_id,
            account_id=account_id,
        )

    async def get_category_totals(
        self,
        workspace_id: int,
        from_date: datetime,
        to_date: datetime,
        type_filter: TransactionType | None = None,
        account_public_id: uuid.UUID | None = None,
    ) -> dict[int, Decimal]:
        account_id = await self._resolve_account_id(workspace_id, account_public_id)
        rows = await self.transaction_repo.get_category_totals(
            workspace_id,
            from_date,
            to_date,
            type_filter=type_filter,
            account_id=account_id,
        )
        return dict(rows)

    async def get_ledger(
        self,
        workspace_id: int,
        account_public_id: uuid.UUID,
        from_date: datetime | None = None,
        to_date: datetime | None = None,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
    ) -> LedgerResponse:
        """Return a paginated ledger view for a spending account with running balance.

        Entries are ordered most-recent first (DESC) and include both spending
        transactions and capital transfers. The running_balance field on each
        entry represents the cumulative account balance AFTER that entry
        (viewing from oldest to newest).
        """
        account = await self.account_repo.get_by_public_id(workspace_id, account_public_id)
        if not account:
            raise NotFoundError(
                detail=f"Account with id {account_public_id} not found in this workspace"
            )
        if account.id is None:
            raise ValidationError(detail="Account ID is missing.")
        account_id: int = account.id  # type: ignore[assignment]
        is_brokerage = account.account_type == "brokerage"

        rows, total = await self.transaction_repo.get_ledger_page(
            workspace_id,
            account_id,
            from_date=from_date,
            to_date=to_date,
            limit=limit,
            offset=offset,
            is_brokerage=is_brokerage,
        )

        total_balance = Decimal("0")
        # Compute the tail balance: net of all entries BEFORE the oldest row in this page
        if rows:
            tail_balance = await self.transaction_repo.get_account_net_balance(
                workspace_id,
                account_id,
                before_row=rows[-1],
                is_brokerage=is_brokerage,
            )
        else:
            tail_balance = Decimal("0")
            total_balance = await self.transaction_repo.get_account_net_balance(
                workspace_id,
                account_id,
                from_date=from_date,
                to_date=to_date,
                is_brokerage=is_brokerage,
            )

        # Build running_balance per entry (desc page → oldest row first, accumulate, re-reverse)
        def _is_credit(row: LedgerRow) -> bool:
            """Return True if this entry adds to the balance."""
            return (
                row.entry_kind in ("transfer_in", "order_sell", "dividend") or row.type == "income"
            )

        reversed_rows = list(reversed(rows))
        running = tail_balance
        entries_reversed: list[LedgerEntry] = []
        for row in reversed_rows:
            if _is_credit(row):
                running += row.amount
            else:
                running -= row.amount
            entry = LedgerEntry(
                public_id=row.public_id,
                entry_kind=row.entry_kind,  # type: ignore[arg-type]
                category_id=None,  # resolved below for transaction rows
                account_id=account.public_id,
                amount=row.amount,
                type=row.type,  # type: ignore[arg-type]
                occurred_at=row.occurred_at,
                description=row.description,
                wallet_name=row.wallet_name,
                labels=row.labels,
                source_type=row.source_type,
                running_balance=running,
                created_at=row.created_at,
            )
            entries_reversed.append(entry)

        # Re-reverse to restore desc order (most recent first)
        entries = list(reversed(entries_reversed))

        # Resolve category public_ids in bulk (transaction rows only)
        cat_ids = [r.category_id for r in rows if r.category_id is not None]
        unique_cat_ids = list(set(cat_ids))
        cat_map: dict[int, uuid.UUID] = {}
        if unique_cat_ids:
            cat_rows = await self.category_repo.session.execute(
                select(SpendingCategory).where(
                    SpendingCategory.workspace_id == workspace_id,
                    SpendingCategory.id.in_(unique_cat_ids),
                )
            )
            for cat_row in cat_rows.scalars().all():
                cat_map[cat_row.id] = cat_row.public_id

        for i, (row, entry) in enumerate(zip(rows, entries, strict=True)):
            if row.category_id is not None:
                entries[i] = LedgerEntry(**{
                    **entry.model_dump(),
                    "category_id": cat_map.get(row.category_id),
                })

        # Opening/closing balances for this page
        if entries:
            last_row = rows[-1]
            last_entry = entries[-1]
            opening = (
                last_entry.running_balance - last_entry.amount
                if _is_credit(last_row)
                else last_entry.running_balance + last_entry.amount
            )
            closing = entries[0].running_balance
        else:
            opening = total_balance
            closing = total_balance

        return LedgerResponse(
            account_public_id=account.public_id,
            account_name=account.name,
            account_currency=account.default_currency_code,
            opening_balance=opening,
            closing_balance=closing,
            total_entries=total,
            items=entries,
        )

    async def get_transaction(self, workspace_id: int, public_id: uuid.UUID) -> SpendingTransaction:
        transaction = await self.transaction_repo.get_by_public_id(workspace_id, public_id)
        if not transaction:
            raise NotFoundError(
                detail=f"Transaction with id {public_id} not found in this workspace"
            )
        return transaction

    async def create_transaction(
        self,
        user_id: int,
        workspace_id: int,
        tx_in: TransactionCreate,
        audit_logger: AuditLogger | None = None,
        source_type: TransactionSourceType = TransactionSourceType.manual,
        source_ref: str | None = None,
    ) -> SpendingTransaction:
        category = await self._resolve_category(workspace_id, tx_in.category_id)
        account_id = await self._resolve_create_account_id(workspace_id, tx_in.account_id)
        if source_ref:
            st_val = source_type.value if hasattr(source_type, "value") else str(source_type)
            existing = await self.transaction_repo.get_by_source_ref(
                workspace_id, st_val, source_ref
            )
            if existing is not None:
                same_payload = (
                    existing.category_id == category.id
                    and existing.account_id == account_id
                    and existing.amount == tx_in.amount
                    and existing.type == tx_in.type
                    and existing.description == tx_in.description
                    and existing.wallet_name == tx_in.wallet_name
                    and existing.labels == tx_in.labels
                )
                if same_payload:
                    return existing
                raise ConflictError(
                    detail=(
                        f"source_ref '{source_ref}' is already used for a different "
                        "transaction payload"
                    )
                )

        transaction = SpendingTransaction(
            workspace_id=workspace_id,
            user_id=user_id,
            category_id=category.id,  # type: ignore[assignment]
            account_id=account_id,
            amount=tx_in.amount,
            type=tx_in.type,
            occurred_at=tx_in.occurred_at,
            description=tx_in.description,
            wallet_name=tx_in.wallet_name,
            labels=tx_in.labels,
            source_type=source_type,
            source_ref=source_ref,
        )
        transaction = await self.transaction_repo.create(transaction)
        tag_ids = await self._resolve_tag_ids(workspace_id, tx_in.tag_ids)
        await self.tag_repo.replace_transaction_tags(workspace_id, transaction.id, tag_ids)  # type: ignore[arg-type]

        if audit_logger:
            after_snap = _snapshot_transaction(transaction)
            await audit_logger.log(
                workspace_id=workspace_id,
                actor_id=user_id,
                action="create",
                module="spending",
                entity_type="spending_transaction",
                entity_id=transaction.id,  # type: ignore[arg-type]
                details={
                    "entity_public_id": str(transaction.public_id),
                    "before": None,
                    "after": after_snap,
                    "changed_fields": list(after_snap.keys()),
                },
            )
        return transaction

    async def update_transaction(
        self,
        workspace_id: int,
        public_id: uuid.UUID,
        tx_in: TransactionUpdate,
        actor_id: int | None = None,
        audit_logger: AuditLogger | None = None,
    ) -> SpendingTransaction:
        transaction = await self.get_transaction(workspace_id, public_id)
        before_snap = _snapshot_transaction(transaction)

        update_data = tx_in.model_dump(exclude_unset=True)
        requested_tag_ids = update_data.pop("tag_ids", None)
        if not update_data and requested_tag_ids is None:
            return transaction

        if "category_id" in update_data:
            cat = await self._resolve_category(workspace_id, update_data.pop("category_id"))
            transaction.category_id = cat.id  # type: ignore[assignment]
        if "account_id" in update_data:
            account_public_id = update_data.pop("account_id")
            if account_public_id is None:
                transaction.account_id = None
            else:
                account = await self.account_repo.get_by_public_id(workspace_id, account_public_id)
                if not account:
                    raise NotFoundError(
                        detail=(
                            f"Account with id {account_public_id} not found in this workspace. "
                            "Cross-workspace account references are not permitted."
                        )
                    )
                transaction.account_id = account.id  # type: ignore[assignment]

        breaking_fields = {"amount", "occurred_at", "type"}
        is_breaking_edit = any(
            field in update_data and getattr(transaction, field) != update_data[field]
            for field in breaking_fields
        )

        for key, value in update_data.items():
            setattr(transaction, key, value)
        transaction.updated_at = datetime.now(UTC)
        transaction = await self.transaction_repo.save(transaction)
        if requested_tag_ids is not None:
            tag_ids = await self._resolve_tag_ids(workspace_id, requested_tag_ids)
            await self.tag_repo.replace_transaction_tags(
                workspace_id,
                transaction.id,
                tag_ids,  # type: ignore[arg-type]
            )

        if is_breaking_edit and transaction.id is not None:
            # Statement matching is metadata, never mutation (spec-078
            # INV-1): this only clears a match *reference* on the
            # statement_lines side, never touches this transaction further.
            await StatementService(self.transaction_repo.session).break_matches_for_transaction(
                workspace_id, transaction.id
            )

        if audit_logger and actor_id is not None:
            after_snap = _snapshot_transaction(transaction)
            changed_fields = [k for k in before_snap if before_snap[k] != after_snap[k]]
            await audit_logger.log(
                workspace_id=workspace_id,
                actor_id=actor_id,
                action="update",
                module="spending",
                entity_type="spending_transaction",
                entity_id=transaction.id,  # type: ignore[arg-type]
                details={
                    "entity_public_id": str(transaction.public_id),
                    "before": before_snap,
                    "after": after_snap,
                    "changed_fields": changed_fields,
                },
            )
        return transaction

    async def delete_transaction(
        self,
        workspace_id: int,
        public_id: uuid.UUID,
        actor_id: int | None = None,
        audit_logger: AuditLogger | None = None,
    ) -> None:
        transaction = await self.get_transaction(workspace_id, public_id)
        before_snap = _snapshot_transaction(transaction)
        transaction_id = transaction.id

        if transaction_id is not None:
            # Must clear the statement_lines FK reference before deleting
            # the row it points to (no ON DELETE CASCADE on
            # matched_transaction_id — the reference is metadata the match
            # engine owns, not something the transaction delete should
            # cascade through implicitly).
            await StatementService(self.transaction_repo.session).break_matches_for_transaction(
                workspace_id, transaction_id
            )

        await self.transaction_repo.delete(transaction)

        if audit_logger and actor_id is not None:
            await audit_logger.log(
                workspace_id=workspace_id,
                actor_id=actor_id,
                action="delete",
                module="spending",
                entity_type="spending_transaction",
                entity_id=transaction.id,  # type: ignore[arg-type]
                details={
                    "entity_public_id": str(transaction.public_id),
                    "before": before_snap,
                    "after": None,
                    "changed_fields": [],
                },
            )

    async def get_monthly_trends(
        self, workspace_id: int, from_month: date, to_month: date
    ) -> SpendingTrendResponse:
        if from_month > to_month:
            raise ValidationError(detail="from_month cannot be after to_month")
        start_dt = datetime(from_month.year, from_month.month, 1, tzinfo=UTC)
        if to_month.month == 12:
            end_dt = datetime(to_month.year + 1, 1, 1, tzinfo=UTC)
        else:
            end_dt = datetime(to_month.year, to_month.month + 1, 1, tzinfo=UTC)

        month_bucket = func.date_trunc("month", SpendingTransaction.occurred_at)
        rows = (
            await self.transaction_repo.session.execute(
                select(
                    month_bucket.label("month"),
                    func.coalesce(
                        func.sum(
                            case(
                                (
                                    SpendingTransaction.type == TransactionType.income.value,
                                    SpendingTransaction.amount,
                                ),
                                else_=0,
                            )
                        ),
                        0,
                    ).label("income"),
                    func.coalesce(
                        func.sum(
                            case(
                                (
                                    SpendingTransaction.type == TransactionType.expense.value,
                                    SpendingTransaction.amount,
                                ),
                                else_=0,
                            )
                        ),
                        0,
                    ).label("expense"),
                    func.count(SpendingTransaction.id).label("count"),
                )
                .where(
                    SpendingTransaction.workspace_id == workspace_id,
                    SpendingTransaction.occurred_at >= start_dt,
                    SpendingTransaction.occurred_at < end_dt,
                )
                .group_by(month_bucket)
                .order_by(month_bucket)
            )
        ).all()
        data_by_month: dict[str, SpendingTrendPoint] = {}
        for row in rows:
            month_str = row.month.strftime("%Y-%m")
            income = Decimal(row.income)
            expense = Decimal(row.expense)
            data_by_month[month_str] = SpendingTrendPoint(
                month=month_str,
                total_income=income,
                total_expense=expense,
                net=income - expense,
                transaction_count=int(row.count),
            )

        cursor = from_month.replace(day=1)
        end = to_month.replace(day=1)
        points: list[SpendingTrendPoint] = []
        while cursor <= end:
            month_str = cursor.strftime("%Y-%m")
            points.append(
                data_by_month.get(
                    month_str,
                    SpendingTrendPoint(
                        month=month_str,
                        total_income=Decimal("0"),
                        total_expense=Decimal("0"),
                        net=Decimal("0"),
                        transaction_count=0,
                    ),
                )
            )
            if cursor.month == 12:
                cursor = cursor.replace(year=cursor.year + 1, month=1)
            else:
                cursor = cursor.replace(month=cursor.month + 1)
        return SpendingTrendResponse(
            from_month=from_month.strftime("%Y-%m"),
            to_month=to_month.strftime("%Y-%m"),
            months=points,
        )

    async def get_category_breakdown(
        self,
        workspace_id: int,
        from_date: date,
        to_date: date,
        type_filter: TransactionType,
        limit: int = 10,
    ) -> CategoryBreakdownResponse:
        if from_date > to_date:
            raise ValidationError(detail="from_date cannot be after to_date")
        if (to_date - from_date).days > 24 * 31:
            raise ValidationError(detail="Date range cannot exceed 24 months")

        start_dt = datetime(from_date.year, from_date.month, from_date.day, tzinfo=UTC)
        end_dt = datetime(to_date.year, to_date.month, to_date.day, 23, 59, 59, 999999, tzinfo=UTC)

        # 1. Total amount
        total_stmt = select(func.coalesce(func.sum(SpendingTransaction.amount), 0)).where(
            SpendingTransaction.workspace_id == workspace_id,
            SpendingTransaction.type == type_filter.value,
            SpendingTransaction.occurred_at >= start_dt,
            SpendingTransaction.occurred_at <= end_dt,
        )
        total_amount = Decimal(await self.transaction_repo.session.scalar(total_stmt) or 0)

        # 2. Categories sums
        stmt = (
            select(
                SpendingCategory.public_id,
                SpendingCategory.name,
                func.coalesce(func.sum(SpendingTransaction.amount), 0).label("amount"),
                func.count(SpendingTransaction.id).label("count"),
            )
            .join(SpendingTransaction, SpendingTransaction.category_id == SpendingCategory.id)
            .where(
                SpendingTransaction.workspace_id == workspace_id,
                SpendingTransaction.type == type_filter.value,
                SpendingTransaction.occurred_at >= start_dt,
                SpendingTransaction.occurred_at <= end_dt,
            )
            .group_by(SpendingCategory.id, SpendingCategory.public_id, SpendingCategory.name)
            .order_by(desc(func.sum(SpendingTransaction.amount)))
        )
        rows = (await self.transaction_repo.session.execute(stmt)).all()

        items: list[CategoryBreakdownItem] = []
        other_amount = Decimal("0")
        other_count = 0
        other_cats = 0

        for idx, row in enumerate(rows):
            amount = Decimal(row.amount)
            pct = float((amount / total_amount) * 100) if total_amount > 0 else 0.0
            if idx < limit:
                items.append(
                    CategoryBreakdownItem(
                        category_id=row.public_id,
                        category_name=row.name,
                        amount=amount,
                        pct_of_total=pct,
                        transaction_count=int(row.count),
                    )
                )
            else:
                other_amount += amount
                other_count += int(row.count)
                other_cats += 1

        other = None
        if other_cats > 0:
            other = CategoryBreakdownOther(
                amount=other_amount,
                pct_of_total=float((other_amount / total_amount) * 100)
                if total_amount > 0
                else 0.0,
                category_count=other_cats,
            )

        return CategoryBreakdownResponse(
            from_date=from_date,
            to_date=to_date,
            type=type_filter,
            total=total_amount,
            categories=items,
            other=other,
        )

    async def get_tag_breakdown(
        self,
        workspace_id: int,
        from_date: date,
        to_date: date,
        type_filter: TransactionType,
        limit: int = 10,
    ) -> TagBreakdownResponse:
        if from_date > to_date:
            raise ValidationError(detail="from_date cannot be after to_date")
        if (to_date - from_date).days > 24 * 31:
            raise ValidationError(detail="Date range cannot exceed 24 months")

        start_dt = datetime(from_date.year, from_date.month, from_date.day, tzinfo=UTC)
        end_dt = datetime(to_date.year, to_date.month, to_date.day, 23, 59, 59, 999999, tzinfo=UTC)
        session = self.transaction_repo.session

        total_stmt = select(func.coalesce(func.sum(SpendingTransaction.amount), 0)).where(
            SpendingTransaction.workspace_id == workspace_id,
            SpendingTransaction.type == type_filter.value,
            SpendingTransaction.occurred_at >= start_dt,
            SpendingTransaction.occurred_at <= end_dt,
        )
        total_amount = Decimal(await session.scalar(total_stmt) or 0)

        stmt = (
            select(
                SpendingTag.public_id,
                SpendingTag.name,
                func.coalesce(func.sum(SpendingTransaction.amount), 0).label("amount"),
                func.count(SpendingTransaction.id).label("count"),
            )
            .join(
                SpendingTransactionTag,
                SpendingTransactionTag.tag_id == SpendingTag.id,
            )
            .join(
                SpendingTransaction,
                SpendingTransaction.id == SpendingTransactionTag.transaction_id,
            )
            .where(
                SpendingTag.workspace_id == workspace_id,
                SpendingTransactionTag.workspace_id == workspace_id,
                SpendingTransaction.workspace_id == workspace_id,
                SpendingTransaction.type == type_filter.value,
                SpendingTransaction.occurred_at >= start_dt,
                SpendingTransaction.occurred_at <= end_dt,
            )
            .group_by(SpendingTag.id, SpendingTag.public_id, SpendingTag.name)
            .order_by(desc(func.sum(SpendingTransaction.amount)))
            .limit(limit)
        )
        rows = (await session.execute(stmt)).all()
        return TagBreakdownResponse(
            from_date=from_date,
            to_date=to_date,
            type=type_filter,
            total=total_amount,
            tags=[
                TagBreakdownItem(
                    tag_id=row.public_id,
                    tag_name=row.name,
                    amount=Decimal(row.amount),
                    pct_of_total=float((Decimal(row.amount) / total_amount) * 100)
                    if total_amount > 0
                    else 0.0,
                    transaction_count=int(row.count),
                )
                for row in rows
            ],
        )

    async def get_savings_rate(
        self, workspace_id: int, from_month: date, to_month: date
    ) -> SavingsRateResponse:
        if from_month > to_month:
            raise ValidationError(detail="from_month cannot be after to_month")
        if (to_month.year - from_month.year) * 12 + (to_month.month - from_month.month) >= 24:
            raise ValidationError(detail="Date range cannot exceed 24 months")

        start_dt = datetime(from_month.year, from_month.month, 1, tzinfo=UTC)
        if to_month.month == 12:
            end_dt = datetime(to_month.year + 1, 1, 1, tzinfo=UTC)
        else:
            end_dt = datetime(to_month.year, to_month.month + 1, 1, tzinfo=UTC)

        month_bucket = func.date_trunc("month", SpendingTransaction.occurred_at)
        stmt = (
            select(
                month_bucket.label("month"),
                func.coalesce(
                    func.sum(
                        case(
                            (
                                SpendingTransaction.type == TransactionType.income.value,
                                SpendingTransaction.amount,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ).label("income"),
                func.coalesce(
                    func.sum(
                        case(
                            (
                                SpendingTransaction.type == TransactionType.expense.value,
                                SpendingTransaction.amount,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ).label("expense"),
            )
            .where(
                SpendingTransaction.workspace_id == workspace_id,
                SpendingTransaction.occurred_at >= start_dt,
                SpendingTransaction.occurred_at < end_dt,
            )
            .group_by(month_bucket)
            .order_by(month_bucket)
        )
        rows = (await self.transaction_repo.session.execute(stmt)).all()

        data_by_month = {}
        for row in rows:
            month_str = row.month.strftime("%Y-%m")
            income = Decimal(row.income)
            expense = Decimal(row.expense)
            savings = income - expense
            rate = float((savings / income) * 100) if income > 0 else None
            data_by_month[month_str] = (income, expense, savings, rate)

        cursor = from_month.replace(day=1)
        end = to_month.replace(day=1)
        points: list[SavingsRatePoint] = []
        total_income = Decimal("0")
        total_expense = Decimal("0")

        while cursor <= end:
            month_str = cursor.strftime("%Y-%m")
            if month_str in data_by_month:
                income, expense, savings, rate = data_by_month[month_str]
            else:
                income, expense, savings, rate = Decimal("0"), Decimal("0"), Decimal("0"), None

            points.append(
                SavingsRatePoint(
                    month=month_str,
                    income=income,
                    expense=expense,
                    savings=savings,
                    savings_rate_pct=rate,
                )
            )
            total_income += income
            total_expense += expense

            if cursor.month == 12:
                cursor = cursor.replace(year=cursor.year + 1, month=1)
            else:
                cursor = cursor.replace(month=cursor.month + 1)

        total_savings = total_income - total_expense
        avg_rate = float((total_savings / total_income) * 100) if total_income > 0 else None

        return SavingsRateResponse(
            from_month=from_month.strftime("%Y-%m"),
            to_month=to_month.strftime("%Y-%m"),
            months=points,
            period_totals=SavingsRateTotals(
                total_income=total_income,
                total_expense=total_expense,
                total_savings=total_savings,
                average_savings_rate_pct=avg_rate,
            ),
        )
