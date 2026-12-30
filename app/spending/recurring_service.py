"""Recurring spending transaction rules and generation."""

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from app.spending.response_helpers import (
    recurring_response,
)

if TYPE_CHECKING:
    pass

from app.core.exceptions import (
    NotFoundError,
    ValidationError,
)
from app.core.pagination import DEFAULT_LIMIT
from app.core.recurrence import advance_due_date, first_due_date, validate_recurrence_fields
from app.finance.repository import AccountRepository, FinanceSettingRepository
from app.spending.models import (
    RecurringTransaction,
)
from app.spending.repository import (
    CategoryRepository,
    RecurringTransactionRepository,
    TransactionRepository,
)
from app.spending.schemas import (
    RecurringTransactionCreate,
    RecurringTransactionResponse,
    RecurringTransactionUpdate,
    UpcomingPreviewResponse,
    UpcomingTransactionItem,
)
from app.spending.transaction_service import resolve_account_id, resolve_create_account_id


class RecurringTransactionService:
    def __init__(
        self,
        recurring_repo: RecurringTransactionRepository,
        tx_repo: TransactionRepository,
        category_repo: CategoryRepository,
        account_repo: AccountRepository,
        setting_repo: FinanceSettingRepository | None = None,
    ):
        self.recurring_repo = recurring_repo
        self.tx_repo = tx_repo
        self.category_repo = category_repo
        self.account_repo = account_repo
        self.setting_repo = setting_repo

    async def _build_category_cache(self, workspace_id: int) -> dict[int, uuid.UUID]:
        cats, _ = await self.category_repo.get_all(workspace_id, limit=10000, offset=0)
        return {c.id: c.public_id for c in cats}

    async def _build_account_cache(self, workspace_id: int) -> dict[int, uuid.UUID]:
        accounts = await self.account_repo.list_workspace_account_rows(
            workspace_id, limit=10000, offset=0
        )
        return {a.id: a.public_id for a in accounts}

    async def get_due_between(
        self, workspace_id: int, start_date, end_date
    ) -> list[tuple[RecurringTransaction, str]]:
        """Active recurring rules due in [start_date, end_date], paired with
        their category name — the morning briefing's "recurring due soon"
        line (spec-067) needs a human label, not just a category_id."""
        rules = await self.recurring_repo.get_due_between(workspace_id, start_date, end_date)
        if not rules:
            return []
        cats, _ = await self.category_repo.get_all(workspace_id, limit=10000, offset=0)
        name_by_id = {c.id: c.name for c in cats}
        return [(rule, name_by_id.get(rule.category_id, "Uncategorized")) for rule in rules]

    async def list_recurring_with_details(
        self,
        workspace_id: int,
        is_active: bool | None = True,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
    ) -> tuple[list[RecurringTransactionResponse], int]:
        items, total = await self.list_recurring(workspace_id, is_active, limit, offset)
        cat_cache = await self._build_category_cache(workspace_id)
        acct_cache = await self._build_account_cache(workspace_id)
        detailed = [
            recurring_response(
                item, cat_cache.get(item.category_id), acct_cache.get(item.account_id)
            )
            for item in items
        ]
        return detailed, total

    async def create_recurring_with_details(
        self,
        workspace_id: int,
        actor_id: int,
        payload: RecurringTransactionCreate,
    ) -> RecurringTransactionResponse:
        item = await self.create_recurring(workspace_id, actor_id, payload)
        account_public_id = None
        if item.account_id is not None:
            if payload.account_id is not None:
                account_public_id = payload.account_id
            else:
                account = await self.account_repo.get_by_id(workspace_id, item.account_id)
                account_public_id = account.public_id if account else None
        return recurring_response(item, payload.category_id, account_public_id)

    async def get_recurring_with_details(
        self,
        workspace_id: int,
        recurring_id: uuid.UUID,
    ) -> RecurringTransactionResponse:
        item = await self.get_recurring(workspace_id, recurring_id)
        category = await self.category_repo.get_by_id(workspace_id, item.category_id)
        category_public_id = category.public_id if category else None
        account_public_id = None
        if item.account_id is not None:
            account = await self.account_repo.get_by_id(workspace_id, item.account_id)
            account_public_id = account.public_id if account else None
        return recurring_response(item, category_public_id, account_public_id)

    async def update_recurring_with_details(
        self,
        workspace_id: int,
        recurring_id: uuid.UUID,
        payload: RecurringTransactionUpdate,
    ) -> RecurringTransactionResponse:
        item = await self.update_recurring(workspace_id, recurring_id, payload)
        category = await self.category_repo.get_by_id(workspace_id, item.category_id)
        category_public_id = category.public_id if category else None
        account_public_id = None
        if item.account_id is not None:
            account = await self.account_repo.get_by_id(workspace_id, item.account_id)
            account_public_id = account.public_id if account else None
        return recurring_response(item, category_public_id, account_public_id)

    async def list_recurring(
        self, workspace_id: int, is_active: bool | None, limit: int, offset: int
    ) -> tuple[Sequence[RecurringTransaction], int]:
        return await self.recurring_repo.get_all(workspace_id, is_active, limit, offset)

    async def create_recurring(
        self, workspace_id: int, user_id: int, payload: RecurringTransactionCreate
    ) -> RecurringTransaction:
        category = await self.category_repo.get_by_public_id(workspace_id, payload.category_id)
        if not category:
            raise NotFoundError(
                detail=f"Category with id {payload.category_id} not found in this workspace"
            )
        if payload.end_date and payload.end_date < payload.anchor_date:
            raise ValidationError(detail="end_date cannot be before anchor_date")
        account_id = await resolve_create_account_id(
            self.account_repo, self.setting_repo, workspace_id, payload.account_id
        )
        recurring = RecurringTransaction(
            workspace_id=workspace_id,
            user_id=user_id,
            category_id=category.id,  # type: ignore[arg-type]
            account_id=account_id,
            amount=payload.amount,
            type=payload.type,
            description=payload.description,
            frequency=payload.frequency,
            interval=payload.interval,
            anchor_date=payload.anchor_date,
            next_due_date=first_due_date(
                payload.anchor_date,
                datetime.now(UTC).date(),
                payload.frequency,
                payload.interval,
                monthly_mode=payload.monthly_mode,
                by_weekday=payload.by_weekday,
                by_ordinal=payload.by_ordinal,
            ),
            end_date=payload.end_date,
            monthly_mode=payload.monthly_mode,
            by_weekday=payload.by_weekday,
            by_ordinal=payload.by_ordinal,
        )
        return await self.recurring_repo.create(recurring)

    async def get_recurring(self, workspace_id: int, public_id: uuid.UUID) -> RecurringTransaction:
        recurring = await self.recurring_repo.get_by_public_id(workspace_id, public_id)
        if not recurring:
            raise NotFoundError(detail=f"Recurring transaction with id {public_id} not found")
        return recurring

    async def update_recurring(
        self, workspace_id: int, public_id: uuid.UUID, payload: RecurringTransactionUpdate
    ) -> RecurringTransaction:
        recurring = await self.get_recurring(workspace_id, public_id)
        update_data = payload.model_dump(exclude_unset=True)
        if "account_id" in update_data:
            account_public_id = update_data.pop("account_id")
            if account_public_id is None:
                if recurring.account_id is not None:
                    raise ValidationError(
                        detail=(
                            "account_id cannot be cleared once set; provide a replacement "
                            "account_id."
                        )
                    )
            else:
                update_data["account_id"] = await resolve_account_id(
                    self.account_repo, workspace_id, account_public_id
                )
        if "frequency" in update_data and update_data["frequency"] not in {
            "daily",
            "weekly",
            "monthly",
            "yearly",
        }:
            raise ValidationError(
                detail="Invalid frequency. Use daily, weekly, monthly, or yearly."
            )
        if "anchor_date" in update_data and update_data["anchor_date"] is None:
            raise ValidationError(detail="anchor_date cannot be null")
        new_anchor = update_data.get("anchor_date", recurring.anchor_date)
        new_end = update_data.get("end_date", recurring.end_date)
        if new_end and new_end < new_anchor:
            raise ValidationError(detail="end_date cannot be before anchor_date")
        schedule_changed = any(
            key in update_data and update_data[key] != getattr(recurring, key)
            for key in (
                "anchor_date",
                "frequency",
                "interval",
                "monthly_mode",
                "by_weekday",
                "by_ordinal",
            )
        )
        for key, value in update_data.items():
            setattr(recurring, key, value)
        try:
            validate_recurrence_fields(
                recurring.frequency,
                recurring.monthly_mode,
                recurring.by_weekday,
                recurring.by_ordinal,
            )
        except ValueError as exc:
            raise ValidationError(detail=str(exc)) from exc
        if schedule_changed:
            recurring.next_due_date = first_due_date(
                recurring.anchor_date,
                datetime.now(UTC).date(),
                recurring.frequency,
                recurring.interval,
                monthly_mode=recurring.monthly_mode,
                by_weekday=recurring.by_weekday,
                by_ordinal=recurring.by_ordinal,
            )
            if recurring.end_date and recurring.next_due_date > recurring.end_date:
                recurring.is_active = False
        recurring.updated_at = datetime.now(UTC)
        return await self.recurring_repo.save(recurring)

    async def deactivate_recurring(self, workspace_id: int, public_id: uuid.UUID) -> None:
        recurring = await self.get_recurring(workspace_id, public_id)
        recurring.is_active = False
        recurring.updated_at = datetime.now(UTC)
        await self.recurring_repo.save(recurring)

    async def upcoming_preview(
        self, workspace_id: int, days: int, category_repo: CategoryRepository
    ) -> UpcomingPreviewResponse:
        """Project upcoming transactions for the next N days without writing to the DB."""

        if days < 1 or days > 365:
            raise ValidationError(detail="days must be between 1 and 365")

        today = datetime.now(UTC).date()
        horizon = today + timedelta(days=days)

        # Fetch all active recurring rules for this workspace
        all_active, _ = await self.recurring_repo.get_all(
            workspace_id, is_active=True, limit=10000, offset=0
        )

        # Build category/account public_id lookups
        cats, _ = await category_repo.get_all(workspace_id, limit=10000, offset=0)
        cat_pub_id: dict[int, uuid.UUID] = {c.id: c.public_id for c in cats}  # type: ignore[union-attr]
        acct_pub_id = await self._build_account_cache(workspace_id)

        items: list[UpcomingTransactionItem] = []
        for recurrence in all_active:
            # Start projecting from next_due_date
            projected = recurrence.next_due_date
            iterations = 0
            while projected <= horizon and iterations < 500:
                iterations += 1
                if recurrence.end_date and projected > recurrence.end_date:
                    break
                if projected >= today:
                    cat_public_id = cat_pub_id.get(recurrence.category_id)
                    if cat_public_id is None:
                        break
                    items.append(
                        UpcomingTransactionItem(
                            recurring_public_id=recurrence.public_id,
                            category_id=cat_public_id,
                            account_id=acct_pub_id.get(recurrence.account_id),
                            amount=recurrence.amount,
                            type=recurrence.type,
                            description=recurrence.description,
                            projected_date=projected,
                            frequency=recurrence.frequency,
                            interval=recurrence.interval,
                        )
                    )
                projected = advance_due_date(
                    projected,
                    recurrence.frequency,
                    recurrence.interval,
                    anchor_day=recurrence.anchor_date.day,
                    monthly_mode=recurrence.monthly_mode,
                    by_weekday=recurrence.by_weekday,
                    by_ordinal=recurrence.by_ordinal,
                )

        items.sort(key=lambda x: x.projected_date)
        return UpcomingPreviewResponse(
            days=days,
            from_date=today,
            to_date=horizon,
            items=items,
        )
