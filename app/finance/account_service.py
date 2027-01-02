import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal

from app.config import settings
from app.core.audit import AuditLogger
from app.core.exceptions import ConflictError, NotFoundError, ValidationError
from app.core.pagination import DEFAULT_LIMIT
from app.finance.models import (
    Account,
    AccountType,
    Currency,
    CurrencyDisplayPreference,
    WorkspaceFinanceSetting,
)
from app.finance.repository import (
    AccountRepository,
    CurrencyRepository,
    FinanceSettingRepository,
    FxRateRepository,
)
from app.finance.schemas import (
    AccountCreate,
    AccountUpdate,
    FxRateHistoryImportRequest,
    FxRateHistoryImportResult,
    FxRateHistoryRejectedRow,
    FxRateUpsert,
    ReconciliationSummary,
)


class CurrencyService:
    def __init__(self, repository: CurrencyRepository):
        self.repository = repository

    async def list_workspace_currencies(self, workspace_id: int) -> Sequence:
        currencies = await self.repository.list_workspace_enabled(workspace_id)
        if currencies:
            return currencies

        # Bootstrap default workspace currency mappings for new workspaces.
        active = await self.repository.list_active()
        if active:
            await self.repository.add_workspace_currencies(
                workspace_id, [currency.code for currency in active]
            )
            currencies = await self.repository.list_workspace_enabled(workspace_id)
        return currencies

    async def validate_supported_code(self, code: str) -> None:
        currency = await self.repository.get_by_code(code)
        if not currency or not currency.is_active:
            raise ValidationError(detail=f"Unsupported currency code '{code}'")

    async def validate_workspace_enabled(self, workspace_id: int, code: str) -> None:
        await self.validate_supported_code(code)
        await self.repository.ensure_workspace_defaults(workspace_id)
        enabled = await self.repository.is_enabled_for_workspace(workspace_id, code)
        if not enabled:
            raise ValidationError(
                detail=f"Currency '{code.upper()}' is not enabled for this workspace"
            )


class AccountService:
    def __init__(
        self,
        account_repository: AccountRepository,
        currency_repository: CurrencyRepository,
        setting_repository: FinanceSettingRepository | None = None,
    ):
        self.account_repository = account_repository
        self.currency_repository = currency_repository
        self.setting_repository = setting_repository

    async def list_accounts(
        self,
        workspace_id: int,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
    ) -> tuple[Sequence[Account], int]:
        return await self.account_repository.list_workspace_accounts(workspace_id, limit, offset)

    async def list_account_rows(
        self,
        workspace_id: int,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
    ) -> Sequence[Account]:
        """Account rows without the total count.

        For internal callers that discard the total; the paginated router path
        keeps ``list_accounts``. spec-118.
        """
        return await self.account_repository.list_workspace_account_rows(
            workspace_id, limit, offset
        )

    async def get_account(self, workspace_id: int, public_id: uuid.UUID) -> Account:
        account = await self.account_repository.get_by_public_id(workspace_id, public_id)
        if not account:
            raise NotFoundError(detail=f"Account with id {public_id} not found in this workspace")
        return account

    async def create_account(self, workspace_id: int, account_in: AccountCreate) -> Account:
        existing = await self.account_repository.get_by_name(workspace_id, account_in.name)
        if existing:
            raise ConflictError(detail=f"Account named '{account_in.name}' already exists")

        currency = await self.currency_repository.get_by_code(account_in.default_currency_code)
        if not currency or not currency.is_active:
            raise ValidationError(
                detail=f"Unsupported default currency '{account_in.default_currency_code}'"
            )

        account = Account(
            workspace_id=workspace_id,
            name=account_in.name,
            account_type=account_in.account_type,
            default_currency_code=account_in.default_currency_code,
            opening_balance=account_in.opening_balance,
        )
        saved = await self.account_repository.create(account)
        return saved

    async def update_account(
        self,
        workspace_id: int,
        public_id: uuid.UUID,
        account_in: AccountUpdate,
    ) -> Account:
        account = await self.get_account(workspace_id, public_id)
        update_data = account_in.model_dump(exclude_unset=True)
        if not update_data:
            return account

        if "opening_balance" in update_data and update_data["opening_balance"] is None:
            raise ValidationError(detail="opening_balance cannot be null")

        new_name = update_data.get("name")
        if new_name and new_name != account.name:
            existing = await self.account_repository.get_by_name(workspace_id, new_name)
            if existing:
                raise ConflictError(detail=f"Account named '{new_name}' already exists")

        new_currency = update_data.get("default_currency_code")
        if new_currency:
            currency = await self.currency_repository.get_by_code(new_currency)
            if not currency or not currency.is_active:
                raise ValidationError(detail=f"Unsupported default currency '{new_currency}'")

        # market_scope only applies to brokerage accounts (spec-099).
        if (
            "market_scope" in update_data
            and update_data["market_scope"] is not None
            and account.account_type != AccountType.brokerage
        ):
            raise ValidationError(
                detail=(
                    f"Account '{account.name}' is type '{account.account_type}'; "
                    "market_scope only applies to brokerage accounts."
                )
            )

        for key, value in update_data.items():
            setattr(account, key, value)
        account.updated_at = datetime.now(UTC)
        saved = await self.account_repository.save(account)

        # Deactivating the workspace's default spending account clears the
        # default (spec-054) — a paused account can't be a live fallback.
        if update_data.get("is_active") is False and self.setting_repository and saved.id:
            await self.setting_repository.clear_default_spending_account(workspace_id, saved.id)

        return saved

    async def delete_account(
        self,
        workspace_id: int,
        public_id: uuid.UUID,
        actor_id: int | None = None,
        audit_logger: AuditLogger | None = None,
    ) -> None:
        account = await self.get_account(workspace_id, public_id)
        if account.id is None:
            raise ValidationError(detail="Account ID is missing.")
        account_id = account.id
        if await self.account_repository.has_usage(workspace_id, account_id):
            raise ConflictError(
                detail=("Account is in use and cannot be deleted. Mark it inactive instead.")
            )
        before_snap = {
            "public_id": str(account.public_id),
            "name": account.name,
            "account_type": str(account.account_type),
            "default_currency_code": account.default_currency_code,
            "is_active": account.is_active,
        }
        await self.account_repository.delete(account)
        if audit_logger is not None and actor_id is not None:
            await audit_logger.log(
                workspace_id=workspace_id,
                actor_id=actor_id,
                action="delete",
                module="finance",
                entity_type="account",
                entity_id=account_id,
                details={
                    "entity_public_id": str(public_id),
                    "before": before_snap,
                    "after": None,
                    "changed_fields": list(before_snap.keys()),
                },
            )

    async def get_spending_balance(
        self,
        workspace_id: int,
        public_id: uuid.UUID,
    ) -> dict:
        """Return the transfer-inclusive projected balance for an account."""
        account = await self.get_account(workspace_id, public_id)
        if account.id is None:
            raise ValidationError(detail="Account ID is missing.")
        (
            balance,
            tx_count,
            transfer_count,
            first_at,
            last_at,
        ) = await self.account_repository.get_spending_balance(workspace_id, account.id)
        return {
            "account_public_id": account.public_id,
            "account_name": account.name,
            "account_type": account.account_type,
            "currency_code": account.default_currency_code,
            "spending_balance": balance,
            "transaction_count": tx_count,
            "transfer_count": transfer_count,
            "first_transaction_at": first_at,
            "last_transaction_at": last_at,
        }

    async def get_spending_balances_bulk(
        self,
        workspace_id: int,
        accounts: list,
    ) -> list[dict]:
        """Return spending balance data for multiple accounts without per-account DB round-trips."""
        id_to_account = {a.id: a for a in accounts if a.id is not None}
        if not id_to_account:
            return []
        opening_by_account = {
            a.id: Decimal(str(getattr(a, "opening_balance", Decimal("0")) or "0"))
            for a in accounts
            if a.id is not None
        }
        bulk = await self.account_repository.get_spending_balances_bulk(
            workspace_id,
            list(id_to_account.keys()),
            opening_by_account=opening_by_account,
        )
        return [
            {
                "account_public_id": a.public_id,
                "account_name": a.name,
                "account_type": a.account_type,
                "currency_code": a.default_currency_code,
                "spending_balance": bulk[a.id][0],
                "transaction_count": bulk[a.id][1],
                "transfer_count": bulk[a.id][2],
                "first_transaction_at": bulk[a.id][3],
                "last_transaction_at": bulk[a.id][4],
            }
            for a in accounts
            if a.id is not None and a.id in bulk
        ]

    async def get_reconciliation_summary(
        self,
        workspace_id: int,
        public_id: uuid.UUID,
    ) -> ReconciliationSummary:
        """Compare the projected ledger balance against the latest cash snapshot."""
        account = await self.get_account(workspace_id, public_id)
        if account.id is None:
            raise ValidationError(detail="Account ID is missing.")
        (
            projected,
            tx_count,
            transfer_count,
            order_count,
            dividend_count,
            snapshot_balance,
            snapshot_as_of,
        ) = await self.account_repository.get_reconciliation_summary(workspace_id, account.id)
        discrepancy: Decimal | None = None
        if snapshot_balance is not None:
            discrepancy = projected - snapshot_balance
        return ReconciliationSummary(
            account_public_id=account.public_id,
            account_name=account.name,
            currency_code=account.default_currency_code,
            projected_balance=projected,
            snapshot_balance=snapshot_balance,
            snapshot_as_of=snapshot_as_of,
            discrepancy=discrepancy,
            transaction_count=tx_count,
            transfer_count=transfer_count,
            order_count=order_count,
            dividend_count=dividend_count,
        )


class FinanceSettingService:
    def __init__(
        self,
        setting_repository: FinanceSettingRepository,
        currency_repository: CurrencyRepository,
        account_repository: AccountRepository | None = None,
    ):
        self.setting_repository = setting_repository
        self.currency_repository = currency_repository
        self.account_repository = account_repository

    async def get_setting(self, workspace_id: int):
        return await self.setting_repository.get_by_workspace(workspace_id)

    async def resolve_default_account_public_id(
        self, workspace_id: int, row: WorkspaceFinanceSetting | None
    ) -> uuid.UUID | None:
        if row is None or row.default_spending_account_id is None or not self.account_repository:
            return None
        account = await self.account_repository.get_by_id(
            workspace_id, row.default_spending_account_id
        )
        return account.public_id if account else None

    async def _validate_workspace_currency(
        self, workspace_id: int, currency_code: str, *, label: str
    ) -> None:
        currency = await self.currency_repository.get_by_code(currency_code)
        if not currency or not currency.is_active:
            raise ValidationError(detail=f"Unsupported {label} '{currency_code}'")
        await self.currency_repository.ensure_workspace_defaults(workspace_id)
        enabled = await self.currency_repository.is_enabled_for_workspace(
            workspace_id, currency_code
        )
        if not enabled:
            raise ValidationError(
                detail=f"{label.title()} '{currency_code}' is not enabled for this workspace"
            )

    async def update_workspace_settings(self, workspace_id: int, updates: dict):
        existing = await self.setting_repository.get_by_workspace(workspace_id)
        reporting_currency_code = existing.reporting_currency_code if existing else None
        currency_display_preference = (
            existing.currency_display_preference if existing else CurrencyDisplayPreference.symbol
        )
        lookthrough_min_weight_pct = (
            existing.lookthrough_min_weight_pct
            if existing
            else settings.LOOKTHROUGH_MIN_DISPLAY_WEIGHT_PCT
        )
        default_spending_account_id = existing.default_spending_account_id if existing else None
        locale = existing.locale if existing else "en-US"
        decimal_places = existing.decimal_places if existing else 2

        if "reporting_currency_code" in updates:
            reporting_currency_code = updates["reporting_currency_code"]
            if reporting_currency_code is not None:
                await self._validate_workspace_currency(
                    workspace_id,
                    reporting_currency_code,
                    label="reporting currency",
                )

        if "currency_display_preference" in updates:
            currency_display_preference = (
                updates["currency_display_preference"] or CurrencyDisplayPreference.symbol
            )
        if updates.get("lookthrough_min_weight_pct") is not None:
            lookthrough_min_weight_pct = updates["lookthrough_min_weight_pct"]

        if updates.get("locale") is not None:
            locale = updates["locale"]

        if updates.get("decimal_places") is not None:
            decimal_places = updates["decimal_places"]

        if "default_spending_account_id" in updates:
            account_public_id = updates["default_spending_account_id"]
            if account_public_id is None:
                default_spending_account_id = None
            else:
                if self.account_repository is None:
                    raise ValidationError(detail="Account lookup is unavailable")
                account = await self.account_repository.get_by_public_id(
                    workspace_id, account_public_id
                )
                if not account or not account.is_active:
                    raise NotFoundError(
                        detail=f"Account with id {account_public_id} not found in this workspace"
                    )
                if account.account_type == "brokerage":
                    raise ValidationError(
                        detail="The default spending account cannot be a brokerage account"
                    )
                default_spending_account_id = account.id

        return await self.setting_repository.upsert_workspace_settings(
            workspace_id,
            reporting_currency_code=reporting_currency_code,
            currency_display_preference=currency_display_preference,
            lookthrough_min_weight_pct=lookthrough_min_weight_pct,
            default_spending_account_id=default_spending_account_id,
            locale=locale,
            decimal_places=decimal_places,
        )

    async def get_user_settings(self, workspace_id: int, user_id: int) -> dict:
        workspace = await self.setting_repository.get_by_workspace(workspace_id)
        user_setting = await self.setting_repository.get_user_setting(workspace_id, user_id)

        workspace_reporting_currency_code = workspace.reporting_currency_code if workspace else None
        workspace_currency_display_preference = (
            workspace.currency_display_preference if workspace else CurrencyDisplayPreference.symbol
        )
        workspace_locale = workspace.locale if workspace else "en-US"
        workspace_decimal_places = workspace.decimal_places if workspace else 2
        reporting_currency_override_code = (
            user_setting.reporting_currency_override_code if user_setting else None
        )
        currency_display_preference_override = (
            user_setting.currency_display_preference_override if user_setting else None
        )
        locale_override = user_setting.locale_override if user_setting else None
        decimal_places_override = user_setting.decimal_places_override if user_setting else None
        effective_reporting_currency_code = (
            reporting_currency_override_code or workspace_reporting_currency_code
        )
        effective_currency_display_preference = (
            currency_display_preference_override or workspace_currency_display_preference
        )
        effective_locale = locale_override or workspace_locale
        effective_decimal_places = (
            decimal_places_override
            if decimal_places_override is not None
            else workspace_decimal_places
        )

        updated_at = (
            user_setting.updated_at
            if user_setting
            else workspace.updated_at
            if workspace
            else datetime.now(UTC)
        )

        return {
            "reporting_currency_override_code": reporting_currency_override_code,
            "currency_display_preference_override": currency_display_preference_override,
            "workspace_reporting_currency_code": workspace_reporting_currency_code,
            "workspace_currency_display_preference": workspace_currency_display_preference,
            "effective_reporting_currency_code": effective_reporting_currency_code,
            "effective_currency_display_preference": effective_currency_display_preference,
            "locale_override": locale_override,
            "decimal_places_override": decimal_places_override,
            "workspace_locale": workspace_locale,
            "workspace_decimal_places": workspace_decimal_places,
            "effective_locale": effective_locale,
            "effective_decimal_places": effective_decimal_places,
            "updated_at": updated_at,
        }

    async def update_user_settings(self, workspace_id: int, user_id: int, updates: dict):
        existing = await self.setting_repository.get_user_setting(workspace_id, user_id)
        reporting_currency_override_code = (
            existing.reporting_currency_override_code if existing else None
        )
        currency_display_preference_override = (
            existing.currency_display_preference_override if existing else None
        )
        locale_override = existing.locale_override if existing else None
        decimal_places_override = existing.decimal_places_override if existing else None

        if "reporting_currency_override_code" in updates:
            reporting_currency_override_code = updates["reporting_currency_override_code"]
            if reporting_currency_override_code is not None:
                await self._validate_workspace_currency(
                    workspace_id,
                    reporting_currency_override_code,
                    label="override currency",
                )

        if "currency_display_preference_override" in updates:
            currency_display_preference_override = updates["currency_display_preference_override"]

        if "locale_override" in updates:
            locale_override = updates["locale_override"]

        if "decimal_places_override" in updates:
            decimal_places_override = updates["decimal_places_override"]

        await self.setting_repository.upsert_user_settings(
            workspace_id,
            user_id,
            reporting_currency_override_code=reporting_currency_override_code,
            currency_display_preference_override=currency_display_preference_override,
            locale_override=locale_override,
            decimal_places_override=decimal_places_override,
        )
        return await self.get_user_settings(workspace_id, user_id)


class FxRateService:
    """
    Service managing FX rate lookup and updates.

    FX rates are globally scoped system reference data (market data) rather than
    workspace-scoped entities. Mutation capability (via `upsert`) is reserved
    exclusively for background tasks/cron ingestion jobs.
    """

    def __init__(
        self,
        repository: FxRateRepository,
        currency_repository: CurrencyRepository,
    ):
        self.repository = repository
        self.currency_repository = currency_repository
        self._currency_active_cache: dict[str, bool] = {}

    async def _is_active_currency(self, code: str) -> bool:
        if not code:
            return False
        normalized_code = code.upper()
        if normalized_code not in self._currency_active_cache:
            currency: Currency | None = await self.currency_repository.get_by_code(normalized_code)
            self._currency_active_cache[normalized_code] = bool(currency and currency.is_active)
        return self._currency_active_cache[normalized_code]

    async def upsert(self, payload: FxRateUpsert):
        """
        Upsert a globally scoped FX rate.

        This method is system-restricted and should only be invoked by internal scheduled
        jobs/workflows. It enforces validation on active currencies and same-currency constraints.
        """
        for code in {payload.base_currency_code, payload.quote_currency_code}:
            if not await self._is_active_currency(code):
                raise ValidationError(detail=f"Unsupported currency code '{code}'")
        # Same-currency transfers must use a rate of exactly 1.0
        if (
            payload.base_currency_code.upper() == payload.quote_currency_code.upper()
            and payload.rate != Decimal("1.0")
        ):
            raise ValidationError(detail="FX rate for same-currency pair must be 1.0")
        return await self.repository.upsert_rate(
            base_currency_code=payload.base_currency_code,
            quote_currency_code=payload.quote_currency_code,
            rate=payload.rate,
            as_of=payload.as_of,
            fetched_at=payload.fetched_at,
            source=payload.source,
        )

    async def resolve_rate(
        self, base_currency: str, quote_currency: str, as_of: datetime | None = None
    ) -> Decimal | None:
        base = base_currency.upper()
        quote = quote_currency.upper()
        if base == quote:
            return Decimal("1")

        direct = await self.repository.get_latest_rate(base, quote, as_of=as_of)
        if direct:
            return Decimal(str(direct.rate))

        # One-hop triangulation via USD for V1.1 fallback.
        via = "USD"
        if base == via or quote == via:
            return None

        base_to_usd = await self.repository.get_latest_rate(base, via, as_of=as_of)
        usd_to_quote = await self.repository.get_latest_rate(via, quote, as_of=as_of)
        if base_to_usd and usd_to_quote:
            return Decimal(str(base_to_usd.rate)) * Decimal(str(usd_to_quote.rate))
        return None

    async def get_latest_pair(
        self, base_currency: str, quote_currency: str, as_of: datetime | None = None
    ):
        return await self.repository.get_latest_rate(
            base_currency.upper(), quote_currency.upper(), as_of=as_of
        )

    async def resolve_historical_rate(
        self, workspace_id: int, base_currency: str, quote_currency: str, as_of: datetime
    ) -> tuple[Decimal, str] | None:
        """Past-dated resolution: system rate -> user historical rate ->
        None (spec-072 INV-3). Used by past-dated valuation and spec-071's
        cross-currency XIRR aggregate; never used for present-day figures."""
        base = base_currency.upper()
        quote = quote_currency.upper()
        if base == quote:
            return Decimal("1"), "system"
        return await self.repository.get_historical_rate_with_source(
            workspace_id, base, quote, as_of
        )

    async def import_historical_rates(
        self, workspace_id: int, request: FxRateHistoryImportRequest
    ) -> FxRateHistoryImportResult:
        imported = 0
        skipped = 0
        rejected: list[FxRateHistoryRejectedRow] = []
        today = datetime.now(UTC).date()

        for idx, row in enumerate(request.rows):
            try:
                if row.as_of_date > today:
                    rejected.append(
                        FxRateHistoryRejectedRow(row=idx, reason="date must not be in the future")
                    )
                    continue
                for code in (row.base_currency_code, row.quote_currency_code):
                    if not await self._is_active_currency(code):
                        rejected.append(
                            FxRateHistoryRejectedRow(
                                row=idx, reason=f"unsupported currency code '{code}'"
                            )
                        )
                        break
                else:
                    as_of_dt = datetime.combine(row.as_of_date, datetime.min.time(), tzinfo=UTC)
                    existing = await self.repository.get_user_rate_for_date(
                        workspace_id, row.base_currency_code, row.quote_currency_code, as_of_dt
                    )
                    if existing is not None and Decimal(str(existing.rate)) == row.rate:
                        skipped += 1
                        continue
                    await self.repository.upsert_user_rate(
                        workspace_id,
                        row.base_currency_code,
                        row.quote_currency_code,
                        row.rate,
                        as_of_dt,
                        existing=existing,
                    )
                    imported += 1
            except ValidationError as exc:
                rejected.append(FxRateHistoryRejectedRow(row=idx, reason=str(exc.detail)))

        return FxRateHistoryImportResult(imported=imported, skipped=skipped, rejected=rejected)

    async def list_user_rates(self, workspace_id: int, limit: int = 200, offset: int = 0):
        return await self.repository.list_user_rates(workspace_id, limit, offset)

    async def delete_user_rate(self, workspace_id: int, row_id: int) -> None:
        row = await self.repository.get_user_rate_by_id(workspace_id, row_id)
        if row is None:
            raise NotFoundError(detail=f"User-provided FX rate {row_id} not found")
        await self.repository.delete_user_rate(row)
