import uuid
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select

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
from app.investing.models import CashBalance as InvestingCashBalance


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

        # Auto-update brokerage cash balance when transferring TO investing
        if transfer_in.to_module == "investing" and self.cash_balance_repository is not None:
            latest_cash = await self.cash_balance_repository.get_latest_for_account_currency(
                workspace_id, to_account.id, transfer_in.to_currency_code
            )
            prev_balance = latest_cash.balance if latest_cash is not None else Decimal("0")
            new_balance = prev_balance + transfer.net_amount_received
            new_cash = InvestingCashBalance(
                workspace_id=workspace_id,
                user_id=actor_id,
                account_id=to_account.id,
                balance=new_balance,
                currency=transfer_in.to_currency_code,
                as_of=transfer.occurred_at,
                trigger_type="transfer",
                trigger_ref=transfer.public_id,
            )
            await self.cash_balance_repository.create(new_cash)

        # Auto-update brokerage cash balance when transferring FROM investing
        # (e.g. Groww -> ICICI). Decrements by gross_amount -- the amount that
        # actually left the source account, in from_currency -- mirroring the
        # to-side branch above. An investing-to-investing transfer runs both
        # branches, producing two snapshots that share trigger_ref=transfer.public_id;
        # delete_transfer/update_transfer disambiguate them by account_id (see
        # get_by_trigger_ref_and_account).
        if transfer_in.from_module == "investing" and self.cash_balance_repository is not None:
            latest_cash = await self.cash_balance_repository.get_latest_for_account_currency(
                workspace_id, from_account.id, transfer_in.from_currency_code
            )
            prev_balance = latest_cash.balance if latest_cash is not None else Decimal("0")
            new_balance = prev_balance - transfer.gross_amount
            new_cash = InvestingCashBalance(
                workspace_id=workspace_id,
                user_id=actor_id,
                account_id=from_account.id,
                balance=new_balance,
                currency=transfer_in.from_currency_code,
                as_of=transfer.occurred_at,
                trigger_type="transfer",
                trigger_ref=transfer.public_id,
            )
            await self.cash_balance_repository.create(new_cash)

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

    async def _check_no_newer_snapshot(
        self,
        workspace_id: int,
        linked: "InvestingCashBalance | None",
    ) -> None:
        """Raise ConflictError if any snapshot on the same (account, currency)
        was created after the transfer's own snapshot, whatever its trigger
        (order, dividend, another transfer, manual).

        Snapshots are an append-only chain of absolute balances (each = previous
        + delta), so deleting or editing a mid-chain row leaves every later row
        -- and the displayed brokerage cash -- unchanged. The transfer would
        change while the cash silently did not.
        No-op when linked is None (that side of the transfer isn't
        snapshot-managed -- its module wasn't "investing" at creation time, or
        the transfer predates this snapshot behavior).
        """
        if linked is None:
            return
        # Newer snapshots on this account/currency, oldest-first. Deliberately
        # not filtered by trigger_ref: order/dividend snapshots carry their own
        # ids there, and filtering on the transfer's id matches nothing.
        stmt = (
            select(InvestingCashBalance)
            .where(
                InvestingCashBalance.workspace_id == workspace_id,
                InvestingCashBalance.account_id == linked.account_id,
                InvestingCashBalance.currency == linked.currency,
                InvestingCashBalance.created_at > linked.created_at,
            )
            .order_by(InvestingCashBalance.created_at.asc())
        )
        result = await self.cash_balance_repository.session.execute(stmt)
        newer = result.scalars().all()
        if not newer:
            return
        account = await self.account_repository.get_by_id(workspace_id, linked.account_id)
        account_name = account.name if account else str(linked.account_id)
        raise ConflictError(
            detail=(
                f"{account_name} ({linked.currency}) has {len(newer)} "
                f"newer balance snapshot(s) created after this transfer. "
                f"Delete those order imports first, then delete these "
                f"(oldest first): "
                + ", ".join([
                    f"{s.public_id} (created: {s.created_at.strftime('%Y-%m-%d')})"
                    + (f" via batch {s.source_import_id}" if s.source_import_id else "")
                    for s in newer
                ])
                + ". Then retry."
            )
        )

    async def _check_no_newer_snapshot_for_account(
        self,
        workspace_id: int,
        transfer: "CapitalTransfer",
        account_id: int,
        currency: str,
    ) -> None:
        """Raise ConflictError if the target account/currency a transfer is
        being moved onto already has a snapshot created after this transfer.
        Inserting a new snapshot for this transfer into that chain would land
        it out of order, making later snapshots on that account arithmetically
        stale. Unlike `_check_no_newer_snapshot` (which checks the account the
        transfer's *existing* linked snapshot lives on), this checks the
        *new* account/currency the transfer is moving to."""
        newer_count = await self.cash_balance_repository.count_newer_than(
            workspace_id, account_id, currency, transfer.created_at
        )
        if newer_count > 0:
            account = await self.account_repository.get_by_id(workspace_id, account_id)
            account_name = account.name if account else str(account_id)
            raise ConflictError(
                detail=(
                    f"{account_name} ({currency}) has {newer_count} "
                    f"newer balance snapshot(s) than this transfer. "
                    f"Delete those order imports first, then retry."
                )
            )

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

        to_linked = None
        from_linked = None
        if self.cash_balance_repository is not None:
            to_linked = await self.cash_balance_repository.get_by_trigger_ref_and_account(
                workspace_id, transfer.public_id, transfer.to_account_id
            )
            from_linked = await self.cash_balance_repository.get_by_trigger_ref_and_account(
                workspace_id, transfer.public_id, transfer.from_account_id
            )
            # Check both sides before deleting either, so a conflict on one
            # side doesn't leave the other side's snapshot already deleted.
            await self._check_no_newer_snapshot(workspace_id, to_linked)
            await self._check_no_newer_snapshot(workspace_id, from_linked)

            if to_linked is not None:
                await self.cash_balance_repository.delete(to_linked)
            if from_linked is not None:
                await self.cash_balance_repository.delete(from_linked)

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

        # Safety check: block if newer snapshots exist on either side's
        # existing account/currency, OR on the target account/currency when
        # the transfer is being moved to a different one. Both sides are
        # resolved+checked before any field update, so a conflict on one side
        # never leaves the other side already mutated.
        to_linked = None
        from_linked = None
        if self.cash_balance_repository is not None:
            if to_balance_affecting:
                to_linked = await self.cash_balance_repository.get_by_trigger_ref_and_account(
                    workspace_id, transfer.public_id, transfer.to_account_id
                )
                await self._check_no_newer_snapshot(workspace_id, to_linked)
                if to_linked is not None and to_account is not None:
                    to_account_changed = to_account.id != to_linked.account_id
                    to_currency_changed = new_to_currency != to_linked.currency
                    if to_account_changed or to_currency_changed:
                        await self._check_no_newer_snapshot_for_account(
                            workspace_id,
                            transfer,
                            to_account.id,
                            new_to_currency,  # type: ignore[arg-type]
                        )
            if from_balance_affecting:
                from_linked = await self.cash_balance_repository.get_by_trigger_ref_and_account(
                    workspace_id, transfer.public_id, transfer.from_account_id
                )
                await self._check_no_newer_snapshot(workspace_id, from_linked)
                if from_linked is not None and from_account is not None:
                    from_account_changed = from_account.id != from_linked.account_id
                    from_currency_changed = new_from_currency != from_linked.currency
                    if from_account_changed or from_currency_changed:
                        await self._check_no_newer_snapshot_for_account(
                            workspace_id,
                            transfer,
                            from_account.id,
                            new_from_currency,  # type: ignore[arg-type]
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

        # Rebuild cash balance snapshot(s) if balance-affecting fields changed.
        # to_linked/from_linked were already resolved above (pre-update, keyed
        # by the OLD account ids) -- reused here rather than re-fetched, since
        # transfer.to_account_id/from_account_id now refer to the NEW account
        # after the field updates above.
        if self.cash_balance_repository is not None:
            if to_balance_affecting:
                account_changed = (
                    transfer_in.to_account_id is not None
                    and to_account is not None
                    and to_linked is not None
                    and to_account.id != to_linked.account_id
                )
                currency_changed = (
                    transfer_in.to_currency_code is not None
                    and to_linked is not None
                    and transfer_in.to_currency_code != to_linked.currency
                )

                if to_linked is not None and (account_changed or currency_changed):
                    # Delete old snapshot; create fresh one on the new account/currency
                    await self.cash_balance_repository.delete(to_linked)
                    prev = await self.cash_balance_repository.get_latest_for_account_currency(
                        workspace_id,
                        to_account.id,  # type: ignore[union-attr]
                        new_to_currency,
                    )
                    prev_balance = prev.balance if prev is not None else Decimal("0")
                    new_cash = InvestingCashBalance(
                        workspace_id=workspace_id,
                        user_id=actor_id,
                        account_id=to_account.id,  # type: ignore[union-attr]
                        balance=prev_balance + transfer.net_amount_received,
                        currency=new_to_currency,
                        as_of=transfer.occurred_at,
                        trigger_type="transfer",
                        trigger_ref=transfer.public_id,
                    )
                    await self.cash_balance_repository.create(new_cash)
                elif to_linked is not None and new_net is not None:
                    # In-place update: adjust by the delta
                    to_linked.balance = to_linked.balance - old_net + new_net
                    await self.cash_balance_repository.save(to_linked)

            if from_balance_affecting:
                account_changed = (
                    transfer_in.from_account_id is not None
                    and from_account is not None
                    and from_linked is not None
                    and from_account.id != from_linked.account_id
                )
                currency_changed = (
                    transfer_in.from_currency_code is not None
                    and from_linked is not None
                    and transfer_in.from_currency_code != from_linked.currency
                )

                if from_linked is not None and (account_changed or currency_changed):
                    # Delete old snapshot; create fresh one on the new account/currency
                    await self.cash_balance_repository.delete(from_linked)
                    prev = await self.cash_balance_repository.get_latest_for_account_currency(
                        workspace_id,
                        from_account.id,  # type: ignore[union-attr]
                        new_from_currency,
                    )
                    prev_balance = prev.balance if prev is not None else Decimal("0")
                    new_cash = InvestingCashBalance(
                        workspace_id=workspace_id,
                        user_id=actor_id,
                        account_id=from_account.id,  # type: ignore[union-attr]
                        balance=prev_balance - transfer.gross_amount,
                        currency=new_from_currency,
                        as_of=transfer.occurred_at,
                        trigger_type="transfer",
                        trigger_ref=transfer.public_id,
                    )
                    await self.cash_balance_repository.create(new_cash)
                elif from_linked is not None and new_gross is not None:
                    # In-place update: adjust by the delta. Note the sign is
                    # opposite the to-side (which ADDS net, so its delta is
                    # "- old + new"): the from-side snapshot was built as
                    # prev_balance - old_gross, so restoring prev_balance and
                    # re-subtracting new_gross is "+ old_gross - new_gross".
                    from_linked.balance = from_linked.balance + old_gross - new_gross
                    await self.cash_balance_repository.save(from_linked)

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
