import uuid
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any

from app.core.audit import AuditLogger
from app.core.exceptions import ConflictError, NotFoundError, ValidationError
from app.core.pagination import DEFAULT_LIMIT
from app.finance.models import (
    Account,
    CapitalTransfer,
)
from app.finance.repository import (
    AccountRepository,
    CapitalTransferRepository,
    CurrencyRepository,
)
from app.finance.schemas import (
    CapitalTransferCreate,
    CapitalTransferUpdate,
)
from app.finance.statement_service import StatementService


class CapitalTransferService:
    def __init__(
        self,
        transfer_repository: CapitalTransferRepository,
        account_repository: AccountRepository,
        currency_repository: CurrencyRepository,
        cash_balance_repository=None,
    ):
        self.transfer_repository = transfer_repository
        self.account_repository = account_repository
        self.currency_repository = currency_repository
        self.cash_balance_repository = cash_balance_repository

    def _serialize_transfer(
        self,
        transfer: CapitalTransfer,
        from_account: Account | None,
        to_account: Account | None,
    ) -> dict[str, Any]:
        return {
            "public_id": transfer.public_id,
            "from_module": transfer.from_module,
            "to_module": transfer.to_module,
            "from_account_id": transfer.from_account_id,
            "to_account_id": transfer.to_account_id,
            "from_account_public_id": from_account.public_id if from_account else None,
            "to_account_public_id": to_account.public_id if to_account else None,
            "from_account_name": from_account.name if from_account else None,
            "to_account_name": to_account.name if to_account else None,
            "from_account_type": from_account.account_type if from_account else None,
            "to_account_type": to_account.account_type if to_account else None,
            "from_currency_code": transfer.from_currency_code,
            "to_currency_code": transfer.to_currency_code,
            "gross_amount": transfer.gross_amount,
            "fx_rate_used": transfer.fx_rate_used,
            "fx_fee_amount": transfer.fx_fee_amount,
            "platform_fee_amount": transfer.platform_fee_amount,
            "tax_amount": transfer.tax_amount,
            "net_amount_received": transfer.net_amount_received,
            "occurred_at": transfer.occurred_at,
            "notes": transfer.notes,
            "source_type": transfer.source_type,
            "source_ref": transfer.source_ref,
            "created_at": transfer.created_at,
            "updated_at": transfer.updated_at,
        }

    def _validate_transfer_amounts(
        self,
        *,
        from_currency_code: str,
        to_currency_code: str,
        gross_amount: Decimal,
        fx_rate_used: Decimal | None,
        fx_fee_amount: Decimal | None,
        platform_fee_amount: Decimal | None,
        tax_amount: Decimal | None,
        net_amount_received: Decimal,
    ) -> None:
        """Validate FX-rate/currency consistency, positive amounts, and gross/net
        arithmetic for a transfer. Shared by create_transfer and update_transfer,
        which both run this check before persisting."""
        if gross_amount <= Decimal("0"):
            raise ValidationError(detail="gross_amount must be greater than zero")
        if net_amount_received <= Decimal("0"):
            raise ValidationError(detail="net_amount_received must be greater than zero")
        if (fx_fee_amount or Decimal("0")) < Decimal("0"):
            raise ValidationError(detail="fx_fee_amount cannot be negative")
        if (platform_fee_amount or Decimal("0")) < Decimal("0"):
            raise ValidationError(detail="platform_fee_amount cannot be negative")
        if (tax_amount or Decimal("0")) < Decimal("0"):
            raise ValidationError(detail="tax_amount cannot be negative")

        if from_currency_code == to_currency_code:
            if fx_rate_used is not None and fx_rate_used != Decimal("1"):
                raise ValidationError(
                    detail="FX rate must be 1.0 when transferring between the same currency"
                )
            fx_rate = Decimal("1")
        else:
            if fx_rate_used is None:
                raise ValidationError(detail="FX rate is required for cross-currency transfers")
            if fx_rate_used <= Decimal("0"):
                raise ValidationError(detail="fx_rate_used must be greater than zero")
            fx_rate = fx_rate_used

        converted_gross = gross_amount * fx_rate
        total_fees = (
            (fx_fee_amount or Decimal("0"))
            + (platform_fee_amount or Decimal("0"))
            + (tax_amount or Decimal("0"))
        )
        difference = abs(converted_gross - total_fees - net_amount_received)
        if difference > Decimal("0.01"):
            raise ValidationError(
                detail=(
                    f"Transfer arithmetic inconsistent: "
                    f"gross ({gross_amount:.2f}) * rate ({fx_rate:.4f}) - fees ({total_fees:.2f}) "
                    f"≠ net ({net_amount_received:.2f}). Difference: {difference:.4f}"
                )
            )

    async def list_transfers(
        self, workspace_id: int, limit: int = DEFAULT_LIMIT, offset: int = 0
    ) -> tuple[Sequence[dict[str, Any]], int]:
        transfers, total = await self.transfer_repository.list_workspace_transfers(
            workspace_id, limit, offset
        )
        account_ids = [
            *[transfer.from_account_id for transfer in transfers],
            *[transfer.to_account_id for transfer in transfers],
        ]
        accounts = await self.account_repository.list_by_ids(workspace_id, account_ids)
        account_by_id = {account.id: account for account in accounts}

        items = [
            self._serialize_transfer(
                transfer,
                account_by_id.get(transfer.from_account_id),
                account_by_id.get(transfer.to_account_id),
            )
            for transfer in transfers
        ]
        return items, total

    async def find_transfers(
        self,
        workspace_id: int,
        *,
        from_date: datetime | None = None,
        to_date: datetime | None = None,
        account_id: int | None = None,
        amount: Decimal | None = None,
        search: str | None = None,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
    ) -> tuple[Sequence[dict[str, Any]], int]:
        transfers, total = await self.transfer_repository.find_transfers(
            workspace_id,
            from_date=from_date,
            to_date=to_date,
            account_id=account_id,
            amount=amount,
            search=search,
            limit=limit,
            offset=offset,
        )
        account_ids = [
            *[transfer.from_account_id for transfer in transfers],
            *[transfer.to_account_id for transfer in transfers],
        ]
        accounts = await self.account_repository.list_by_ids(workspace_id, account_ids)
        account_by_id = {account.id: account for account in accounts}

        items = [
            self._serialize_transfer(
                transfer,
                account_by_id.get(transfer.from_account_id),
                account_by_id.get(transfer.to_account_id),
            )
            for transfer in transfers
        ]
        return items, total

    async def get_transfer(self, workspace_id: int, public_id: uuid.UUID) -> dict[str, Any]:
        transfer = await self.transfer_repository.get_by_public_id(workspace_id, public_id)
        if not transfer:
            raise NotFoundError(detail=f"Transfer with id {public_id} not found in this workspace")
        from_account = await self.account_repository.get_by_id(
            workspace_id, transfer.from_account_id
        )
        to_account = await self.account_repository.get_by_id(workspace_id, transfer.to_account_id)
        return self._serialize_transfer(transfer, from_account, to_account)

    async def create_transfer(
        self,
        workspace_id: int,
        actor_id: int,
        transfer_in: CapitalTransferCreate,
        audit_logger: AuditLogger | None = None,
        *,
        source_type: str = "manual",
        source_ref: str | None = None,
    ) -> dict[str, Any]:
        from_account = await self.account_repository.get_by_public_id(
            workspace_id, transfer_in.from_account_id
        )
        if not from_account:
            raise ValidationError(detail="from_account_id is invalid for this workspace")
        to_account = await self.account_repository.get_by_public_id(
            workspace_id, transfer_in.to_account_id
        )
        if not to_account:
            raise ValidationError(detail="to_account_id is invalid for this workspace")
        if from_account.id == to_account.id:
            raise ValidationError(detail="Source and destination accounts must be different")

        # Idempotency check: a repeated operation reference may return the
        # original transfer, but it must never silently accept a changed payload.
        if source_ref:
            existing = await self.transfer_repository.get_by_source_ref(
                workspace_id, source_type, source_ref
            )
            if existing is not None:
                same_payload = (
                    existing.from_account_id == from_account.id
                    and existing.to_account_id == to_account.id
                    and existing.from_module == transfer_in.from_module
                    and existing.to_module == transfer_in.to_module
                    and existing.from_currency_code == transfer_in.from_currency_code
                    and existing.to_currency_code == transfer_in.to_currency_code
                    and existing.gross_amount == transfer_in.gross_amount
                    and existing.fx_rate_used == transfer_in.fx_rate_used
                    and existing.fx_fee_amount == transfer_in.fx_fee_amount
                    and existing.platform_fee_amount == transfer_in.platform_fee_amount
                    and existing.tax_amount == transfer_in.tax_amount
                    and existing.net_amount_received == transfer_in.net_amount_received
                    and existing.notes == transfer_in.notes
                )
                if same_payload:
                    from_acc = await self.account_repository.get_by_id(
                        workspace_id, existing.from_account_id
                    )
                    to_acc = await self.account_repository.get_by_id(
                        workspace_id, existing.to_account_id
                    )
                    return self._serialize_transfer(existing, from_acc, to_acc)
                raise ConflictError(
                    detail=(
                        f"source_ref '{source_ref}' is already used for a different "
                        "transfer payload"
                    )
                )

        await self.currency_repository.ensure_workspace_defaults(workspace_id)
        for code in [transfer_in.from_currency_code, transfer_in.to_currency_code]:
            currency = await self.currency_repository.get_by_code(code)
            if not currency or not currency.is_active:
                raise ValidationError(detail=f"Unsupported currency code '{code}'")
            enabled = await self.currency_repository.is_enabled_for_workspace(workspace_id, code)
            if not enabled:
                raise ValidationError(detail=f"Currency '{code}' is not enabled for this workspace")

        # One account, one currency (spec-050): each side's currency must match
        # that account's default_currency_code, independently.
        if transfer_in.from_currency_code != from_account.default_currency_code.upper():
            raise ValidationError(
                detail=(
                    f"Currency '{transfer_in.from_currency_code}' does not match account "
                    f"'{from_account.name}' ({from_account.default_currency_code})"
                )
            )
        if transfer_in.to_currency_code != to_account.default_currency_code.upper():
            raise ValidationError(
                detail=(
                    f"Currency '{transfer_in.to_currency_code}' does not match account "
                    f"'{to_account.name}' ({to_account.default_currency_code})"
                )
            )

        # Validate arithmetic consistency with Decimal precision before persistence.
        self._validate_transfer_amounts(
            from_currency_code=transfer_in.from_currency_code,
            to_currency_code=transfer_in.to_currency_code,
            gross_amount=transfer_in.gross_amount,
            fx_rate_used=transfer_in.fx_rate_used,
            fx_fee_amount=transfer_in.fx_fee_amount,
            platform_fee_amount=transfer_in.platform_fee_amount,
            tax_amount=transfer_in.tax_amount,
            net_amount_received=transfer_in.net_amount_received,
        )

        transfer = CapitalTransfer(
            workspace_id=workspace_id,
            actor_id=actor_id,
            from_module=transfer_in.from_module,
            to_module=transfer_in.to_module,
            from_account_id=from_account.id,  # type: ignore[arg-type]
            to_account_id=to_account.id,  # type: ignore[arg-type]
            from_currency_code=transfer_in.from_currency_code,
            to_currency_code=transfer_in.to_currency_code,
            gross_amount=transfer_in.gross_amount,
            fx_rate_used=transfer_in.fx_rate_used,
            fx_fee_amount=transfer_in.fx_fee_amount,
            platform_fee_amount=transfer_in.platform_fee_amount,
            tax_amount=transfer_in.tax_amount,
            net_amount_received=transfer_in.net_amount_received,
            occurred_at=transfer_in.occurred_at,
            notes=transfer_in.notes,
            source_type=source_type,
            source_ref=source_ref,
        )
        transfer = await self.transfer_repository.create(transfer)

        if audit_logger:
            from_module = (
                transfer.from_module.value
                if hasattr(transfer.from_module, "value")
                else str(transfer.from_module)
            )
            to_module = (
                transfer.to_module.value
                if hasattr(transfer.to_module, "value")
                else str(transfer.to_module)
            )
            after_snap = {
                "public_id": str(transfer.public_id),
                "from_module": from_module,
                "to_module": to_module,
                "from_account_id": str(from_account.public_id),
                "to_account_id": str(to_account.public_id),
                "from_currency_code": transfer.from_currency_code,
                "to_currency_code": transfer.to_currency_code,
                "gross_amount": str(transfer.gross_amount),
                "fx_rate_used": str(transfer.fx_rate_used)
                if transfer.fx_rate_used is not None
                else None,
                "fx_fee_amount": str(transfer.fx_fee_amount),
                "platform_fee_amount": str(transfer.platform_fee_amount),
                "tax_amount": str(transfer.tax_amount),
                "net_amount_received": str(transfer.net_amount_received),
                "occurred_at": transfer.occurred_at.isoformat(),
                "notes": transfer.notes,
            }
            await audit_logger.log(
                workspace_id=workspace_id,
                actor_id=actor_id,
                action="create",
                module="finance",
                entity_type="capital_transfer",
                entity_id=transfer.id,  # type: ignore[arg-type]
                details={
                    "entity_public_id": str(transfer.public_id),
                    "before": None,
                    "after": after_snap,
                    "changed_fields": list(after_snap.keys()),
                },
            )

        return self._serialize_transfer(transfer, from_account, to_account)

    async def delete_transfer(
        self,
        workspace_id: int,
        public_id: uuid.UUID,
        actor_id: int | None = None,
        audit_logger: AuditLogger | None = None,
    ) -> None:
        transfer = await self.transfer_repository.get_by_public_id(workspace_id, public_id)
        if not transfer:
            raise NotFoundError(detail=f"Transfer with id {public_id} not found in this workspace")

        from_account = await self.account_repository.get_by_id(
            workspace_id, transfer.from_account_id
        )
        to_account = await self.account_repository.get_by_id(workspace_id, transfer.to_account_id)
        before_snap = self._serialize_transfer(transfer, from_account, to_account)

        # Clear any statement match before deleting the row it references
        # (spec-078 INV-1: matching is metadata, never mutation — this only
        # nulls the reference on statement_lines).
        if transfer.id is not None:
            await StatementService(self.transfer_repository.session).break_matches_for_transfer(
                workspace_id, transfer.id
            )

        if audit_logger:
            await audit_logger.log(
                workspace_id=workspace_id,
                actor_id=actor_id,
                action="delete",
                module="finance",
                entity_type="capital_transfer",
                entity_id=transfer.id,
                details={
                    "entity_public_id": str(transfer.public_id),
                    "before": before_snap,
                    "after": None,
                    "changed_fields": list(before_snap.keys()),
                },
            )

        await self.transfer_repository.delete(transfer)

    async def update_transfer(
        self,
        workspace_id: int,
        actor_id: int,
        public_id: uuid.UUID,
        transfer_in: CapitalTransferUpdate,
        audit_logger: AuditLogger | None = None,
    ) -> dict[str, Any]:
        transfer = await self.transfer_repository.get_by_public_id(workspace_id, public_id)
        if not transfer:
            raise NotFoundError(detail=f"Transfer with id {public_id} not found in this workspace")

        from_account_orig = await self.account_repository.get_by_id(
            workspace_id, transfer.from_account_id
        )
        to_account_orig = await self.account_repository.get_by_id(
            workspace_id, transfer.to_account_id
        )
        before_snap = self._serialize_transfer(transfer, from_account_orig, to_account_orig)

        # Resolve accounts (use provided or fall back to existing)
        if transfer_in.from_account_id is not None:
            from_account = await self.account_repository.get_by_public_id(
                workspace_id, transfer_in.from_account_id
            )
            if not from_account:
                raise ValidationError(detail="from_account_id is invalid for this workspace")
        else:
            from_account = await self.account_repository.get_by_id(
                workspace_id, transfer.from_account_id
            )

        if transfer_in.to_account_id is not None:
            to_account = await self.account_repository.get_by_public_id(
                workspace_id, transfer_in.to_account_id
            )
            if not to_account:
                raise ValidationError(detail="to_account_id is invalid for this workspace")
        else:
            to_account = await self.account_repository.get_by_id(
                workspace_id, transfer.to_account_id
            )

        new_to_currency = transfer_in.to_currency_code or transfer.to_currency_code
        new_from_currency = transfer_in.from_currency_code or transfer.from_currency_code
        new_net = transfer_in.net_amount_received
        old_net = transfer.net_amount_received
        new_gross = transfer_in.gross_amount
        old_gross = transfer.gross_amount
        old_occurred_at = transfer.occurred_at

        # One account, one currency (spec-050). Only enforced when the
        # account or currency for that side is actually being touched, so
        # patching an unrelated field (e.g. notes, net_amount_received) on a
        # pre-existing mismatched transfer never fails on this check --
        # this keeps fix_transfer_currency_mislabels.py-style corrections
        # (which set from_currency_code to the real account currency)
        # compatible, since that's exactly what this validation requires.
        if (
            (transfer_in.from_account_id is not None or transfer_in.from_currency_code is not None)
            and from_account is not None
            and new_from_currency != from_account.default_currency_code.upper()
        ):
            raise ValidationError(
                detail=(
                    f"Currency '{new_from_currency}' does not match account "
                    f"'{from_account.name}' ({from_account.default_currency_code})"
                )
            )
        if (
            (transfer_in.to_account_id is not None or transfer_in.to_currency_code is not None)
            and to_account is not None
            and new_to_currency != to_account.default_currency_code.upper()
        ):
            raise ValidationError(
                detail=(
                    f"Currency '{new_to_currency}' does not match account "
                    f"'{to_account.name}' ({to_account.default_currency_code})"
                )
            )

        to_balance_affecting = (
            (
                transfer_in.to_account_id is not None
                and to_account is not None
                and to_account.id != transfer.to_account_id
            )
            or (
                transfer_in.to_currency_code is not None
                and transfer_in.to_currency_code != transfer.to_currency_code
            )
            or (new_net is not None and new_net != old_net)
        )
        from_balance_affecting = (
            (
                transfer_in.from_account_id is not None
                and from_account is not None
                and from_account.id != transfer.from_account_id
            )
            or (
                transfer_in.from_currency_code is not None
                and transfer_in.from_currency_code != transfer.from_currency_code
            )
            or (new_gross is not None and new_gross != old_gross)
        )
        statement_match_breaking = (
            to_balance_affecting
            or from_balance_affecting
            or (transfer_in.occurred_at is not None and transfer_in.occurred_at != old_occurred_at)
        )

        # Calculate proposed values for validation before mutating ORM object
        proposed_from_currency = (
            transfer_in.from_currency_code
            if transfer_in.from_currency_code is not None
            else transfer.from_currency_code
        )
        proposed_to_currency = (
            transfer_in.to_currency_code
            if transfer_in.to_currency_code is not None
            else transfer.to_currency_code
        )
        proposed_gross = (
            transfer_in.gross_amount
            if transfer_in.gross_amount is not None
            else transfer.gross_amount
        )
        proposed_fx_rate = (
            transfer_in.fx_rate_used
            if transfer_in.fx_rate_used is not None
            else transfer.fx_rate_used
        )
        proposed_fx_fee = (
            transfer_in.fx_fee_amount
            if transfer_in.fx_fee_amount is not None
            else transfer.fx_fee_amount
        )
        proposed_platform_fee = (
            transfer_in.platform_fee_amount
            if transfer_in.platform_fee_amount is not None
            else transfer.platform_fee_amount
        )
        proposed_tax = (
            transfer_in.tax_amount if transfer_in.tax_amount is not None else transfer.tax_amount
        )
        proposed_net = (
            transfer_in.net_amount_received
            if transfer_in.net_amount_received is not None
            else transfer.net_amount_received
        )

        # Arithmetic consistency check (validate BEFORE mutating ORM state)
        self._validate_transfer_amounts(
            from_currency_code=proposed_from_currency,
            to_currency_code=proposed_to_currency,
            gross_amount=proposed_gross,
            fx_rate_used=proposed_fx_rate,
            fx_fee_amount=proposed_fx_fee,
            platform_fee_amount=proposed_platform_fee,
            tax_amount=proposed_tax,
            net_amount_received=proposed_net,
        )

        # Apply field updates to transfer record
        if from_account:
            transfer.from_account_id = from_account.id  # type: ignore[assignment]
        if to_account:
            transfer.to_account_id = to_account.id  # type: ignore[assignment]
        if transfer_in.from_currency_code is not None:
            transfer.from_currency_code = transfer_in.from_currency_code
        if transfer_in.to_currency_code is not None:
            transfer.to_currency_code = transfer_in.to_currency_code
        if transfer_in.gross_amount is not None:
            transfer.gross_amount = transfer_in.gross_amount
        if transfer_in.fx_rate_used is not None:
            transfer.fx_rate_used = transfer_in.fx_rate_used
        if transfer_in.fx_fee_amount is not None:
            transfer.fx_fee_amount = transfer_in.fx_fee_amount
        if transfer_in.platform_fee_amount is not None:
            transfer.platform_fee_amount = transfer_in.platform_fee_amount
        if transfer_in.tax_amount is not None:
            transfer.tax_amount = transfer_in.tax_amount
        if transfer_in.net_amount_received is not None:
            transfer.net_amount_received = transfer_in.net_amount_received
        if transfer_in.occurred_at is not None:
            transfer.occurred_at = transfer_in.occurred_at
        if transfer_in.notes is not None:
            transfer.notes = transfer_in.notes

        transfer = await self.transfer_repository.save(transfer)

        if statement_match_breaking and transfer.id is not None:
            await StatementService(self.transfer_repository.session).break_matches_for_transfer(
                workspace_id, transfer.id
            )

        # spec-122: brokerage cash is derived directly from opening_balance + events,
        # so transfers no longer write or update investing_cash_balances rows.
        after_snap = self._serialize_transfer(transfer, from_account, to_account)
        if audit_logger:
            changed = [k for k, v in after_snap.items() if before_snap.get(k) != v]
            await audit_logger.log(
                workspace_id=workspace_id,
                actor_id=actor_id,
                action="update",
                module="finance",
                entity_type="capital_transfer",
                entity_id=transfer.id,
                details={
                    "entity_public_id": str(transfer.public_id),
                    "before": before_snap,
                    "after": after_snap,
                    "changed_fields": changed,
                },
            )

        return after_snap
