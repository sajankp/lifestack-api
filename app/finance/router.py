import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status

from app.config import settings
from app.core.audit import AuditLogger, date_in_any_window, find_import_revert_windows
from app.core.cache import ResponseCache
from app.core.dependencies import (
    get_audit_logger,
    get_current_user,
    get_current_user_timezone,
    get_current_workspace_id,
    get_finance_account_service,
    get_finance_activity_feed_service,
    get_finance_currency_service,
    get_finance_fx_rate_service,
    get_finance_lrs_service,
    get_finance_net_worth_service,
    get_finance_period_change_service,
    get_finance_setting_service,
    get_finance_statement_service,
    get_finance_transfer_service,
    get_investing_tax_service,
    get_response_cache,
    get_spending_kpi_service,
    require_min_role,
)
from app.core.exceptions import NotFoundError, ValidationError
from app.core.pagination import PaginatedResponse, PaginationParams, build_page
from app.finance.activity_schemas import ActivityFeedResponse
from app.finance.activity_service import ActivityFeedService
from app.finance.lrs_service import LrsService
from app.finance.models import CurrencyDisplayPreference
from app.finance.period_change import (
    MAX_RANGE_DAYS,
    PERIOD_DAYS,
    PeriodChangeService,
    resolve_period_window,
)
from app.finance.schemas import (
    AccountBalanceResponse,
    AccountCreate,
    AccountResponse,
    AccountUpdate,
    CapitalTransferCreate,
    CapitalTransferResponse,
    CapitalTransferUpdate,
    CurrencyResponse,
    FxRateReadResponse,
    FxRateResponse,
    ListMissingFxRatesResponse,
    LrsSummaryResponse,
    NetWorthHistoryItem,
    NetWorthResponse,
    PeriodChangeResponse,
    ReconciliationSummary,
    UserFinanceSettingResponse,
    UserFinanceSettingUpdate,
    UserFxRateResponse,
    UserNetWorthPointResponse,
    WorkspaceFinanceSettingResponse,
    WorkspaceFinanceSettingUpdate,
)
from app.finance.service import (
    AccountService,
    CapitalTransferService,
    CurrencyService,
    FinanceSettingService,
    FxRateService,
    NetWorthService,
)
from app.finance.statement_schemas import AccountStatementResponse
from app.finance.statement_service import StatementService
from app.investing.tax_service import TaxService, normalize_currency_code
from app.spending.service import KpiService

router = APIRouter(prefix="/finance", tags=["finance"])


@router.get("/currencies", response_model=list[CurrencyResponse])
async def list_workspace_currencies(
    currency_service: Annotated[CurrencyService, Depends(get_finance_currency_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
):
    currencies = await currency_service.list_workspace_currencies(workspace_id)
    return [CurrencyResponse.model_validate(c) for c in currencies]


@router.get("/accounts", response_model=PaginatedResponse[AccountResponse])
async def list_accounts(
    account_service: Annotated[AccountService, Depends(get_finance_account_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
    pagination: Annotated[PaginationParams, Depends()],
):
    accounts, total = await account_service.list_accounts(
        workspace_id, pagination.limit, pagination.offset
    )
    return build_page([AccountResponse.model_validate(a) for a in accounts], total, pagination)


@router.post("/accounts", response_model=AccountResponse, status_code=status.HTTP_201_CREATED)
async def create_account(
    account_in: AccountCreate,
    account_service: Annotated[AccountService, Depends(get_finance_account_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
    _role: Annotated[object, Depends(require_min_role("admin"))],
    kpi_service: Annotated[KpiService, Depends(get_spending_kpi_service)],
):
    account = await account_service.create_account(workspace_id, account_in)

    if account.opening_balance != 0:
        from app.finance.repository import NetWorthSnapshotRepository  # noqa: PLC0415
        from app.investing.repository import PortfolioSnapshotRepository  # noqa: PLC0415

        today = datetime.now(UTC).date()
        await NetWorthSnapshotRepository(
            account_service.account_repository.session
        ).delete_for_date(workspace_id, today)
        await PortfolioSnapshotRepository(
            account_service.account_repository.session
        ).delete_for_date(workspace_id, today)

    # A custom KPI needs at least one active account on a single currency to
    # evaluate over, so the first account in a workspace is the earliest
    # point the default KPIs can be seeded. The helper is a no-op if the
    # workspace already has KPIs, or if it spans several currencies, and it
    # never fails the account creation.
    await kpi_service.provision_default_kpis(workspace_id)

    return AccountResponse.model_validate(account)


@router.patch("/accounts/{account_id}", response_model=AccountResponse)
async def update_account(
    account_id: uuid.UUID,
    account_in: AccountUpdate,
    account_service: Annotated[AccountService, Depends(get_finance_account_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
    _role: Annotated[object, Depends(require_min_role("admin"))],
):
    account = await account_service.update_account(workspace_id, account_id, account_in)
    if "opening_balance" in account_in.model_fields_set:
        from app.finance.repository import NetWorthSnapshotRepository  # noqa: PLC0415
        from app.investing.repository import PortfolioSnapshotRepository  # noqa: PLC0415

        today = datetime.now(UTC).date()
        await NetWorthSnapshotRepository(
            account_service.account_repository.session
        ).delete_for_date(workspace_id, today)
        await PortfolioSnapshotRepository(
            account_service.account_repository.session
        ).delete_for_date(workspace_id, today)
    return AccountResponse.model_validate(account)


@router.delete("/accounts/{account_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_account(
    account_id: uuid.UUID,
    account_service: Annotated[AccountService, Depends(get_finance_account_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    user: Annotated[dict, Depends(get_current_user)],
    audit_logger: Annotated[AuditLogger, Depends(get_audit_logger)],
    _role: Annotated[object, Depends(require_min_role("admin"))],
):
    await account_service.delete_account(
        workspace_id=workspace_id,
        public_id=account_id,
        actor_id=user["id"],
        audit_logger=audit_logger,
    )


@router.get("/accounts/{account_id}/balance", response_model=AccountBalanceResponse)
async def get_account_spending_balance(
    account_id: uuid.UUID,
    account_service: Annotated[AccountService, Depends(get_finance_account_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
):
    """Retrieve the transfer-inclusive projected balance for a wallet/bank/card account.

    The balance is computed from the workspace spending transaction history
    (income minus expenses) plus capital transfer contributions (inflows minus
    outflows). It is independent of the investing cash balance snapshots.
    """
    data = await account_service.get_spending_balance(workspace_id, account_id)
    return AccountBalanceResponse.model_validate(data)


@router.get("/accounts/{account_id}/reconciliation", response_model=ReconciliationSummary)
async def get_account_reconciliation(
    account_id: uuid.UUID,
    account_service: Annotated[AccountService, Depends(get_finance_account_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
):
    """Compare the projected spending ledger balance against the latest cash balance snapshot.

    Returns:
    - ``projected_balance``: income - expenses + transfer_in - transfer_out
      + (sell net - buy net) (all-time)
    - ``snapshot_balance``: the most recent investing cash balance snapshot, or null
    - ``discrepancy``: projected - snapshot (positive = ledger > snapshot, negative = snapshot > ledger)
    - ``transaction_count`` / ``transfer_count`` / ``order_count``: entry breakdown

    A discrepancy indicates unrecorded transactions, transfers or trades on one side.
    A null snapshot means no cash balance has been recorded yet for this account.
    """
    return await account_service.get_reconciliation_summary(workspace_id, account_id)


# ---------------------------------------------------------------------------
# Statement matching (spec-078 — wallet ledger reconciliation)
# ---------------------------------------------------------------------------


def _statement_response(statement, account_public_id: uuid.UUID) -> AccountStatementResponse:
    return AccountStatementResponse(
        public_id=statement.public_id,
        account_public_id=account_public_id,
        period_start=statement.period_start,
        period_end=statement.period_end,
        closing_balance=statement.closing_balance,
        currency_code=statement.currency_code,
        reconciled_through=statement.reconciled_through,
        created_at=statement.created_at,
    )


@router.get("/accounts/{account_id}/statements", response_model=list[AccountStatementResponse])
async def list_account_statements(
    account_id: uuid.UUID,
    statement_service: Annotated[StatementService, Depends(get_finance_statement_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
):
    statements = await statement_service.list_statements(workspace_id, account_id)
    return [_statement_response(s, account_id) for s in statements]


@router.get("/settings", response_model=WorkspaceFinanceSettingResponse)
async def get_workspace_finance_settings(
    setting_service: Annotated[FinanceSettingService, Depends(get_finance_setting_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
):
    row = await setting_service.get_setting(workspace_id)
    if row is None:
        # Keep response stable while settings row may not exist yet.
        return WorkspaceFinanceSettingResponse(
            reporting_currency_code=None,
            currency_display_preference=CurrencyDisplayPreference.symbol,
            lookthrough_min_weight_pct=settings.LOOKTHROUGH_MIN_DISPLAY_WEIGHT_PCT,
            default_spending_account_id=None,
            locale="en-US",
            decimal_places=2,
            updated_at=datetime.now(UTC),
        )
    default_account_public_id = await setting_service.resolve_default_account_public_id(
        workspace_id, row
    )
    return WorkspaceFinanceSettingResponse(
        reporting_currency_code=row.reporting_currency_code,
        currency_display_preference=row.currency_display_preference,
        lookthrough_min_weight_pct=row.lookthrough_min_weight_pct,
        default_spending_account_id=default_account_public_id,
        locale=row.locale,
        decimal_places=row.decimal_places,
        updated_at=row.updated_at,
    )


@router.patch("/settings", response_model=WorkspaceFinanceSettingResponse)
async def update_workspace_finance_settings(
    setting_in: WorkspaceFinanceSettingUpdate,
    setting_service: Annotated[FinanceSettingService, Depends(get_finance_setting_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
    _role: Annotated[object, Depends(require_min_role("admin"))],
):
    row = await setting_service.update_workspace_settings(
        workspace_id,
        setting_in.model_dump(exclude_unset=True),
    )
    default_account_public_id = await setting_service.resolve_default_account_public_id(
        workspace_id, row
    )
    return WorkspaceFinanceSettingResponse(
        reporting_currency_code=row.reporting_currency_code,
        currency_display_preference=row.currency_display_preference,
        lookthrough_min_weight_pct=row.lookthrough_min_weight_pct,
        default_spending_account_id=default_account_public_id,
        locale=row.locale,
        decimal_places=row.decimal_places,
        updated_at=row.updated_at,
    )


@router.get("/settings/user", response_model=UserFinanceSettingResponse)
async def get_user_finance_settings(
    setting_service: Annotated[FinanceSettingService, Depends(get_finance_setting_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    user: Annotated[dict, Depends(get_current_user)],
):
    setting = await setting_service.get_user_settings(workspace_id, user["id"])
    return UserFinanceSettingResponse.model_validate(setting)


@router.patch("/settings/user", response_model=UserFinanceSettingResponse)
async def update_user_finance_settings(
    setting_in: UserFinanceSettingUpdate,
    setting_service: Annotated[FinanceSettingService, Depends(get_finance_setting_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    user: Annotated[dict, Depends(get_current_user)],
):
    setting = await setting_service.update_user_settings(
        workspace_id,
        user["id"],
        setting_in.model_dump(exclude_unset=True),
    )
    return UserFinanceSettingResponse.model_validate(setting)


@router.get("/fx-rates", response_model=FxRateResponse)
async def get_fx_rate(
    base: str,
    quote: str,
    fx_service: Annotated[FxRateService, Depends(get_finance_fx_rate_service)],
    _user: Annotated[dict, Depends(get_current_user)],
):
    """
    Retrieve the latest FX rate for a given base and quote currency.

    FX rates are globally scoped system reference data (market data). This endpoint is read-only.
    Updates or rate ingestion are managed exclusively by the system daily cron jobs;
    direct user mutations are not permitted.
    """
    rate_row = await fx_service.get_latest_pair(base, quote)
    if rate_row is None:
        raise NotFoundError(detail=f"FX rate not found for pair {base.upper()}/{quote.upper()}")
    return FxRateResponse.model_validate(rate_row)


# NOTE: ``/fx-rates/missing`` must be registered before ``/fx-rates/{as_of_date}``
# so the literal segment is not parsed as a date.
@router.get("/fx-rates/missing", response_model=ListMissingFxRatesResponse)
async def list_missing_fx_rates(
    from_date: date,
    to_date: date,
    currency: str,
    tax_service: Annotated[TaxService, Depends(get_investing_tax_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
):
    """Dates in [from_date, to_date] with no stored Rule 115 rate for ``currency``.

    Audits the user-provided rates written via ``set_fx_rate`` (keyed
    ``YYYY-MM-DD:CURRENCY``). 422 on a bad currency, ``to_date < from_date`` or
    a range longer than 366 days.
    """
    code = normalize_currency_code(currency)
    missing = await tax_service.list_missing_fx_rates(workspace_id, from_date, to_date, code)
    return ListMissingFxRatesResponse(
        from_date=from_date,
        to_date=to_date,
        currency=code,
        missing=missing,
        missing_count=len(missing),
    )


@router.get("/fx-rates/{as_of_date}", response_model=FxRateReadResponse)
async def get_stored_fx_rate(
    as_of_date: date,
    currency: str,
    tax_service: Annotated[TaxService, Depends(get_investing_tax_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
):
    """The stored Rule 115 rate for a date + currency (the ``set_fx_rate`` store).

    404 when no rate is stored for that exact date/currency.
    """
    code = normalize_currency_code(currency)
    rate = await tax_service.get_fx_rate(workspace_id, as_of_date, code)
    if rate is None:
        raise NotFoundError(detail=f"No FX rate stored for {as_of_date.isoformat()} {code}")
    return FxRateReadResponse(date=as_of_date, currency=code, rate=rate)


@router.get("/lrs/summary", response_model=LrsSummaryResponse)
async def get_lrs_summary(
    lrs_service: Annotated[LrsService, Depends(get_finance_lrs_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
    fy: str | None = None,
):
    """FY outward remittance vs the USD 250,000 LRS cap, with TCS status.

    ``fy`` is an Indian financial-year label such as ``2026-27`` (1 Apr - 31 Mar,
    IST); defaults to the current FY. 422 on a malformed label.
    """
    return await lrs_service.get_lrs_summary(workspace_id, fy)


@router.get("/fx/history", response_model=PaginatedResponse[UserFxRateResponse])
async def list_fx_history(
    fx_service: Annotated[FxRateService, Depends(get_finance_fx_rate_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
    pagination: Annotated[PaginationParams, Depends()],
):
    rows, total = await fx_service.list_user_rates(
        workspace_id, pagination.limit, pagination.offset
    )
    items = [
        UserFxRateResponse.model_validate({
            "id": r.id,
            "base_currency_code": r.base_currency_code,
            "quote_currency_code": r.quote_currency_code,
            "rate": r.rate,
            "as_of_date": r.as_of.date(),
            "created_at": r.created_at,
        })
        for r in rows
    ]
    return build_page(items, total, pagination)


@router.delete("/fx/history/{row_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_fx_history_row(
    row_id: int,
    fx_service: Annotated[FxRateService, Depends(get_finance_fx_rate_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
    _role: Annotated[object, Depends(require_min_role("member"))],
):
    await fx_service.delete_user_rate(workspace_id, row_id)


@router.get("/transfers", response_model=PaginatedResponse[CapitalTransferResponse])
async def list_transfers(
    transfer_service: Annotated[CapitalTransferService, Depends(get_finance_transfer_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
    pagination: Annotated[PaginationParams, Depends()],
):
    transfers, total = await transfer_service.list_transfers(
        workspace_id, pagination.limit, pagination.offset
    )
    return build_page(
        [CapitalTransferResponse.model_validate(t) for t in transfers], total, pagination
    )


@router.get("/transfers/{transfer_id}", response_model=CapitalTransferResponse)
async def get_transfer(
    transfer_id: uuid.UUID,
    transfer_service: Annotated[CapitalTransferService, Depends(get_finance_transfer_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
):
    transfer = await transfer_service.get_transfer(workspace_id, transfer_id)
    return CapitalTransferResponse.model_validate(transfer)


@router.post(
    "/transfers", response_model=CapitalTransferResponse, status_code=status.HTTP_201_CREATED
)
async def create_transfer(
    transfer_in: CapitalTransferCreate,
    transfer_service: Annotated[CapitalTransferService, Depends(get_finance_transfer_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    user: Annotated[dict, Depends(get_current_user)],
    audit_logger: Annotated[AuditLogger, Depends(get_audit_logger)],
    _role: Annotated[object, Depends(require_min_role("member"))],
):
    transfer = await transfer_service.create_transfer(
        workspace_id=workspace_id,
        actor_id=user["id"],
        transfer_in=transfer_in,
        audit_logger=audit_logger,
    )
    return CapitalTransferResponse.model_validate(transfer)


@router.patch("/transfers/{transfer_id}", response_model=CapitalTransferResponse)
async def update_transfer(
    transfer_id: uuid.UUID,
    transfer_in: CapitalTransferUpdate,
    transfer_service: Annotated[CapitalTransferService, Depends(get_finance_transfer_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    user: Annotated[dict, Depends(get_current_user)],
    _role: Annotated[object, Depends(require_min_role("member"))],
):
    transfer = await transfer_service.update_transfer(
        workspace_id=workspace_id,
        actor_id=user["id"],
        public_id=transfer_id,
        transfer_in=transfer_in,
    )
    return CapitalTransferResponse.model_validate(transfer)


@router.delete("/transfers/{transfer_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_transfer(
    transfer_id: uuid.UUID,
    transfer_service: Annotated[CapitalTransferService, Depends(get_finance_transfer_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
    _role: Annotated[object, Depends(require_min_role("member"))],
):
    await transfer_service.delete_transfer(workspace_id, transfer_id)


@router.get("/net-worth", response_model=NetWorthResponse)
async def get_net_worth(
    net_worth_service: Annotated[NetWorthService, Depends(get_finance_net_worth_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
    cache: Annotated[ResponseCache, Depends(get_response_cache)],
):
    key = f"cache:v1:finance:net-worth:{workspace_id}"
    if cached := await cache.get_json(key):
        return cached
    data = await net_worth_service.get_net_worth(workspace_id)
    result = NetWorthResponse.model_validate(data)
    await cache.set_json(
        key, result.model_dump(mode="json"), ttl_seconds=settings.NET_WORTH_CACHE_TTL_SECONDS
    )
    return result


@router.get("/period-change", response_model=PeriodChangeResponse)
async def get_period_change(
    period_change_service: Annotated[
        PeriodChangeService, Depends(get_finance_period_change_service)
    ],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
    tz_name: Annotated[str | None, Depends(get_current_user_timezone)],
    period: Annotated[str | None, Query()] = None,
    from_date: Annotated[date | None, Query(alias="from")] = None,
    to_date: Annotated[date | None, Query(alias="to")] = None,
):
    """Net worth and investments change over ``period`` (day|week|month|year, ending today in
    the user's timezone) or an explicit ``from``/``to``, with saved vs. markets & other and new
    money vs. growth split out (spec-115 §2.4)."""
    if period is not None:
        if from_date is not None or to_date is not None:
            raise ValidationError(detail="Use either period or from/to, not both")
        if period not in PERIOD_DAYS:
            raise ValidationError(detail=f"period must be one of {', '.join(PERIOD_DAYS)}")
        start, end = resolve_period_window(period=period, tz_name=tz_name)
    elif from_date is not None and to_date is not None:
        start, end = from_date, to_date
        if start > end:
            raise ValidationError(detail="from must not be after to")
        if (end - start).days > MAX_RANGE_DAYS:
            raise ValidationError(detail=f"Date range cannot exceed {MAX_RANGE_DAYS} days")
    else:
        raise ValidationError(detail="Provide period, or both from and to")
    return await period_change_service.get_change(workspace_id, start, end)


@router.get("/net-worth/history", response_model=list[NetWorthHistoryItem])
async def get_net_worth_history(
    net_worth_service: Annotated[NetWorthService, Depends(get_finance_net_worth_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
    from_date: date | None = None,
    to_date: date | None = None,
):
    to_dt = to_date or datetime.now(UTC).date()
    from_dt = from_date or (to_dt - timedelta(days=90))

    if from_dt > to_dt:
        raise ValidationError(detail="from_date must not be after to_date")

    if (to_dt - from_dt).days > 365:
        from_dt = to_dt - timedelta(days=365)

    history = await net_worth_service.get_history(workspace_id, from_dt, to_dt)
    # spec-086 Layer 3: one revert-window fetch for the whole range, not
    # per-point, to avoid N+1 -- then flag each point in memory.
    windows = await find_import_revert_windows(
        net_worth_service.session, workspace_id, from_dt, to_dt
    )
    items = [NetWorthHistoryItem.model_validate(h) for h in history]
    if windows:
        for item in items:
            item.data_revised = date_in_any_window(item.snapshot_date, windows)
    return items


@router.get(
    "/net-worth/history/user-points", response_model=PaginatedResponse[UserNetWorthPointResponse]
)
async def list_net_worth_user_points(
    net_worth_service: Annotated[NetWorthService, Depends(get_finance_net_worth_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
    pagination: Annotated[PaginationParams, Depends()],
):
    rows, total = await net_worth_service.list_user_points(
        workspace_id, pagination.limit, pagination.offset
    )
    items = [UserNetWorthPointResponse.model_validate(r) for r in rows]
    return build_page(items, total, pagination)


@router.delete("/net-worth/history/user-points/{point_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_net_worth_user_point(
    point_id: int,
    net_worth_service: Annotated[NetWorthService, Depends(get_finance_net_worth_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
    _role: Annotated[object, Depends(require_min_role("member"))],
):
    await net_worth_service.delete_user_point(workspace_id, point_id)


@router.get("/activity-feed", response_model=ActivityFeedResponse)
async def get_activity_feed(
    activity_service: Annotated[ActivityFeedService, Depends(get_finance_activity_feed_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
    account_id: uuid.UUID | None = None,
    event_types: str | None = None,
    category_id: uuid.UUID | None = None,
    from_date: datetime | None = None,
    to_date: datetime | None = None,
    limit: int = 50,
    offset: int = 0,
):
    type_list = [t.strip() for t in event_types.split(",") if t.strip()] if event_types else None
    return await activity_service.get_activity_feed(
        workspace_id=workspace_id,
        account_id=account_id,
        event_types=type_list,
        category_id=category_id,
        from_date=from_date,
        to_date=to_date,
        limit=min(limit, 200),
        offset=offset,
    )
