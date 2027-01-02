import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.imports.models import ImportBatch

from app.core.audit import AuditLogger, snapshot_columns
from app.core.exceptions import ConflictError, NotFoundError, ValidationError
from app.core.pagination import DEFAULT_LIMIT
from app.finance.models import Account
from app.finance.repository import (
    AccountRepository,
    CurrencyRepository,
)
from app.imports.repository import ImportRepository
from app.investing.models import (
    CashBalance,
    Company,
    Holding,
    Instrument,
    InstrumentType,
)
from app.investing.repository import (
    CashBalanceRepository,
    CompanyRepository,
    HoldingComplianceRepository,
    HoldingPriceRepository,
    HoldingRepository,
    InstrumentRepository,
    InvestingOrderRepository,
    PortfolioSnapshotRepository,
)
from app.investing.response_helpers import populate_valuation_fields
from app.investing.schemas import (
    CashBalanceCreate,
    CashBalanceUpdate,
    HoldingResponse,
    HoldingUpdate,
)
from app.investing.theme_repository import HoldingThemeTagRepository
from app.spending.response_helpers import source_metadata_response

MONEY_QUANT = Decimal("0.01")


_HOLDING_AUDIT_FIELDS = (
    "symbol",
    "account_id",
    "quantity",
    "avg_cost",
    "currency",
)

_CASH_BALANCE_AUDIT_FIELDS = (
    "account_id",
    "balance",
    "currency",
    "as_of",
)


def _snapshot_holding(holding: Holding) -> dict:
    data = snapshot_columns(holding, _HOLDING_AUDIT_FIELDS)
    # Convert Decimal fields for JSON serialization
    if data.get("quantity") is not None:
        data["quantity"] = str(data["quantity"])
    if data.get("avg_cost") is not None:
        data["avg_cost"] = str(data["avg_cost"])
    return data


def _snapshot_cash_balance(cash: CashBalance) -> dict:
    data = snapshot_columns(cash, _CASH_BALANCE_AUDIT_FIELDS)
    # Convert Decimal and datetime fields for JSON serialization
    if data.get("balance") is not None:
        data["balance"] = str(data["balance"])
    if data.get("as_of") is not None:
        data["as_of"] = (
            data["as_of"].isoformat() if hasattr(data["as_of"], "isoformat") else str(data["as_of"])
        )
    return data


class HoldingService:
    def __init__(
        self,
        repository: HoldingRepository,
        instrument_repo: InstrumentRepository | None = None,
        company_repo: CompanyRepository | None = None,
        account_repo: AccountRepository | None = None,
        currency_repo: CurrencyRepository | None = None,
        holding_price_repo: HoldingPriceRepository | None = None,
        order_repo: InvestingOrderRepository | None = None,
    ):
        self.repository = repository
        self.instrument_repo = instrument_repo
        self.company_repo = company_repo
        self.account_repo = account_repo
        self.currency_repo = currency_repo
        self.holding_price_repo = holding_price_repo
        self.order_repo = order_repo

    async def _resolve_or_create_instrument(
        self,
        workspace_id: int,
        symbol: str,
        instrument_type: InstrumentType,
        *,
        allow_type_change: bool = False,
    ) -> Instrument | None:
        if self.instrument_repo is None:
            return None
        # get_by_symbol already checks workspace override first, then global
        instrument = await self.instrument_repo.get_by_symbol(workspace_id, symbol)
        if instrument is not None:
            if allow_type_change and instrument.instrument_type != instrument_type.value:
                instrument.instrument_type = instrument_type.value
                instrument.updated_at = datetime.now(UTC)
                instrument = await self.instrument_repo.save(instrument)
            return instrument

        target_workspace_id = workspace_id

        company: Company | None = None
        if self.company_repo is not None and instrument_type == InstrumentType.stock:
            company = await self.company_repo.resolve_or_create_company(
                target_workspace_id, name=symbol, ticker=symbol
            )

        instrument = await self.instrument_repo.create(
            Instrument(
                workspace_id=target_workspace_id,
                symbol=symbol,
                name=symbol,
                instrument_type=instrument_type.value,
                company_id=company.id if company else None,
            )
        )
        return instrument

    async def _validate_refs(
        self, workspace_id: int, account_id: uuid.UUID, currency: str
    ) -> Account:
        if self.account_repo is None:
            raise ValidationError(detail="Account repository is not configured")
        account = await self.account_repo.get_by_public_id(workspace_id, account_id)
        if not account or not account.is_active:
            raise ValidationError(
                detail=f"Account with ID {account_id} is not found in this workspace"
            )
        if self.currency_repo is not None:
            code = currency.upper()
            currency_row = await self.currency_repo.get_by_code(code)
            if not currency_row or not currency_row.is_active:
                raise ValidationError(detail=f"Unsupported currency code '{code}'")
            await self.currency_repo.ensure_workspace_defaults(workspace_id)
            enabled = await self.currency_repo.is_enabled_for_workspace(workspace_id, code)
            if not enabled:
                raise ValidationError(detail=f"Currency '{code}' is not enabled for this workspace")
        return account

    async def _build_account_cache(self, workspace_id: int) -> dict[int, tuple[uuid.UUID, str]]:
        if self.account_repo is None:
            return {}
        accounts = await self.account_repo.list_workspace_account_rows(
            workspace_id, limit=10000, offset=0
        )
        return {a.id: (a.public_id, a.name) for a in accounts if a.id is not None}

    async def _build_instrument_type_cache(
        self, workspace_id: int, holdings: list | tuple
    ) -> dict[int, str]:
        if self.instrument_repo is None:
            return {}
        instrument_ids = [h.instrument_id for h in holdings if h.instrument_id is not None]
        instruments = await self.instrument_repo.get_by_ids(instrument_ids)
        return {
            instrument_id: instrument.instrument_type
            for instrument_id, instrument in instruments.items()
        }

    async def _build_import_batch_cache(
        self, workspace_id: int, holdings: list | tuple
    ) -> dict[int, "ImportBatch"]:
        import_batch_ids = {h.source_import_id for h in holdings if h.source_import_id is not None}
        if not import_batch_ids:
            return {}
        import_repo = ImportRepository(self.repository.session)
        return await import_repo.get_by_ids(workspace_id, import_batch_ids)

    async def list_holdings_with_details(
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
    ) -> tuple[list[HoldingResponse], int]:
        holdings, total = await self.list_holdings(
            workspace_id,
            limit,
            offset,
            quantity_state=quantity_state,
            symbol=symbol,
            account_id=account_id,
            currency=currency,
            instrument_type=instrument_type,
            sort_by=sort_by,
            sort_direction=sort_direction,
        )
        if not holdings:
            return [], total

        account_cache = await self._build_account_cache(workspace_id)
        import_cache = await self._build_import_batch_cache(workspace_id, holdings)
        instrument_type_cache = await self._build_instrument_type_cache(workspace_id, holdings)

        holding_ids = [h.id for h in holdings if h.id is not None]
        theme_rows = await HoldingThemeTagRepository(self.repository.session).list_for_holdings(
            workspace_id, holding_ids
        )
        theme_tags_by_holding: dict[int, list[str]] = {}
        for tag in theme_rows:
            theme_tags_by_holding.setdefault(tag.holding_id, []).append(tag.theme)
        compliance_by_holding = await HoldingComplianceRepository(
            self.repository.session
        ).get_by_holdings(workspace_id, holding_ids)

        today = datetime.now(UTC).date()
        latest_prices = {}
        if self.holding_price_repo is not None:
            latest_prices = await self.holding_price_repo.latest_prices_on_or_before_bulk(
                workspace_id, holding_ids, today
            )

        items = []
        for h in holdings:
            pub_id, name = account_cache.get(h.account_id, (None, "Unknown"))
            data = h.model_dump()
            data["instrument_type"] = (
                instrument_type_cache.get(h.instrument_id, "stock")
                if h.instrument_id is not None
                else "stock"
            )
            data["account_id"] = pub_id
            data["account_name"] = name
            data["source_metadata"] = source_metadata_response(
                h.source_type, h.source_ref, import_cache.get(h.source_import_id)
            )
            data["theme_tags"] = theme_tags_by_holding.get(h.id, []) if h.id is not None else []
            compliance = compliance_by_holding.get(h.id) if h.id is not None else None
            data["halal_verdict"] = compliance.verdict if compliance is not None else None

            price_row = latest_prices.get(h.id) if h.id is not None else None
            unit_price = price_row.unit_price if price_row is not None else None
            if price_row is not None:
                data["price_as_of"] = price_row.price_date
                data["price_source"] = price_row.source
            populate_valuation_fields(data, h.quantity, h.avg_cost, unit_price)

            items.append(HoldingResponse.model_validate(data))
        return items, total

    async def update_holding_with_details(
        self,
        workspace_id: int,
        holding_id: uuid.UUID,
        holding_in: HoldingUpdate,
        actor_id: int | None = None,
        audit_logger: AuditLogger | None = None,
    ) -> HoldingResponse:
        holding = await self.update_holding(
            workspace_id,
            holding_id,
            holding_in,
            actor_id=actor_id,
            audit_logger=audit_logger,
        )
        snapshot_repo = PortfolioSnapshotRepository(self.repository.session)
        await snapshot_repo.delete_for_date(workspace_id, datetime.now(UTC).date())

        account = None
        if self.account_repo is not None:
            account = await self.account_repo.get_by_id(workspace_id, holding.account_id)

        data = holding.model_dump()
        instrument_type_cache = await self._build_instrument_type_cache(workspace_id, [holding])
        data["instrument_type"] = (
            instrument_type_cache.get(holding.instrument_id, "stock")
            if holding.instrument_id is not None
            else "stock"
        )
        data["account_id"] = account.public_id if account else None
        data["account_name"] = account.name if account else "Unknown"
        data["source_metadata"] = source_metadata_response(
            holding.source_type, holding.source_ref, None
        )

        today = datetime.now(UTC).date()
        price_row = None
        if self.holding_price_repo is not None:
            price_row = await self.holding_price_repo.latest_price_on_or_before(
                workspace_id, holding.id, today
            )
        unit_price = price_row.unit_price if price_row is not None else None
        if price_row is not None:
            data["price_as_of"] = price_row.price_date
            data["price_source"] = price_row.source
        populate_valuation_fields(data, holding.quantity, holding.avg_cost, unit_price)

        return HoldingResponse.model_validate(data)

    async def list_holdings(
        self, workspace_id: int, limit: int | None = DEFAULT_LIMIT, offset: int = 0, **filters
    ) -> tuple[Sequence[Holding], int]:
        return await self.repository.get_all(workspace_id, limit, offset, **filters)

    async def get_holding(self, workspace_id: int, public_id: uuid.UUID) -> Holding:
        holding = await self.repository.get_by_public_id(workspace_id, public_id)
        if not holding:
            raise NotFoundError(detail=f"Holding with id {public_id} not found in this workspace")
        return holding

    async def update_holding(
        self,
        workspace_id: int,
        public_id: uuid.UUID,
        holding_in: HoldingUpdate,
        actor_id: int | None = None,
        audit_logger: AuditLogger | None = None,
    ) -> Holding:
        holding = await self.get_holding(workspace_id, public_id)
        before_snap = _snapshot_holding(holding)

        update_data = holding_in.model_dump(exclude_unset=True)
        if not update_data:
            return holding

        requested_type = update_data.pop("instrument_type", None)
        symbol_changed = "symbol" in update_data and update_data["symbol"] != holding.symbol
        type_changed = requested_type is not None

        if holding.source_type == "order" and (
            "quantity" in update_data or "avg_cost" in update_data
        ):
            raise ValidationError(
                detail=(
                    "Quantity and average cost are computed from orders for this holding "
                    "and cannot be edited directly. Edit the underlying orders instead."
                )
            )

        if symbol_changed or type_changed:
            next_symbol = update_data.get("symbol") or holding.symbol
            if symbol_changed:
                duplicate = await self.repository.get_by_unique_key(
                    workspace_id, next_symbol, holding.account_id
                )
                if duplicate is not None and duplicate.id != holding.id:
                    raise ConflictError(
                        detail="A holding already exists for this symbol/account in this workspace"
                    )

                if holding.source_type == "order":
                    if self.order_repo is None:
                        raise ValidationError(
                            detail=(
                                "Order repository is not configured; cannot rename "
                                "order-derived holding."
                            )
                        )
                    await self.order_repo.rename_symbol(
                        workspace_id, holding.account_id, holding.symbol, next_symbol
                    )

            if (
                requested_type is None
                and holding.instrument_id is not None
                and self.instrument_repo
            ):
                current = (await self.instrument_repo.get_by_ids([holding.instrument_id])).get(
                    holding.instrument_id
                )
                requested_type = (
                    InstrumentType(current.instrument_type) if current else InstrumentType.stock
                )
            requested_type = requested_type or InstrumentType.stock
            instrument = await self._resolve_or_create_instrument(
                workspace_id, next_symbol, requested_type, allow_type_change=True
            )
            holding.instrument_id = instrument.id if instrument else None

        if symbol_changed and holding.id is not None and self.holding_price_repo is not None:
            await self.holding_price_repo.delete_for_holding(workspace_id, holding.id)

        next_currency = holding.currency
        if "currency" in update_data and update_data["currency"] is not None:
            next_currency = update_data["currency"]

        # Validate that the associated account is still active and valid
        if self.account_repo is not None:
            account = await self.account_repo.get_by_id(workspace_id, holding.account_id)
            if not account or not account.is_active:
                raise ValidationError(detail="Associated account is inactive or not found")
        if self.currency_repo is not None:
            code = next_currency.upper()
            currency_row = await self.currency_repo.get_by_code(code)
            if not currency_row or not currency_row.is_active:
                raise ValidationError(detail=f"Unsupported currency code '{code}'")
            await self.currency_repo.ensure_workspace_defaults(workspace_id)
            enabled = await self.currency_repo.is_enabled_for_workspace(workspace_id, code)
            if not enabled:
                raise ValidationError(detail=f"Currency '{code}' is not enabled for this workspace")

        for key, value in update_data.items():
            setattr(holding, key, value)
        holding.updated_at = datetime.now(UTC)
        holding = await self.repository.save(holding)

        if audit_logger and actor_id is not None:
            after_snap = _snapshot_holding(holding)
            changed_fields = [k for k in before_snap if before_snap[k] != after_snap[k]]
            await audit_logger.log(
                workspace_id=workspace_id,
                actor_id=actor_id,
                action="update",
                module="investing",
                entity_type="holding",
                entity_id=holding.id,  # type: ignore[arg-type]
                details={
                    "entity_public_id": str(holding.public_id),
                    "before": before_snap,
                    "after": after_snap,
                    "changed_fields": changed_fields,
                },
            )
        return holding

    async def delete_holding(
        self,
        workspace_id: int,
        public_id: uuid.UUID,
        actor_id: int | None = None,
        audit_logger: AuditLogger | None = None,
    ) -> None:
        holding = await self.get_holding(workspace_id, public_id)
        before_snap = _snapshot_holding(holding)
        await self.repository.delete(holding)

        if audit_logger and actor_id is not None:
            await audit_logger.log(
                workspace_id=workspace_id,
                actor_id=actor_id,
                action="delete",
                module="investing",
                entity_type="holding",
                entity_id=holding.id,  # type: ignore[arg-type]
                details={
                    "entity_public_id": str(holding.public_id),
                    "before": before_snap,
                    "after": None,
                    "changed_fields": [],
                },
            )


class CashBalanceService:
    def __init__(
        self,
        repository: CashBalanceRepository,
        account_repo: AccountRepository | None = None,
        currency_repo: CurrencyRepository | None = None,
    ):
        self.repository = repository
        self.account_repo = account_repo
        self.currency_repo = currency_repo

    async def _validate_refs(
        self, workspace_id: int, account_id: uuid.UUID, currency: str
    ) -> Account:
        if self.account_repo is None:
            raise ValidationError(detail="Account repository is not configured")
        account = await self.account_repo.get_by_public_id(workspace_id, account_id)
        if not account or not account.is_active:
            raise ValidationError(
                detail=f"Account with ID {account_id} is not found in this workspace"
            )
        code = currency.upper()
        if self.currency_repo is not None:
            currency_row = await self.currency_repo.get_by_code(code)
            if not currency_row or not currency_row.is_active:
                raise ValidationError(detail=f"Unsupported currency code '{code}'")
            await self.currency_repo.ensure_workspace_defaults(workspace_id)
            enabled = await self.currency_repo.is_enabled_for_workspace(workspace_id, code)
            if not enabled:
                raise ValidationError(detail=f"Currency '{code}' is not enabled for this workspace")
        # One account, one currency (spec-050): a cash balance's currency must match
        # the account's default_currency_code, whatever account type it is (this
        # also covers reconciliation snapshots on bank/wallet accounts).
        if code != account.default_currency_code.upper():
            raise ValidationError(
                detail=(
                    f"Currency '{code}' does not match account '{account.name}' "
                    f"({account.default_currency_code})"
                )
            )
        return account

    async def list_cash_balances(
        self,
        workspace_id: int,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
        account_id: int | None = None,
    ) -> tuple[Sequence[CashBalance], int]:
        return await self.repository.get_all(workspace_id, limit, offset, account_id=account_id)

    async def get_cash_balance(self, workspace_id: int, public_id: uuid.UUID) -> CashBalance:
        cash = await self.repository.get_by_public_id(workspace_id, public_id)
        if not cash:
            raise NotFoundError(
                detail=f"Cash balance with id {public_id} not found in this workspace"
            )
        return cash

    async def create_cash_balance(
        self,
        user_id: int,
        workspace_id: int,
        cash_in: CashBalanceCreate,
        audit_logger: AuditLogger | None = None,
    ) -> CashBalance:
        account = await self._validate_refs(workspace_id, cash_in.account_id, cash_in.currency)
        cash = CashBalance(
            workspace_id=workspace_id,
            user_id=user_id,
            account_id=account.id,
            balance=cash_in.balance,
            currency=cash_in.currency,
            as_of=cash_in.as_of,
        )
        cash = await self.repository.create(cash)

        if audit_logger:
            after_snap = _snapshot_cash_balance(cash)
            await audit_logger.log(
                workspace_id=workspace_id,
                actor_id=user_id,
                action="create",
                module="investing",
                entity_type="cash_balance",
                entity_id=cash.id,  # type: ignore[arg-type]
                details={
                    "entity_public_id": str(cash.public_id),
                    "before": None,
                    "after": after_snap,
                    "changed_fields": list(after_snap.keys()),
                },
            )
        return cash

    async def update_cash_balance(
        self,
        workspace_id: int,
        public_id: uuid.UUID,
        cash_in: CashBalanceUpdate,
        actor_id: int | None = None,
        audit_logger: AuditLogger | None = None,
    ) -> CashBalance:
        cash = await self.get_cash_balance(workspace_id, public_id)
        before_snap = _snapshot_cash_balance(cash)

        update_data = cash_in.model_dump(exclude_unset=True)
        if not update_data:
            return cash

        next_currency = cash.currency
        if "currency" in update_data and update_data["currency"] is not None:
            next_currency = update_data["currency"]

        # Validate that the associated account is still active and valid
        account = None
        if self.account_repo is not None:
            account = await self.account_repo.get_by_id(workspace_id, cash.account_id)
            if not account or not account.is_active:
                raise ValidationError(detail="Associated account is inactive or not found")
        if self.currency_repo is not None:
            code = next_currency.upper()
            currency_row = await self.currency_repo.get_by_code(code)
            if not currency_row or not currency_row.is_active:
                raise ValidationError(detail=f"Unsupported currency code '{code}'")
            await self.currency_repo.ensure_workspace_defaults(workspace_id)
            enabled = await self.currency_repo.is_enabled_for_workspace(workspace_id, code)
            if not enabled:
                raise ValidationError(detail=f"Currency '{code}' is not enabled for this workspace")
        # One account, one currency (spec-050). Only enforced when currency is
        # actually being changed, so patching an unrelated field (balance,
        # as_of) on a pre-existing row never fails on this check.
        if (
            "currency" in update_data
            and account is not None
            and next_currency.upper() != account.default_currency_code.upper()
        ):
            raise ValidationError(
                detail=(
                    f"Currency '{next_currency.upper()}' does not match account "
                    f"'{account.name}' ({account.default_currency_code})"
                )
            )

        for key, value in update_data.items():
            setattr(cash, key, value)
        cash.updated_at = datetime.now(UTC)
        cash = await self.repository.save(cash)

        if audit_logger and actor_id is not None:
            after_snap = _snapshot_cash_balance(cash)
            changed_fields = [k for k in before_snap if before_snap[k] != after_snap[k]]
            await audit_logger.log(
                workspace_id=workspace_id,
                actor_id=actor_id,
                action="update",
                module="investing",
                entity_type="cash_balance",
                entity_id=cash.id,  # type: ignore[arg-type]
                details={
                    "entity_public_id": str(cash.public_id),
                    "before": before_snap,
                    "after": after_snap,
                    "changed_fields": changed_fields,
                },
            )
        return cash

    async def delete_cash_balance(
        self,
        workspace_id: int,
        public_id: uuid.UUID,
        actor_id: int | None = None,
        audit_logger: AuditLogger | None = None,
    ) -> None:
        cash = await self.get_cash_balance(workspace_id, public_id)
        before_snap = _snapshot_cash_balance(cash)
        await self.repository.delete(cash)

        if audit_logger and actor_id is not None:
            await audit_logger.log(
                workspace_id=workspace_id,
                actor_id=actor_id,
                action="delete",
                module="investing",
                entity_type="cash_balance",
                entity_id=cash.id,  # type: ignore[arg-type]
                details={
                    "entity_public_id": str(cash.public_id),
                    "before": before_snap,
                    "after": None,
                    "changed_fields": [],
                },
            )
