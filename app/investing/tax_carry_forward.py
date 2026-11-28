"""Brought-forward capital losses: validation and storage (spec-114 T2).

The owner's filed return (ITR Schedule CFL) is the source of truth, so rows are entered by the
owner or the ``personal`` agent, never derived. The engine reads them through
``TaxService.compute``; ``set_off.py`` decides how they are applied.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ValidationError
from app.finance.models import TaxLossCarryForward
from app.investing.tax.fy import parse_fy_label
from app.investing.tax.set_off import CarryForwardRow

TERMS = ("short_term", "long_term")
MAX_AMOUNT = Decimal("9999999999999999.99")  # Numeric(18, 2)
MAX_NOTE_LENGTH = 200


def _fy(label: str, field: str) -> str:
    try:
        parse_fy_label(label)
    except ValueError as exc:
        raise ValidationError(detail=f"{field}: {exc}") from None
    return label.strip()


def normalize_amount(value: str | Decimal) -> Decimal:
    """A positive, finite amount that fits ``Numeric(18, 2)``, rounded to paise."""
    try:
        amount = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise ValidationError(detail="amount_inr must be a decimal string") from None
    if not amount.is_finite() or amount <= 0:
        raise ValidationError(detail="amount_inr must be greater than 0")
    amount = amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if amount <= 0 or amount > MAX_AMOUNT:
        raise ValidationError(detail=f"amount_inr must be between 0.01 and {MAX_AMOUNT}")
    return amount


def validate_carry_forward(
    *,
    applies_to_fy: str,
    arising_fy: str,
    term: str,
    amount_inr: str | Decimal,
    note: str | None = None,
) -> tuple[str, str, str, Decimal, str | None]:
    """Normalise one row or raise a 422 ``ValidationError`` (REST and MCP share the messages)."""
    applies = _fy(applies_to_fy, "applies_to_fy")
    arising = _fy(arising_fy, "arising_fy")
    if arising >= applies:
        raise ValidationError(detail="arising_fy must be before applies_to_fy")
    if term not in TERMS:
        raise ValidationError(detail="term must be 'short_term' or 'long_term'")
    amount = normalize_amount(amount_inr)
    if note is not None and len(note) > MAX_NOTE_LENGTH:
        raise ValidationError(detail=f"note must be at most {MAX_NOTE_LENGTH} characters")
    return applies, arising, term, amount, note


def to_engine_row(row: TaxLossCarryForward) -> CarryForwardRow:
    return CarryForwardRow(
        applies_to_fy=row.applies_to_fy,
        arising_fy=row.arising_fy,
        term=row.term,
        amount_inr=Decimal(row.amount_inr),
        public_id=str(row.public_id),
        note=row.note,
    )


class TaxLossCarryForwardRepository:
    """Workspace-scoped access to the brought-forward loss rows."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def list_for_fy(self, workspace_id: int, applies_to_fy: str) -> list[TaxLossCarryForward]:
        result = await self.session.execute(
            select(TaxLossCarryForward)
            .where(
                TaxLossCarryForward.workspace_id == workspace_id,
                TaxLossCarryForward.applies_to_fy == applies_to_fy,
            )
            .order_by(TaxLossCarryForward.arising_fy, TaxLossCarryForward.term)
        )
        return list(result.scalars().all())

    async def get_by_public_id(
        self, workspace_id: int, public_id: uuid.UUID
    ) -> TaxLossCarryForward | None:
        result = await self.session.execute(
            select(TaxLossCarryForward).where(
                TaxLossCarryForward.workspace_id == workspace_id,
                TaxLossCarryForward.public_id == public_id,
            )
        )
        return result.scalar_one_or_none()

    async def get_by_key(
        self, workspace_id: int, applies_to_fy: str, arising_fy: str, term: str
    ) -> TaxLossCarryForward | None:
        result = await self.session.execute(
            select(TaxLossCarryForward).where(
                TaxLossCarryForward.workspace_id == workspace_id,
                TaxLossCarryForward.applies_to_fy == applies_to_fy,
                TaxLossCarryForward.arising_fy == arising_fy,
                TaxLossCarryForward.term == term,
            )
        )
        return result.scalar_one_or_none()

    async def create(self, row: TaxLossCarryForward) -> TaxLossCarryForward:
        self.session.add(row)
        await self.session.flush()
        return row

    async def update(self, row: TaxLossCarryForward, **changes: object) -> TaxLossCarryForward:
        for key, value in changes.items():
            setattr(row, key, value)
        row.updated_at = datetime.now(UTC)
        self.session.add(row)
        await self.session.flush()
        return row

    async def delete(self, row: TaxLossCarryForward) -> None:
        await self.session.execute(
            delete(TaxLossCarryForward).where(TaxLossCarryForward.id == row.id)
        )
        await self.session.flush()
