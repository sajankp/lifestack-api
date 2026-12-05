"""Spending categories, category groups, and tags."""

import uuid
from collections.abc import Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    pass

from app.core.audit import AuditLogger, snapshot_columns
from app.core.exceptions import (
    CategoryInUseError,
    ConflictError,
    NotFoundError,
    ValidationError,
)
from app.core.pagination import DEFAULT_LIMIT
from app.spending.models import (
    CategoryGroup,
    SpendingBudget,
    SpendingCategory,
    SpendingTag,
)
from app.spending.repository import (
    BudgetRepository,
    CategoryGroupRepository,
    CategoryRepository,
    TagRepository,
)
from app.spending.schemas import (
    CategoryCreate,
    CategoryGroupCreate,
    CategoryGroupUpdate,
    CategoryUpdate,
    TagCreate,
    TagUpdate,
)


def add_months(d: date, months: int) -> date:
    month = d.month - 1 + months
    year = d.year + month // 12
    month = month % 12 + 1
    return date(year, month, 1)


def merge_budget_intervals(
    target_budgets: list[SpendingBudget],
    source_budgets: list[SpendingBudget],
) -> list[dict]:
    boundaries = set()
    for b in target_budgets + source_budgets:
        boundaries.add(b.start_month)
        if b.end_month is not None:
            boundaries.add(add_months(b.end_month, 1))

    sorted_boundaries = sorted(boundaries)
    if not sorted_boundaries:
        return []

    intervals = []
    for i in range(len(sorted_boundaries)):
        start = sorted_boundaries[i]
        end_month = None
        if i + 1 < len(sorted_boundaries):
            end_month = add_months(sorted_boundaries[i + 1], -1)

        # Find target amount
        target_amount = Decimal("0")
        for tb in target_budgets:
            if tb.start_month <= start and (tb.end_month is None or tb.end_month >= start):
                target_amount = tb.amount
                break

        # Find source amount
        source_amount = Decimal("0")
        for sb in source_budgets:
            if sb.start_month <= start and (sb.end_month is None or sb.end_month >= start):
                source_amount += sb.amount

        combined_amount = target_amount + source_amount
        if combined_amount > 0:
            intervals.append({
                "start_month": start,
                "end_month": end_month,
                "amount": combined_amount,
            })

    # Merge consecutive intervals with the same amount
    merged_intervals = []
    for interval in intervals:
        if not merged_intervals:
            merged_intervals.append(interval)
        else:
            last = merged_intervals[-1]
            is_consecutive = (
                last["end_month"] is not None
                and add_months(last["end_month"], 1) == interval["start_month"]
            )

            if is_consecutive and last["amount"] == interval["amount"]:
                last["end_month"] = interval["end_month"]
            else:
                merged_intervals.append(interval)

    return merged_intervals


# Default system categories seeded during registration
DEFAULT_CATEGORIES: list[dict] = [
    {"name": "Food & Dining", "icon": "🍽️", "color": "#FF6B6B"},
    {"name": "Transport", "icon": "🚗", "color": "#4ECDC4"},
    {"name": "Housing", "icon": "🏠", "color": "#45B7D1"},
    {"name": "Health", "icon": "💊", "color": "#96CEB4"},
    {"name": "Entertainment", "icon": "🎬", "color": "#FFEAA7"},
    {"name": "Shopping", "icon": "🛍️", "color": "#DDA0DD"},
    {"name": "Income", "icon": "💰", "color": "#98FB98"},
    {"name": "Other", "icon": "📦", "color": "#D3D3D3"},
]


def _normalize(name: str) -> str:
    return name.strip().lower()


_CATEGORY_AUDIT_FIELDS = (
    "name",
    "color",
    "icon",
    "is_system",
)


def _snapshot_category(category: SpendingCategory) -> dict:
    return snapshot_columns(category, _CATEGORY_AUDIT_FIELDS)


class CategoryGroupService:
    def __init__(
        self,
        repository: CategoryGroupRepository,
        budget_repo: BudgetRepository,
        category_repo: CategoryRepository,
    ):
        self.repository = repository
        self.budget_repo = budget_repo
        self.category_repo = category_repo

    async def list_groups(
        self, workspace_id: int, limit: int = DEFAULT_LIMIT, offset: int = 0
    ) -> tuple[Sequence[CategoryGroup], int]:
        return await self.repository.get_all(workspace_id, limit, offset)

    async def get_group(self, workspace_id: int, public_id: uuid.UUID) -> CategoryGroup:
        group = await self.repository.get_by_public_id(workspace_id, public_id)
        if not group:
            raise NotFoundError(
                detail=f"Category group with id {public_id} not found in this workspace"
            )
        return group

    async def create_group(
        self,
        workspace_id: int,
        group_in: CategoryGroupCreate,
        actor_id: int | None = None,
        audit_logger: AuditLogger | None = None,
    ) -> CategoryGroup:
        normalized = _normalize(group_in.name)
        existing = await self.repository.get_by_normalized_name(workspace_id, normalized)
        if existing:
            raise ConflictError(detail="A category group with this name already exists")

        group = CategoryGroup(
            workspace_id=workspace_id,
            name=group_in.name,
            normalized_name=normalized,
            color=group_in.color,
            icon=group_in.icon,
        )
        group = await self.repository.create(group)

        if audit_logger and actor_id is not None:
            after_snap = {
                "name": group.name,
                "color": group.color,
                "icon": group.icon,
            }
            await audit_logger.log(
                workspace_id=workspace_id,
                actor_id=actor_id,
                action="create",
                module="spending",
                entity_type="category_group",
                entity_id=group.id,
                details={
                    "entity_public_id": str(group.public_id),
                    "before": None,
                    "after": after_snap,
                    "changed_fields": list(after_snap.keys()),
                },
            )
        return group

    async def update_group(
        self,
        workspace_id: int,
        public_id: uuid.UUID,
        group_in: CategoryGroupUpdate,
        actor_id: int | None = None,
        audit_logger: AuditLogger | None = None,
    ) -> CategoryGroup:
        group = await self.get_group(workspace_id, public_id)
        before_snap = {
            "name": group.name,
            "color": group.color,
            "icon": group.icon,
        }

        changed_fields = []
        if group_in.name is not None and group_in.name != group.name:
            normalized = _normalize(group_in.name)
            existing = await self.repository.get_by_normalized_name(workspace_id, normalized)
            if existing and existing.id != group.id:
                raise ConflictError(detail="A category group with this name already exists")
            group.name = group_in.name
            group.normalized_name = normalized
            changed_fields.append("name")

        if group_in.color is not None and group_in.color != group.color:
            group.color = group_in.color
            changed_fields.append("color")

        if group_in.icon is not None and group_in.icon != group.icon:
            group.icon = group_in.icon
            changed_fields.append("icon")

        if changed_fields:
            group.updated_at = datetime.now(UTC)
            await self.repository.save(group)

            if audit_logger and actor_id is not None:
                await audit_logger.log(
                    workspace_id=workspace_id,
                    actor_id=actor_id,
                    action="update",
                    module="spending",
                    entity_type="category_group",
                    entity_id=group.id,
                    details={
                        "entity_public_id": str(group.public_id),
                        "before": before_snap,
                        "after": {
                            "name": group.name,
                            "color": group.color,
                            "icon": group.icon,
                        },
                        "changed_fields": changed_fields,
                    },
                )
        return group

    async def delete_group(
        self,
        workspace_id: int,
        public_id: uuid.UUID,
        actor_id: int | None = None,
        audit_logger: AuditLogger | None = None,
    ) -> None:
        group = await self.get_group(workspace_id, public_id)
        if await self.budget_repo.has_current_or_future_budget(workspace_id, group.id):
            raise ConflictError(
                detail="Cannot delete a category group that has a budget for the current or a future month"
            )
        before_snap = {
            "name": group.name,
            "color": group.color,
            "icon": group.icon,
        }
        await self.category_repo.ungroup_categories(workspace_id, group.id)
        await self.budget_repo.delete_by_group_id(workspace_id, group.id)
        await self.repository.delete(group)

        if audit_logger and actor_id is not None:
            await audit_logger.log(
                workspace_id=workspace_id,
                actor_id=actor_id,
                action="delete",
                module="spending",
                entity_type="category_group",
                entity_id=group.id,
                details={
                    "entity_public_id": str(group.public_id),
                    "before": before_snap,
                    "after": None,
                    "changed_fields": [],
                },
            )


class CategoryService:
    def __init__(
        self,
        repository: CategoryRepository,
        budget_repo: BudgetRepository | None = None,
        group_repo: CategoryGroupRepository | None = None,
        session=None,
    ):
        self.repository = repository
        self.budget_repo = budget_repo
        self.group_repo = group_repo
        self.session = session

    async def list_categories(
        self, workspace_id: int, limit: int = DEFAULT_LIMIT, offset: int = 0
    ) -> tuple[Sequence[SpendingCategory], int]:
        return await self.repository.get_all(workspace_id, limit, offset)

    async def get_category(self, workspace_id: int, public_id: uuid.UUID) -> SpendingCategory:
        category = await self.repository.get_by_public_id(workspace_id, public_id)
        if not category:
            raise NotFoundError(detail=f"Category with id {public_id} not found in this workspace")
        return category

    async def create_category(
        self,
        workspace_id: int,
        category_in: CategoryCreate,
        actor_id: int | None = None,
        audit_logger: AuditLogger | None = None,
    ) -> SpendingCategory:
        normalized = _normalize(category_in.name)
        existing = await self.repository.get_by_normalized_name(workspace_id, normalized)
        if existing:
            raise ConflictError(detail=f"A category named '{category_in.name}' already exists")

        category = SpendingCategory(
            workspace_id=workspace_id,
            name=category_in.name,
            normalized_name=normalized,
            color=category_in.color,
            icon=category_in.icon,
        )
        category = await self.repository.create(category)

        if audit_logger and actor_id is not None:
            after_snap = _snapshot_category(category)
            await audit_logger.log(
                workspace_id=workspace_id,
                actor_id=actor_id,
                action="create",
                module="spending",
                entity_type="spending_category",
                entity_id=category.id,  # type: ignore[arg-type]
                details={
                    "entity_public_id": str(category.public_id),
                    "before": None,
                    "after": after_snap,
                    "changed_fields": list(after_snap.keys()),
                },
            )
        return category

    async def update_category(
        self,
        workspace_id: int,
        public_id: uuid.UUID,
        category_in: CategoryUpdate,
        actor_id: int | None = None,
        audit_logger: AuditLogger | None = None,
    ) -> SpendingCategory:
        category = await self.get_category(workspace_id, public_id)
        before_snap = _snapshot_category(category)

        update_data = category_in.model_dump(exclude_unset=True)
        if not update_data:
            return category

        if "category_group_id" in update_data:
            uuid_val = update_data["category_group_id"]
            if uuid_val is not None:
                if self.group_repo is None:
                    raise ValidationError(
                        detail="Group repository is required to update group association"
                    )
                group = await self.group_repo.get_by_public_id(workspace_id, uuid_val)
                if not group:
                    raise NotFoundError(detail="Category group not found")
                category.category_group_id = group.id
            else:
                category.category_group_id = None
            del update_data["category_group_id"]

        if "name" in update_data:
            new_normalized = _normalize(update_data["name"])
            if new_normalized != category.normalized_name:
                existing = await self.repository.get_by_normalized_name(
                    workspace_id, new_normalized
                )
                if existing:
                    raise ConflictError(
                        detail=f"A category named '{update_data['name']}' already exists"
                    )
            update_data["normalized_name"] = new_normalized

        for key, value in update_data.items():
            setattr(category, key, value)
        category.updated_at = datetime.now(UTC)
        category = await self.repository.save(category)

        if audit_logger and actor_id is not None:
            after_snap = _snapshot_category(category)
            changed_fields = [k for k in before_snap if before_snap[k] != after_snap[k]]
            await audit_logger.log(
                workspace_id=workspace_id,
                actor_id=actor_id,
                action="update",
                module="spending",
                entity_type="spending_category",
                entity_id=category.id,  # type: ignore[arg-type]
                details={
                    "entity_public_id": str(category.public_id),
                    "before": before_snap,
                    "after": after_snap,
                    "changed_fields": changed_fields,
                },
            )
        return category

    async def delete_category(
        self,
        workspace_id: int,
        public_id: uuid.UUID,
        actor_id: int | None = None,
        audit_logger: AuditLogger | None = None,
    ) -> None:
        category = await self.get_category(workspace_id, public_id)
        if await self.repository.has_usage(category.id):  # type: ignore[arg-type]
            raise CategoryInUseError(
                detail="Cannot delete a category that is in use by transactions, budgets, or recurring rules"
            )
        before_snap = _snapshot_category(category)
        await self.repository.delete(category)

        if audit_logger and actor_id is not None:
            await audit_logger.log(
                workspace_id=workspace_id,
                actor_id=actor_id,
                action="delete",
                module="spending",
                entity_type="spending_category",
                entity_id=category.id,  # type: ignore[arg-type]
                details={
                    "entity_public_id": str(category.public_id),
                    "before": before_snap,
                    "after": None,
                    "changed_fields": [],
                },
            )

    async def merge_categories(
        self,
        workspace_id: int,
        target_public_id: uuid.UUID,
        source_public_ids: list[uuid.UUID],
        actor_id: int | None = None,
        audit_logger: AuditLogger | None = None,
    ) -> None:
        if not source_public_ids:
            raise ValidationError(detail="source_public_ids cannot be empty")

        source_public_ids = list(set(source_public_ids))
        if target_public_id in source_public_ids:
            raise ValidationError(detail="target_public_id cannot be in source_public_ids")

        target_category = await self.get_category(workspace_id, target_public_id)
        source_categories = []
        for spid in source_public_ids:
            cat = await self.get_category(workspace_id, spid)
            source_categories.append(cat)

        target_id = target_category.id
        source_ids = [c.id for c in source_categories]

        if self.budget_repo is None or self.session is None:
            raise ValidationError(
                detail="Budget repository and session are required to merge categories"
            )

        # 1. Reassign transactions & recurring rules
        tx_count = await self.repository.reassign_transactions(workspace_id, source_ids, target_id)
        recurring_count = await self.repository.reassign_recurring_rules(
            workspace_id, source_ids, target_id
        )

        # 2. Merge range-based budgets
        all_budgets = await self.budget_repo.get_by_category_ids(
            workspace_id, [target_id] + source_ids
        )
        target_budgets = [b for b in all_budgets if b.category_id == target_id]
        source_budgets = [b for b in all_budgets if b.category_id in source_ids]

        merged_intervals = merge_budget_intervals(target_budgets, source_budgets)

        # Delete existing budgets
        await self.budget_repo.delete_by_category_ids(workspace_id, [target_id] + source_ids)

        # Create new merged budgets
        budgets_summed = 0
        budgets_repointed = 0
        for interval in merged_intervals:
            has_target = any(
                tb.start_month <= interval["start_month"]
                and (tb.end_month is None or tb.end_month >= interval["start_month"])
                for tb in target_budgets
            )
            has_source = any(
                sb.start_month <= interval["start_month"]
                and (sb.end_month is None or sb.end_month >= interval["start_month"])
                for sb in source_budgets
            )
            if has_target and has_source:
                budgets_summed += 1
            else:
                if has_source:
                    budgets_repointed += 1

            new_budget = SpendingBudget(
                workspace_id=workspace_id,
                category_id=target_id,
                category_group_id=None,
                amount=interval["amount"],
                start_month=interval["start_month"],
                end_month=interval["end_month"],
                source_type="manual",
            )
            self.session.add(new_budget)

        await self.session.flush()

        # Delete source categories
        for cat in source_categories:
            await self.repository.delete(cat)

        if audit_logger and actor_id is not None:
            await audit_logger.log(
                workspace_id=workspace_id,
                actor_id=actor_id,
                action="merge",
                module="spending",
                entity_type="spending_category",
                entity_id=target_id,
                details={
                    "entity_public_id": str(target_public_id),
                    "before": None,
                    "after": None,
                    "changed_fields": [],
                    "source_public_ids": [str(c.public_id) for c in source_categories],
                    "target_public_id": str(target_public_id),
                    "transactions_moved": tx_count,
                    "recurring_rules_moved": recurring_count,
                    "budgets_summed": budgets_summed,
                    "budgets_repointed": budgets_repointed,
                },
            )

    async def provision_default_categories(self, workspace_id: int) -> None:
        """Insert system categories for a newly created workspace."""
        categories = [
            SpendingCategory(
                workspace_id=workspace_id,
                name=cat["name"],
                normalized_name=_normalize(cat["name"]),
                is_system=True,
                color=cat.get("color"),
                icon=cat.get("icon"),
            )
            for cat in DEFAULT_CATEGORIES
        ]
        await self.repository.create_many(categories)


class TagService:
    def __init__(self, repository: TagRepository):
        self.repository = repository

    async def list_tags(
        self,
        workspace_id: int,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
        search: str | None = None,
    ) -> tuple[Sequence[SpendingTag], int]:
        return await self.repository.get_all(workspace_id, limit, offset, search)

    async def get_tag(self, workspace_id: int, public_id: uuid.UUID) -> SpendingTag:
        tag = await self.repository.get_by_public_id(workspace_id, public_id)
        if not tag:
            raise NotFoundError(detail=f"Tag with id {public_id} not found in this workspace")
        return tag

    async def create_tag(
        self,
        workspace_id: int,
        tag_in: TagCreate,
        actor_id: int | None = None,
        audit_logger: AuditLogger | None = None,
    ) -> SpendingTag:
        name = " ".join(tag_in.name.strip().split())
        normalized = _normalize(name)
        existing = await self.repository.get_by_normalized_name(workspace_id, normalized)
        if existing:
            return existing
        tag = await self.repository.create(
            SpendingTag(
                workspace_id=workspace_id,
                name=name,
                normalized_name=normalized,
                color=tag_in.color,
            )
        )
        if audit_logger and actor_id is not None:
            after_snap = {
                "name": tag.name,
                "color": tag.color,
            }
            await audit_logger.log(
                workspace_id=workspace_id,
                actor_id=actor_id,
                action="create",
                module="spending",
                entity_type="spending_tag",
                entity_id=tag.id,  # type: ignore[arg-type]
                details={
                    "entity_public_id": str(tag.public_id),
                    "before": None,
                    "after": after_snap,
                    "changed_fields": list(after_snap.keys()),
                },
            )
        return tag

    async def update_tag(
        self,
        workspace_id: int,
        public_id: uuid.UUID,
        tag_in: TagUpdate,
        actor_id: int | None = None,
        audit_logger: AuditLogger | None = None,
    ) -> SpendingTag:
        tag = await self.get_tag(workspace_id, public_id)
        before_snap = {
            "name": tag.name,
            "color": tag.color,
        }
        update_data = tag_in.model_dump(exclude_unset=True)
        if "name" in update_data and update_data["name"] is not None:
            name = " ".join(update_data["name"].strip().split())
            normalized = _normalize(name)
            existing = await self.repository.get_by_normalized_name(workspace_id, normalized)
            if existing and existing.id != tag.id:
                raise ConflictError(detail=f"A tag named '{name}' already exists")
            tag.name = name
            tag.normalized_name = normalized
        if "color" in update_data:
            tag.color = update_data["color"]
        tag.updated_at = datetime.now(UTC)
        updated_tag = await self.repository.save(tag)

        if audit_logger and actor_id is not None:
            after_snap = {
                "name": updated_tag.name,
                "color": updated_tag.color,
            }
            changed_fields = [
                k for k in ("name", "color") if before_snap.get(k) != after_snap.get(k)
            ]
            if changed_fields:
                await audit_logger.log(
                    workspace_id=workspace_id,
                    actor_id=actor_id,
                    action="update",
                    module="spending",
                    entity_type="spending_tag",
                    entity_id=updated_tag.id,  # type: ignore[arg-type]
                    details={
                        "entity_public_id": str(updated_tag.public_id),
                        "before": before_snap,
                        "after": after_snap,
                        "changed_fields": changed_fields,
                    },
                )
        return updated_tag

    async def delete_tag(
        self,
        workspace_id: int,
        public_id: uuid.UUID,
        actor_id: int | None = None,
        audit_logger: AuditLogger | None = None,
    ) -> None:
        tag = await self.get_tag(workspace_id, public_id)
        before_snap = {
            "name": tag.name,
            "color": tag.color,
        }
        await self.repository.delete(tag)
        if audit_logger and actor_id is not None:
            await audit_logger.log(
                workspace_id=workspace_id,
                actor_id=actor_id,
                action="delete",
                module="spending",
                entity_type="spending_tag",
                entity_id=tag.id,  # type: ignore[arg-type]
                details={
                    "entity_public_id": str(tag.public_id),
                    "before": before_snap,
                    "after": None,
                    "changed_fields": list(before_snap.keys()),
                },
            )
