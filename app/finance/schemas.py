import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.finance.models import AccountType, CurrencyDisplayPreference, TransferModule


class CurrencyResponse(BaseModel):
    code: str
    name: str
    symbol: str | None
    minor_unit: int
    is_active: bool

    model_config = ConfigDict(from_attributes=True)


class AccountCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    account_type: AccountType = AccountType.brokerage
    default_currency_code: str = Field(..., min_length=1, max_length=10)
    opening_balance: Decimal = Field(default=Decimal("0"), max_digits=14, decimal_places=2)
    market_scope: str | None = None

    @field_validator("market_scope")
    @classmethod
    def validate_market_scope(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if value not in {"india", "foreign", "mixed"}:
            raise ValueError("market_scope must be 'india', 'foreign' or 'mixed'")
        return value

    @field_validator("default_currency_code")
    @classmethod
    def normalize_currency(cls, value: str) -> str:
        return value.strip().upper()


class AccountUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    account_type: AccountType | None = None
    default_currency_code: str | None = Field(default=None, min_length=1, max_length=10)
    opening_balance: Decimal | None = Field(default=None, max_digits=14, decimal_places=2)
    is_active: bool | None = None
    market_scope: str | None = None

    @field_validator("market_scope")
    @classmethod
    def validate_market_scope(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if value not in {"india", "foreign", "mixed"}:
            raise ValueError("market_scope must be 'india', 'foreign' or 'mixed'")
        return value

    @field_validator("default_currency_code")
    @classmethod
    def normalize_currency(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value.strip().upper()


class AccountResponse(BaseModel):
    public_id: uuid.UUID
    name: str
    account_type: AccountType
    default_currency_code: str
    opening_balance: Decimal = Decimal("0")
    is_active: bool
    market_scope: str | None = None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


# spec-075: explicit display locales supported in v1. Kept as an allow-list
# (not free-form BCP-47) so the Indian-grouping gate and decimal formatting
# stay deterministic and testable.
SUPPORTED_DISPLAY_LOCALES = {"en-US", "en-IN", "en-GB"}


class WorkspaceFinanceSettingUpdate(BaseModel):
    reporting_currency_code: str | None = Field(default=None, min_length=1, max_length=10)
    currency_display_preference: CurrencyDisplayPreference | None = None
    lookthrough_min_weight_pct: Decimal | None = Field(default=None, ge=0, le=100)
    default_spending_account_id: uuid.UUID | None = Field(default=None)
    locale: str | None = Field(default=None)
    decimal_places: int | None = Field(default=None, ge=0, le=6)

    @field_validator("reporting_currency_code")
    @classmethod
    def normalize_currency(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value.strip().upper()

    @field_validator("locale")
    @classmethod
    def validate_locale(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if value not in SUPPORTED_DISPLAY_LOCALES:
            raise ValueError(f"Unsupported locale '{value}'")
        return value


class WorkspaceFinanceSettingResponse(BaseModel):
    reporting_currency_code: str | None
    currency_display_preference: CurrencyDisplayPreference
    lookthrough_min_weight_pct: Decimal
    default_spending_account_id: uuid.UUID | None = None
    locale: str
    decimal_places: int
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class UserFinanceSettingUpdate(BaseModel):
    reporting_currency_override_code: str | None = Field(default=None, min_length=1, max_length=10)
    currency_display_preference_override: CurrencyDisplayPreference | None = None
    locale_override: str | None = Field(default=None)
    decimal_places_override: int | None = Field(default=None, ge=0, le=6)

    @field_validator("reporting_currency_override_code")
    @classmethod
    def normalize_override_currency(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value.strip().upper()

    @field_validator("locale_override")
    @classmethod
    def validate_locale_override(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if value not in SUPPORTED_DISPLAY_LOCALES:
            raise ValueError(f"Unsupported locale '{value}'")
        return value


class UserFinanceSettingResponse(BaseModel):
    reporting_currency_override_code: str | None
    currency_display_preference_override: CurrencyDisplayPreference | None
    workspace_reporting_currency_code: str | None
    workspace_currency_display_preference: CurrencyDisplayPreference
    effective_reporting_currency_code: str | None
    effective_currency_display_preference: CurrencyDisplayPreference
    locale_override: str | None = None
    decimal_places_override: int | None = None
    workspace_locale: str
    workspace_decimal_places: int
    effective_locale: str
    effective_decimal_places: int
    updated_at: datetime


class FxRateUpsert(BaseModel):
    base_currency_code: str = Field(..., min_length=1, max_length=10)
    quote_currency_code: str = Field(..., min_length=1, max_length=10)
    rate: Decimal = Field(..., gt=0, decimal_places=10)
    as_of: datetime
    fetched_at: datetime
    source: str = Field(..., min_length=1, max_length=64)

    @field_validator("base_currency_code", "quote_currency_code")
    @classmethod
    def normalize_code(cls, value: str) -> str:
        return value.strip().upper()


class FxRateResponse(BaseModel):
    base_currency_code: str
    quote_currency_code: str
    rate: Decimal
    as_of: datetime
    fetched_at: datetime
    source: str

    model_config = ConfigDict(from_attributes=True, json_encoders={Decimal: str})


class CapitalTransferCreate(BaseModel):
    """A capital transfer between two accounts.

    FX convention: ``fx_rate_used`` is the rate in **to-currency per 1
    from-currency**, and the transfer arithmetic is
    ``net_amount_received = gross_amount * fx_rate_used - fees``.

    So a USD -> GBP transfer of 100.00 at ``fx_rate_used=1.25`` delivers
    125.00 GBP gross (1 USD = 1.25 GBP, i.e. 1 GBP = 0.80 USD). A rate
    quoted the other way round (0.8) would be rejected by the arithmetic
    check, which allows a 0.01 tolerance.
    """

    from_module: TransferModule = TransferModule.spending
    to_module: TransferModule = TransferModule.investing
    from_account_id: uuid.UUID
    to_account_id: uuid.UUID
    from_currency_code: str = Field(..., min_length=1, max_length=10)
    to_currency_code: str = Field(..., min_length=1, max_length=10)
    gross_amount: Decimal = Field(..., gt=0, decimal_places=2)
    fx_rate_used: Decimal | None = Field(default=None, gt=0, decimal_places=10)
    fx_fee_amount: Decimal = Field(default=Decimal("0"), ge=0, decimal_places=2)
    platform_fee_amount: Decimal = Field(default=Decimal("0"), ge=0, decimal_places=2)
    tax_amount: Decimal = Field(default=Decimal("0"), ge=0, decimal_places=2)
    net_amount_received: Decimal = Field(..., gt=0, decimal_places=2)
    occurred_at: datetime
    notes: str | None = Field(default=None, max_length=500)

    @field_validator("from_currency_code", "to_currency_code")
    @classmethod
    def normalize_transfer_currency(cls, value: str) -> str:
        return value.strip().upper()


class CapitalTransferUpdate(BaseModel):
    from_account_id: uuid.UUID | None = None
    to_account_id: uuid.UUID | None = None
    from_currency_code: str | None = Field(default=None, min_length=1, max_length=10)
    to_currency_code: str | None = Field(default=None, min_length=1, max_length=10)
    gross_amount: Decimal | None = Field(default=None, gt=0, decimal_places=2)
    fx_rate_used: Decimal | None = Field(default=None, gt=0, decimal_places=10)
    fx_fee_amount: Decimal | None = Field(default=None, ge=0, decimal_places=2)
    platform_fee_amount: Decimal | None = Field(default=None, ge=0, decimal_places=2)
    tax_amount: Decimal | None = Field(default=None, ge=0, decimal_places=2)
    net_amount_received: Decimal | None = Field(default=None, gt=0, decimal_places=2)
    occurred_at: datetime | None = None
    notes: str | None = Field(default=None, max_length=500)

    @field_validator("from_currency_code", "to_currency_code", mode="before")
    @classmethod
    def normalize_currency(cls, value: str | None) -> str | None:
        return value.strip().upper() if isinstance(value, str) else value


class CapitalTransferResponse(BaseModel):
    public_id: uuid.UUID
    from_module: TransferModule
    to_module: TransferModule
    from_account_id: int
    to_account_id: int
    from_account_public_id: uuid.UUID | None = None
    to_account_public_id: uuid.UUID | None = None
    from_account_name: str | None = None
    to_account_name: str | None = None
    from_account_type: AccountType | None = None
    to_account_type: AccountType | None = None
    from_currency_code: str
    to_currency_code: str
    gross_amount: Decimal
    fx_rate_used: Decimal | None
    fx_fee_amount: Decimal
    platform_fee_amount: Decimal
    tax_amount: Decimal
    net_amount_received: Decimal
    occurred_at: datetime
    notes: str | None
    source_type: str = "manual"
    source_ref: str | None = None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True, json_encoders={Decimal: str})


# ---------------------------------------------------------------------------
# Account balance – derived from spending transaction history
# ---------------------------------------------------------------------------


class AccountBalanceResponse(BaseModel):
    """Projected balance for an account, computed from spending transaction history
    plus capital transfer contributions (inflows minus outflows).

    This is the single source of truth for an account's calculated balance.
    It deliberately excludes investing cash balance snapshots, which represent
    real-world ground-truth and are compared via the reconciliation endpoint.
    """

    account_public_id: uuid.UUID
    account_name: str
    account_type: AccountType
    currency_code: str
    spending_balance: Decimal  # (income - expenses) + (transfer_in - transfer_out)
    transaction_count: int
    transfer_count: int
    first_transaction_at: datetime | None
    last_transaction_at: datetime | None

    model_config = ConfigDict(from_attributes=True, json_encoders={Decimal: str})


# ---------------------------------------------------------------------------
# Account reconciliation – compare projected balance vs cash snapshot
# ---------------------------------------------------------------------------


class ReconciliationSummary(BaseModel):
    """Comparison of a spending account's projected ledger balance against the
    latest investing cash balance snapshot for the same account.

    projected_balance = (income transactions - expense transactions)
                        + (transfer inflows - transfer outflows)
                        + (sell order net - buy order net)

    discrepancy = projected_balance - snapshot_balance
      positive → ledger shows more than the snapshot (likely missing expense/transfer)
      negative → snapshot shows more than the ledger (likely missing income/transfer)
      None     → no snapshot exists yet, cannot reconcile
    """

    account_public_id: uuid.UUID
    account_name: str
    currency_code: str
    projected_balance: Decimal
    snapshot_balance: Decimal | None
    snapshot_as_of: datetime | None
    discrepancy: Decimal | None  # projected - snapshot; None when no snapshot
    transaction_count: int
    transfer_count: int
    order_count: int = 0
    dividend_count: int = 0

    model_config = ConfigDict(from_attributes=True, json_encoders={Decimal: str})


# ---------------------------------------------------------------------------
# Net worth — cross-module balance sheet
# ---------------------------------------------------------------------------


class SpendingAccountBalance(BaseModel):
    account_public_id: uuid.UUID
    account_name: str
    account_type: AccountType
    currency_code: str
    balance: Decimal
    balance_in_reporting_currency: Decimal | None = None

    model_config = ConfigDict(from_attributes=True, json_encoders={Decimal: str})


class InvestingAccountBalance(BaseModel):
    account_public_id: uuid.UUID
    account_name: str
    currency_code: str
    balance: Decimal
    balance_in_reporting_currency: Decimal | None = None

    model_config = ConfigDict(from_attributes=True, json_encoders={Decimal: str})


class ExcludedCurrency(BaseModel):
    """spec-091 / #182: a spending currency excluded from spending_total_partial
    because no FX rate to the reporting currency was available."""

    currency_code: str
    total_balance: Decimal

    model_config = ConfigDict(from_attributes=True, json_encoders={Decimal: str})


class NetWorthResponse(BaseModel):
    reporting_currency: str | None
    spending_accounts: list[SpendingAccountBalance]
    spending_total: Decimal | None
    # spec-091 / #182: populated only when valuation_status == "partial" --
    # the sum of spending balances that DID convert, so one missing FX rate
    # doesn't blank the whole headline. spending_total/total_net_worth keep
    # their exact prior null-on-partial semantics.
    spending_total_partial: Decimal | None = None
    total_net_worth_partial: Decimal | None = None
    excluded_currencies: list[ExcludedCurrency] = []
    investing_accounts: list[InvestingAccountBalance]
    investing_cash_total: Decimal | None
    holdings_value: Decimal | None
    investing_total: Decimal | None
    total_net_worth: Decimal | None
    valuation_status: Literal["empty", "ok", "no_reporting_currency", "partial"]
    fx_as_of: datetime | None

    model_config = ConfigDict(from_attributes=True, json_encoders={Decimal: str})


class NetWorthHistoryItem(BaseModel):
    snapshot_date: date
    reporting_currency: str
    # Nullable: a user-provided backfill point (spec-072) may carry only a
    # total, with no component split — null components mean "total-line
    # only", never zero (which would misrender the stacked-area view).
    holdings_value: Decimal | None
    investing_cash: Decimal | None
    spending_cash: Decimal | None
    total_net_worth: Decimal
    source: str = "live"
    # spec-086 Layer 3: read-time-only, never stored -- whether this point's
    # date overlaps a since-reverted import's live window (the append-only
    # import_rolled_back audit trail). The snapshot itself can never be
    # corrected (see spec-086 "Why restatement is not viable"), so this is
    # an honest annotation, computed by the router, not on the ORM model.
    data_revised: bool = False

    model_config = ConfigDict(from_attributes=True, json_encoders={Decimal: str})


# ---------------------------------------------------------------------------
# Historical data ingestion (spec-072): user-provided FX + net-worth backfill
# ---------------------------------------------------------------------------


class FxRateHistoryImportRow(BaseModel):
    base_currency_code: str = Field(..., min_length=1, max_length=10)
    quote_currency_code: str = Field(..., min_length=1, max_length=10)
    rate: Decimal = Field(..., gt=0)
    as_of_date: date

    @field_validator("base_currency_code", "quote_currency_code")
    @classmethod
    def normalize_code(cls, value: str) -> str:
        return value.strip().upper()


class FxRateHistoryImportRequest(BaseModel):
    rows: list[FxRateHistoryImportRow]


class FxRateHistoryRejectedRow(BaseModel):
    row: int
    reason: str


class FxRateHistoryImportResult(BaseModel):
    imported: int
    skipped: int
    rejected: list[FxRateHistoryRejectedRow]


class UserFxRateResponse(BaseModel):
    id: int
    base_currency_code: str
    quote_currency_code: str
    rate: Decimal
    as_of_date: date
    created_at: datetime

    model_config = ConfigDict(from_attributes=True, json_encoders={Decimal: str})


class NetWorthHistoryImportRow(BaseModel):
    date: date
    total_net_worth: Decimal
    holdings_value: Decimal | None = None
    investing_cash: Decimal | None = None
    spending_cash: Decimal | None = None
    reporting_currency: str = Field(..., min_length=1, max_length=10)

    @field_validator("reporting_currency")
    @classmethod
    def normalize_currency(cls, value: str) -> str:
        return value.strip().upper()


class NetWorthHistoryImportRequest(BaseModel):
    rows: list[NetWorthHistoryImportRow]


class NetWorthHistoryRejectedRow(BaseModel):
    row: int
    reason: str


class NetWorthHistoryImportResult(BaseModel):
    imported: int
    skipped: int
    rejected: list[NetWorthHistoryRejectedRow]


class UserNetWorthPointResponse(BaseModel):
    id: int
    snapshot_date: date
    reporting_currency: str
    holdings_value: Decimal | None
    investing_cash: Decimal | None
    spending_cash: Decimal | None
    total_net_worth: Decimal
    created_at: datetime

    model_config = ConfigDict(from_attributes=True, json_encoders={Decimal: str})


# ---------------------------------------------------------------------------
# LRS remittance summary + stored Rule 115 FX rate reads
# ---------------------------------------------------------------------------


class LrsSummaryResponse(BaseModel):
    """FY outward-remittance total vs the USD 250,000 LRS cap, with TCS status.

    Money fields are decimal strings. ``total_usd``/``total_inr`` cover only
    this workspace's INR-funded transfers into foreign-currency investing
    accounts; see ``assumptions``.
    """

    fy_label: str
    fy_start: date
    fy_end: date
    transfer_count: int
    total_usd: str
    cap_usd: str
    cap_remaining_usd: str
    cap_exceeded: bool
    pct_of_cap: str
    total_inr: str
    tcs_threshold_inr: str
    tcs_rate_pct: str
    tcs_applicable: bool
    tcs_amount_inr: str
    currency: str = "USD"
    unconverted_transfer_ids: list[str]
    assumptions: list[str]


class FxRateReadResponse(BaseModel):
    """One stored Rule 115 rate (INR per 1 unit) written via ``set_fx_rate``."""

    date: date
    currency: str
    rate: str
    source: str = "user_provided"


class ListMissingFxRatesResponse(BaseModel):
    from_date: date
    to_date: date
    currency: str
    missing: list[date]
    missing_count: int


class PeriodChangeNetWorth(BaseModel):
    start: Decimal | None = None
    end: Decimal | None = None
    change: Decimal | None = None
    saved: Decimal | None = None
    markets_and_other: Decimal | None = None

    model_config = ConfigDict(json_encoders={Decimal: str})


class PeriodChangeInvestments(BaseModel):
    start: Decimal | None = None
    end: Decimal | None = None
    change: Decimal | None = None
    new_money: Decimal | None = None
    growth: Decimal | None = None

    model_config = ConfigDict(json_encoders={Decimal: str})


class PeriodChangeResponse(BaseModel):
    """Net worth and investments change over a period, with new money split out (spec-115 §2.4).

    ``status`` is ``complete`` (every split present), ``partial`` (totals only; the split fields
    that could not be computed correctly are null) or ``unavailable`` (no usable snapshots).
    Money values are decimal strings.
    """

    status: Literal["complete", "partial", "unavailable"]
    start_date: date
    end_date: date
    currency: str | None = None
    net_worth: PeriodChangeNetWorth
    investments: PeriodChangeInvestments

    model_config = ConfigDict(json_encoders={Decimal: str})
