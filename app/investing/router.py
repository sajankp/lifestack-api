import uuid
from datetime import UTC, date, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.core.audit import AuditLogger
from app.core.dependencies import (
    get_audit_logger,
    get_current_user,
    get_current_workspace_id,
    get_finance_account_repo,
    get_finance_account_service,
    get_investing_analytics_service,
    get_investing_cash_balance_service,
    get_investing_constituent_service,
    get_investing_dividend_service,
    get_investing_holding_compliance_service,
    get_investing_holding_service,
    get_investing_holding_verification_repo,
    get_investing_instrument_service,
    get_investing_order_service,
    get_investing_performance_service,
    get_investing_portfolio_report_service,
    get_investing_return_metrics_service,
    get_investing_snapshot_repo,
    get_investing_summary_service,
    get_investing_tax_service,
    get_membership_repo,
    get_reference_resolve_service,
    get_workspace_repo,
    require_min_role,
)
from app.core.exceptions import ForbiddenError, NotFoundError
from app.core.pagination import PaginatedResponse, PaginationParams, build_page
from app.finance.repository import AccountRepository
from app.finance.service import AccountService
from app.investing.compliance_service import HoldingComplianceService
from app.investing.order_service import InvestingOrderService
from app.investing.performance_service import InvestingSummaryService, PerformanceService
from app.investing.reference_resolve_service import ReferenceResolveService
from app.investing.repository import HoldingVerificationRepository, PortfolioSnapshotRepository
from app.investing.return_metrics_service import ReturnMetricsService
from app.investing.schemas import (
    CashBalanceCreate,
    CashBalanceResponse,
    CashBalanceUpdate,
    CorporateActionCreate,
    CorporateActionResponse,
    DividendCreate,
    DividendHistoryResponse,
    DividendResponse,
    DividendUpdate,
    ExposureAnalyticsResponse,
    HoldingComplianceResponse,
    HoldingComplianceUpsert,
    HoldingPriceBulkCreate,
    HoldingResponse,
    HoldingUpdate,
    HoldingVerificationResponse,
    InstrumentConstituentResponse,
    InstrumentConstituentUpsert,
    InstrumentCreate,
    InstrumentResponse,
    InstrumentUpdate,
    InvestingOrderBulkCreate,
    InvestingOrderCreate,
    InvestingOrderResponse,
    InvestingOrderUpdate,
    InvestingSummaryResponse,
    OverlapAnalyticsResponse,
    PerformanceHistoryResponse,
    PerformanceSummaryResponse,
    PortfolioAllocationResponse,
    PortfolioReportItem,
    PortfolioReportList,
    PurificationEstimateResponse,
    ReferenceResolveResponse,
    ReferenceSecurityResponse,
    ReturnMetricsResponse,
)
from app.investing.service import (
    CashBalanceService,
    ConstituentService,
    DividendService,
    ExposureAnalyticsService,
    HoldingService,
    InstrumentService,
    PortfolioReportService,
)
from app.investing.tax.regime import REGIMES
from app.investing.tax_schemas import (
    TaxLossCarryForwardCreate,
    TaxLossCarryForwardResponse,
    TaxLossCarryForwardUpdate,
    TaxProfileResponse,
    TaxProfileUpdate,
    TaxRegimeResponse,
    TaxSummaryResponse,
)
from app.investing.tax_service import TaxService
from app.investing.tax_whatif_router import router as tax_whatif_router
from app.investing.theme_router import router as theme_router
from app.platform.repository import MembershipRepository, WorkspaceRepository

router = APIRouter(prefix="/investing", tags=["investing"])


async def _build_account_cache(
    account_service: AccountService, workspace_id: int
) -> dict[int, tuple[uuid.UUID, str]]:
    accounts, _ = await account_service.list_accounts(workspace_id, limit=10000, offset=0)
    return {a.id: (a.public_id, a.name) for a in accounts if a.id is not None}


@router.get("/holdings", response_model=PaginatedResponse[HoldingResponse])
async def list_holdings(
    holding_service: Annotated[HoldingService, Depends(get_investing_holding_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
    pagination: Annotated[PaginationParams, Depends()],
):
    detailed_items, total = await holding_service.list_holdings_with_details(
        workspace_id, pagination.limit, pagination.offset
    )
    return build_page(detailed_items, total, pagination)


@router.patch("/holdings/{holding_id}", response_model=HoldingResponse)
async def update_holding(
    holding_id: uuid.UUID,
    holding_in: HoldingUpdate,
    holding_service: Annotated[HoldingService, Depends(get_investing_holding_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    user: Annotated[dict, Depends(get_current_user)],
    audit_logger: Annotated[AuditLogger, Depends(get_audit_logger)],
    _role: Annotated[object, Depends(require_min_role("member"))],
):
    return await holding_service.update_holding_with_details(
        workspace_id,
        holding_id,
        holding_in,
        actor_id=user["id"],
        audit_logger=audit_logger,
    )


@router.delete("/holdings/{holding_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_holding(
    holding_id: uuid.UUID,
    holding_service: Annotated[HoldingService, Depends(get_investing_holding_service)],
    snapshot_repo: Annotated[PortfolioSnapshotRepository, Depends(get_investing_snapshot_repo)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    user: Annotated[dict, Depends(get_current_user)],
    audit_logger: Annotated[AuditLogger, Depends(get_audit_logger)],
    _role: Annotated[object, Depends(require_min_role("member"))],
):
    await holding_service.delete_holding(
        workspace_id, holding_id, actor_id=user["id"], audit_logger=audit_logger
    )
    await snapshot_repo.delete_for_date(workspace_id, datetime.now(UTC).date())


@router.put("/holdings/{holding_id}/compliance", response_model=HoldingComplianceResponse)
async def set_holding_compliance(
    holding_id: uuid.UUID,
    compliance_in: HoldingComplianceUpsert,
    compliance_service: Annotated[
        HoldingComplianceService, Depends(get_investing_holding_compliance_service)
    ],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    user: Annotated[dict, Depends(get_current_user)],
    audit_logger: Annotated[AuditLogger, Depends(get_audit_logger)],
    _role: Annotated[object, Depends(require_min_role("member"))],
):
    """Create or replace the halal compliance verdict for a holding (idempotent).

    Latest write wins; the previous value is kept in the audit log. Each
    source cites a screener, URL and rule reference and may carry its own
    verdict/date so disagreeing screeners stay visible.
    """
    return await compliance_service.set_compliance(
        workspace_id,
        holding_id,
        compliance_in,
        actor_id=user["id"],
        audit_logger=audit_logger,
    )


@router.get("/holdings/{holding_id}/compliance", response_model=HoldingComplianceResponse)
async def get_holding_compliance(
    holding_id: uuid.UUID,
    compliance_service: Annotated[
        HoldingComplianceService, Depends(get_investing_holding_compliance_service)
    ],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
):
    """Return the stored verdict, sources and date for a holding (404 if none)."""
    compliance = await compliance_service.get_compliance(workspace_id, holding_id)
    if compliance is None:
        raise NotFoundError(detail=f"No compliance record for holding {holding_id}")
    return compliance


@router.get("/purification/estimate", response_model=PurificationEstimateResponse)
async def get_purification_estimate(
    compliance_service: Annotated[
        HoldingComplianceService, Depends(get_investing_holding_compliance_service)
    ],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
    holding_id: Annotated[uuid.UUID | None, Query(description="Holding to estimate for")] = None,
    dividend_id: Annotated[uuid.UUID | None, Query(description="Dividend to estimate for")] = None,
    from_date: Annotated[date | None, Query(description="Holding scope: income from")] = None,
    to_date: Annotated[date | None, Query(description="Holding scope: income to")] = None,
):
    """Estimate purification for one dividend or for a holding's income.

    Exactly one of `holding_id` / `dividend_id`. Estimate only, not a fatwa:
    amount = gross income x the non-permissible-income % on the holding's
    compliance record; zero (with the reason) when no percentage is recorded.
    """
    return await compliance_service.get_purification_estimate(
        workspace_id,
        holding_public_id=holding_id,
        dividend_public_id=dividend_id,
        from_date=from_date,
        to_date=to_date,
    )


@router.get("/cash-balances", response_model=PaginatedResponse[CashBalanceResponse])
async def list_cash_balances(
    cash_service: Annotated[CashBalanceService, Depends(get_investing_cash_balance_service)],
    account_service: Annotated[AccountService, Depends(get_finance_account_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
    pagination: Annotated[PaginationParams, Depends()],
    account_id: Annotated[
        uuid.UUID | None,
        Query(description="Filter to a single account's full cash-balance history."),
    ] = None,
):
    account_internal_id: int | None = None
    if account_id is not None:
        account = await account_service.get_account(workspace_id, account_id)
        account_internal_id = account.id

    balances, total = await cash_service.list_cash_balances(
        workspace_id, pagination.limit, pagination.offset, account_id=account_internal_id
    )
    if not balances:
        return build_page([], total, pagination)

    account_cache = await _build_account_cache(account_service, workspace_id)
    items = []
    for c in balances:
        pub_id, name = account_cache.get(c.account_id, (None, "Unknown"))
        data = c.model_dump()
        data["account_id"] = pub_id
        data["account_name"] = name
        items.append(CashBalanceResponse.model_validate(data))
    return build_page(items, total, pagination)


@router.post(
    "/cash-balances", response_model=CashBalanceResponse, status_code=status.HTTP_201_CREATED
)
async def create_cash_balance(
    cash_in: CashBalanceCreate,
    cash_service: Annotated[CashBalanceService, Depends(get_investing_cash_balance_service)],
    account_service: Annotated[AccountService, Depends(get_finance_account_service)],
    snapshot_repo: Annotated[PortfolioSnapshotRepository, Depends(get_investing_snapshot_repo)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    user: Annotated[dict, Depends(get_current_user)],
    audit_logger: Annotated[AuditLogger, Depends(get_audit_logger)],
    _role: Annotated[object, Depends(require_min_role("member"))],
):
    cash = await cash_service.create_cash_balance(
        user["id"], workspace_id, cash_in, audit_logger=audit_logger
    )
    await snapshot_repo.delete_for_date(workspace_id, datetime.now(UTC).date())
    account = await account_service.account_repository.get_by_id(workspace_id, cash.account_id)
    data = cash.model_dump()
    data["account_id"] = account.public_id if account else None
    data["account_name"] = account.name if account else "Unknown"
    return CashBalanceResponse.model_validate(data)


@router.patch("/cash-balances/{cash_balance_id}", response_model=CashBalanceResponse)
async def update_cash_balance(
    cash_balance_id: uuid.UUID,
    cash_in: CashBalanceUpdate,
    cash_service: Annotated[CashBalanceService, Depends(get_investing_cash_balance_service)],
    account_service: Annotated[AccountService, Depends(get_finance_account_service)],
    snapshot_repo: Annotated[PortfolioSnapshotRepository, Depends(get_investing_snapshot_repo)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    user: Annotated[dict, Depends(get_current_user)],
    audit_logger: Annotated[AuditLogger, Depends(get_audit_logger)],
    _role: Annotated[object, Depends(require_min_role("member"))],
):
    cash = await cash_service.update_cash_balance(
        workspace_id,
        cash_balance_id,
        cash_in,
        actor_id=user["id"],
        audit_logger=audit_logger,
    )
    await snapshot_repo.delete_for_date(workspace_id, datetime.now(UTC).date())
    account = await account_service.account_repository.get_by_id(workspace_id, cash.account_id)
    data = cash.model_dump()
    data["account_id"] = account.public_id if account else None
    data["account_name"] = account.name if account else "Unknown"
    return CashBalanceResponse.model_validate(data)


@router.delete("/cash-balances/{cash_balance_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_cash_balance(
    cash_balance_id: uuid.UUID,
    cash_service: Annotated[CashBalanceService, Depends(get_investing_cash_balance_service)],
    snapshot_repo: Annotated[PortfolioSnapshotRepository, Depends(get_investing_snapshot_repo)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    user: Annotated[dict, Depends(get_current_user)],
    audit_logger: Annotated[AuditLogger, Depends(get_audit_logger)],
    _role: Annotated[object, Depends(require_min_role("member"))],
):
    await cash_service.delete_cash_balance(
        workspace_id, cash_balance_id, actor_id=user["id"], audit_logger=audit_logger
    )
    await snapshot_repo.delete_for_date(workspace_id, datetime.now(UTC).date())


@router.get("/summary", response_model=InvestingSummaryResponse)
async def get_investing_summary(
    summary_service: Annotated[InvestingSummaryService, Depends(get_investing_summary_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
):
    return await summary_service.get_summary(workspace_id)


@router.get("/instruments", response_model=list[InstrumentResponse])
async def list_instruments(
    instrument_service: Annotated[InstrumentService, Depends(get_investing_instrument_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
):
    return await instrument_service.list_instruments_with_details(workspace_id)


@router.post("/instruments", response_model=InstrumentResponse, status_code=status.HTTP_201_CREATED)
async def create_instrument(
    payload: InstrumentCreate,
    instrument_service: Annotated[InstrumentService, Depends(get_investing_instrument_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
    _role: Annotated[object, Depends(require_min_role("member"))],
):
    return await instrument_service.create_instrument_with_details(workspace_id, payload)


@router.patch("/instruments/{instrument_id}", response_model=InstrumentResponse)
async def update_instrument(
    instrument_id: uuid.UUID,
    payload: InstrumentUpdate,
    instrument_service: Annotated[InstrumentService, Depends(get_investing_instrument_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
    _role: Annotated[object, Depends(require_min_role("member"))],
):
    return await instrument_service.update_instrument_with_details(
        workspace_id, instrument_id, payload
    )


@router.get("/reference/resolve", response_model=ReferenceResolveResponse)
async def resolve_reference_security(
    resolve_service: Annotated[ReferenceResolveService, Depends(get_reference_resolve_service)],
    _user: Annotated[dict, Depends(get_current_user)],
    isin: str | None = None,
    ticker: str | None = None,
    exchange: str | None = None,
    type: str | None = Query(default=None, alias="type"),  # noqa: A002 - matches spec's ?type= param
):
    """Bundled-first, then (opt-in) Yahoo-API-fallback identifier lookup
    (spec-083 §5.4). Used by import validation and inline UI confirmation —
    an "unresolved" result is informational, never a 4xx.
    """
    match, identifier_status = await resolve_service.resolve(
        isin=isin, ticker=ticker, exchange=exchange, security_type=type
    )
    return ReferenceResolveResponse(
        identifier_status=identifier_status,
        match=ReferenceSecurityResponse.model_validate(match) if match else None,
    )


@router.get(
    "/instruments/{instrument_id}/constituents",
    response_model=list[InstrumentConstituentResponse],
)
async def get_instrument_constituents(
    instrument_id: uuid.UUID,
    as_of: str,
    constituent_service: Annotated[ConstituentService, Depends(get_investing_constituent_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
):
    as_of_date = date.fromisoformat(as_of)
    return await constituent_service.get_constituents(workspace_id, instrument_id, as_of_date)


@router.post(
    "/instruments/{instrument_id}/constituents",
    response_model=list[InstrumentConstituentResponse],
    status_code=status.HTTP_201_CREATED,
)
async def upsert_instrument_constituents(
    instrument_id: uuid.UUID,
    payload: InstrumentConstituentUpsert,
    constituent_service: Annotated[ConstituentService, Depends(get_investing_constituent_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
    _role: Annotated[object, Depends(require_min_role("member"))],
):
    await constituent_service.upsert_constituents(workspace_id, instrument_id, payload)
    return await constituent_service.get_constituents(
        workspace_id=workspace_id, instrument_public_id=instrument_id, as_of=payload.as_of_date
    )


@router.get("/analytics/exposure", response_model=ExposureAnalyticsResponse)
async def get_exposure_analytics(
    as_of: str,
    analytics_service: Annotated[
        ExposureAnalyticsService, Depends(get_investing_analytics_service)
    ],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
):
    as_of_date = date.fromisoformat(as_of)
    return await analytics_service.exposure(workspace_id, as_of_date)


@router.get("/analytics/overlap", response_model=OverlapAnalyticsResponse)
async def get_overlap_analytics(
    as_of: str,
    analytics_service: Annotated[
        ExposureAnalyticsService, Depends(get_investing_analytics_service)
    ],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
):
    as_of_date = date.fromisoformat(as_of)
    return await analytics_service.overlap(workspace_id, as_of_date)


@router.get("/analytics/allocation", response_model=PortfolioAllocationResponse)
async def get_portfolio_allocation(
    performance_service: Annotated[PerformanceService, Depends(get_investing_performance_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
    as_of: date | None = None,
    lookthrough: bool = False,
):
    """Portfolio allocation by asset class and sector.

    With `lookthrough=true`, ETF/MF holdings are decomposed through their
    latest constituent snapshot into company sectors; direct stocks use
    their company's sector and ``OTHER-<FUND>`` placeholder holdings and
    unmapped companies fall into ``Other / not itemised``. Sector
    percentages sum to 100% including that bucket.
    """
    return await performance_service.get_allocation_breakdown(workspace_id, as_of, lookthrough)


@router.post("/prices", status_code=status.HTTP_201_CREATED)
async def submit_prices(
    payload: HoldingPriceBulkCreate,
    performance_service: Annotated[PerformanceService, Depends(get_investing_performance_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
    _role: Annotated[object, Depends(require_min_role("member"))],
):
    await performance_service.submit_prices(workspace_id, payload)
    return {"ok": True}


@router.post("/prices/refresh", status_code=status.HTTP_200_OK)
async def refresh_prices(
    performance_service: Annotated[PerformanceService, Depends(get_investing_performance_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    user: Annotated[dict, Depends(get_current_user)],
    audit_logger: Annotated[AuditLogger, Depends(get_audit_logger)],
    _role: Annotated[object, Depends(require_min_role("member"))],
):
    prices = await performance_service.refresh_workspace_prices(workspace_id)

    if prices:
        price_details = {sym: str(price) for sym, price in prices.items()}
        await audit_logger.log(
            workspace_id=workspace_id,
            actor_id=user["id"],
            action="holding_prices_submitted",
            module="investing",
            entity_type="holding_price",
            entity_id=0,
            details={
                "entity_public_id": str(uuid.UUID(int=0)),
                "before": None,
                "after": {
                    "prices": price_details,
                    "source": "api",
                },
                "changed_fields": ["prices"],
                "prices": price_details,
                "source": "api",
            },
        )
    return {"updated": list(prices.keys())}


@router.get("/performance/summary", response_model=PerformanceSummaryResponse)
async def get_performance_summary(
    performance_service: Annotated[PerformanceService, Depends(get_investing_performance_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
):
    return await performance_service.summary(workspace_id)


@router.get("/performance/history", response_model=PerformanceHistoryResponse)
async def get_performance_history(
    performance_service: Annotated[PerformanceService, Depends(get_investing_performance_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
    from_date: date | None = Query(None, alias="from"),
    to_date: date | None = Query(None, alias="to"),
):
    return await performance_service.get_performance_history(workspace_id, from_date, to_date)


@router.get("/performance/returns", response_model=ReturnMetricsResponse)
async def get_return_metrics(
    return_metrics_service: Annotated[
        ReturnMetricsService, Depends(get_investing_return_metrics_service)
    ],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
):
    """XIRR / annualized-return / realized-unrealized-split metrics
    (spec-071), overall + per-account + per-currency, split into open vs
    closed positions. Additive to /performance/summary -- that endpoint is
    unchanged."""
    return await return_metrics_service.get_return_metrics(workspace_id)


def _order_response(
    order,
    account_cache: dict[int, tuple[uuid.UUID, str]],
    instrument_type_cache: dict[int, str] | None = None,
) -> InvestingOrderResponse:
    # account_id is required (non-nullable) on InvestingOrderResponse, so fall back
    # to a nil UUID rather than None to avoid a Pydantic validation 500.
    pub_id, name = account_cache.get(order.account_id, (uuid.UUID(int=0), "Unknown"))
    data = {
        "public_id": order.public_id,
        "account_id": pub_id,
        "account_name": name,
        "order_type": order.order_type,
        "symbol": order.symbol,
        "instrument_type": (
            instrument_type_cache.get(order.instrument_id)
            if instrument_type_cache and order.instrument_id is not None
            else None
        ),
        "quantity": order.quantity,
        "price_per_unit": order.price_per_unit,
        "gross_amount": order.gross_amount,
        "brokerage_fee": order.brokerage_fee,
        "tax_amount": order.tax_amount,
        "other_fees": order.other_fees,
        "net_amount": order.net_amount,
        "currency": order.currency,
        "exchange_name": order.exchange_name,
        "occurred_at": order.occurred_at,
        "notes": order.notes,
        "realized_gain_loss": order.realized_gain_loss,
        "avg_cost_at_sale": order.avg_cost_at_sale,
        "source_type": order.source_type,
        "created_at": order.created_at,
    }
    return InvestingOrderResponse.model_validate(data)


@router.post("/orders", response_model=InvestingOrderResponse, status_code=status.HTTP_201_CREATED)
async def place_order(
    order_in: InvestingOrderCreate,
    order_service: Annotated[InvestingOrderService, Depends(get_investing_order_service)],
    account_service: Annotated[AccountService, Depends(get_finance_account_service)],
    snapshot_repo: Annotated[PortfolioSnapshotRepository, Depends(get_investing_snapshot_repo)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    user: Annotated[dict, Depends(get_current_user)],
    audit_logger: Annotated[AuditLogger, Depends(get_audit_logger)],
    _role: Annotated[object, Depends(require_min_role("member"))],
):
    order = await order_service.place_order(
        workspace_id=workspace_id,
        user_id=user["id"],
        order_in=order_in,
        audit_logger=audit_logger,
    )
    await snapshot_repo.delete_for_date(workspace_id, datetime.now(UTC).date())
    account_cache = await _build_account_cache(account_service, workspace_id)
    return _order_response(order, account_cache)


@router.get("/orders", response_model=PaginatedResponse[InvestingOrderResponse])
async def list_orders(
    order_service: Annotated[InvestingOrderService, Depends(get_investing_order_service)],
    account_service: Annotated[AccountService, Depends(get_finance_account_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
    pagination: Annotated[PaginationParams, Depends()],
    symbol: str | None = None,
    order_type: str | None = None,
    search: str | None = None,
):
    orders, total = await order_service.list_orders(
        workspace_id,
        pagination.limit,
        pagination.offset,
        symbol=symbol,
        order_type=order_type,
        search=search,
    )
    if not orders:
        return build_page([], total, pagination)
    account_cache = await _build_account_cache(account_service, workspace_id)
    items = [_order_response(o, account_cache) for o in orders]
    return build_page(items, total, pagination)


@router.get("/orders/by-holding/{symbol}", response_model=list[InvestingOrderResponse])
async def list_orders_for_holding(
    symbol: str,
    account_id: uuid.UUID,
    order_service: Annotated[InvestingOrderService, Depends(get_investing_order_service)],
    account_service: Annotated[AccountService, Depends(get_finance_account_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
):
    account = await account_service.account_repository.get_by_public_id(workspace_id, account_id)
    if not account or account.id is None:
        return []
    orders = await order_service.list_orders_for_holding(workspace_id, symbol, account.id)
    account_cache = await _build_account_cache(account_service, workspace_id)
    return [_order_response(o, account_cache) for o in orders]


@router.get("/orders/{order_id}", response_model=InvestingOrderResponse)
async def get_order(
    order_id: uuid.UUID,
    order_service: Annotated[InvestingOrderService, Depends(get_investing_order_service)],
    account_service: Annotated[AccountService, Depends(get_finance_account_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
):
    order = await order_service.get_order(workspace_id, order_id)
    account_cache = await _build_account_cache(account_service, workspace_id)
    return _order_response(order, account_cache)


@router.delete("/orders/{order_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_order(
    order_id: uuid.UUID,
    order_service: Annotated[InvestingOrderService, Depends(get_investing_order_service)],
    snapshot_repo: Annotated[PortfolioSnapshotRepository, Depends(get_investing_snapshot_repo)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    user: Annotated[dict, Depends(get_current_user)],
    audit_logger: Annotated[AuditLogger, Depends(get_audit_logger)],
    _role: Annotated[object, Depends(require_min_role("member"))],
):
    await order_service.delete_order(
        workspace_id=workspace_id,
        user_id=user["id"],
        order_public_id=order_id,
        audit_logger=audit_logger,
    )
    await snapshot_repo.delete_for_date(workspace_id, datetime.now(UTC).date())


@router.patch("/orders/{order_id}", response_model=InvestingOrderResponse)
async def update_order(
    order_id: uuid.UUID,
    order_in: InvestingOrderUpdate,
    order_service: Annotated[InvestingOrderService, Depends(get_investing_order_service)],
    account_service: Annotated[AccountService, Depends(get_finance_account_service)],
    snapshot_repo: Annotated[PortfolioSnapshotRepository, Depends(get_investing_snapshot_repo)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    user: Annotated[dict, Depends(get_current_user)],
    audit_logger: Annotated[AuditLogger, Depends(get_audit_logger)],
    _role: Annotated[object, Depends(require_min_role("member"))],
):
    order = await order_service.update_order(
        workspace_id=workspace_id,
        user_id=user["id"],
        order_public_id=order_id,
        order_update=order_in,
        audit_logger=audit_logger,
    )
    await snapshot_repo.delete_for_date(workspace_id, datetime.now(UTC).date())
    account_cache = await _build_account_cache(account_service, workspace_id)
    return _order_response(order, account_cache)


@router.post(
    "/orders/bulk", response_model=list[InvestingOrderResponse], status_code=status.HTTP_201_CREATED
)
async def bulk_import_orders(
    payload: InvestingOrderBulkCreate,
    order_service: Annotated[InvestingOrderService, Depends(get_investing_order_service)],
    account_service: Annotated[AccountService, Depends(get_finance_account_service)],
    snapshot_repo: Annotated[PortfolioSnapshotRepository, Depends(get_investing_snapshot_repo)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    user: Annotated[dict, Depends(get_current_user)],
    audit_logger: Annotated[AuditLogger, Depends(get_audit_logger)],
    _role: Annotated[object, Depends(require_min_role("member"))],
):
    orders_in = [
        InvestingOrderCreate(
            account_id=payload.account_id,
            order_type=o.order_type,
            symbol=o.symbol,
            quantity=o.quantity,
            price_per_unit=o.price_per_unit,
            currency=o.currency,
            brokerage_fee=o.brokerage_fee,
            tax_amount=o.tax_amount,
            other_fees=o.other_fees,
            exchange_name=o.exchange_name,
            occurred_at=o.occurred_at,
            notes=o.notes,
        )
        for o in payload.orders
    ]
    created = await order_service.bulk_import_orders(
        workspace_id=workspace_id,
        user_id=user["id"],
        orders=orders_in,
        source_import_id=None,
        audit_logger=audit_logger,
    )
    await snapshot_repo.delete_for_date(workspace_id, datetime.now(UTC).date())
    account_cache = await _build_account_cache(account_service, workspace_id)
    return [_order_response(o, account_cache) for o in created]


def _corporate_action_response(
    action, account_cache: dict[int, tuple[uuid.UUID, str]]
) -> CorporateActionResponse:
    pub_id, name = account_cache.get(action.account_id, (uuid.UUID(int=0), "Unknown"))
    data = {
        "public_id": action.public_id,
        "account_id": pub_id,
        "account_name": name,
        "symbol": action.symbol,
        "action_type": action.action_type,
        "ratio_base": action.ratio_base,
        "ratio_quote": action.ratio_quote,
        "ex_date": action.ex_date,
        "notes": action.notes,
        "created_at": action.created_at,
    }
    return CorporateActionResponse.model_validate(data)


@router.post(
    "/corporate-actions",
    response_model=CorporateActionResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_corporate_action(
    action_in: CorporateActionCreate,
    order_service: Annotated[InvestingOrderService, Depends(get_investing_order_service)],
    account_service: Annotated[AccountService, Depends(get_finance_account_service)],
    snapshot_repo: Annotated[PortfolioSnapshotRepository, Depends(get_investing_snapshot_repo)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    user: Annotated[dict, Depends(get_current_user)],
    audit_logger: Annotated[AuditLogger, Depends(get_audit_logger)],
    _role: Annotated[object, Depends(require_min_role("member"))],
):
    action = await order_service.create_corporate_action(
        workspace_id=workspace_id,
        user_id=user["id"],
        action_in=action_in,
        audit_logger=audit_logger,
    )
    await snapshot_repo.delete_for_date(workspace_id, datetime.now(UTC).date())
    account_cache = await _build_account_cache(account_service, workspace_id)
    return _corporate_action_response(action, account_cache)


@router.get("/corporate-actions", response_model=PaginatedResponse[CorporateActionResponse])
async def list_corporate_actions(
    order_service: Annotated[InvestingOrderService, Depends(get_investing_order_service)],
    account_service: Annotated[AccountService, Depends(get_finance_account_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
    pagination: Annotated[PaginationParams, Depends()],
    symbol: str | None = None,
    account_id: uuid.UUID | None = None,
):
    account_internal_id: int | None = None
    if account_id is not None:
        account = await account_service.account_repository.get_by_public_id(
            workspace_id, account_id
        )
        if not account or account.id is None:
            return build_page([], 0, pagination)
        account_internal_id = account.id
    actions, total = await order_service.list_corporate_actions(
        workspace_id,
        pagination.limit,
        pagination.offset,
        symbol=symbol,
        account_id=account_internal_id,
    )
    if not actions:
        return build_page([], total, pagination)
    account_cache = await _build_account_cache(account_service, workspace_id)
    items = [_corporate_action_response(a, account_cache) for a in actions]
    return build_page(items, total, pagination)


@router.delete("/corporate-actions/{action_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_corporate_action(
    action_id: uuid.UUID,
    order_service: Annotated[InvestingOrderService, Depends(get_investing_order_service)],
    snapshot_repo: Annotated[PortfolioSnapshotRepository, Depends(get_investing_snapshot_repo)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    user: Annotated[dict, Depends(get_current_user)],
    audit_logger: Annotated[AuditLogger, Depends(get_audit_logger)],
    _role: Annotated[object, Depends(require_min_role("member"))],
):
    await order_service.delete_corporate_action(
        workspace_id=workspace_id,
        user_id=user["id"],
        action_public_id=action_id,
        audit_logger=audit_logger,
    )
    await snapshot_repo.delete_for_date(workspace_id, datetime.now(UTC).date())


def _dividend_response(dividend, account, credit_account=None) -> DividendResponse:
    return DividendResponse.model_validate({
        "public_id": dividend.public_id,
        "account_id": account.public_id,
        "account_name": account.name,
        "credit_account_id": credit_account.public_id if credit_account else None,
        "credit_account_name": credit_account.name if credit_account else None,
        "holding_id": None,
        "symbol": dividend.symbol,
        "income_type": dividend.income_type,
        "gross_amount": dividend.gross_amount,
        "tax_withheld": dividend.tax_withheld,
        "net_amount": dividend.net_amount,
        "currency": dividend.currency,
        "pay_date": dividend.pay_date,
        "external_ref": dividend.external_ref,
        "notes": dividend.notes,
        "created_at": dividend.created_at,
        "updated_at": dividend.updated_at,
    })


@router.post("/dividends", response_model=DividendResponse, status_code=status.HTTP_201_CREATED)
async def create_dividend(
    dividend_in: DividendCreate,
    dividend_service: Annotated[DividendService, Depends(get_investing_dividend_service)],
    account_repo: Annotated[AccountRepository, Depends(get_finance_account_repo)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    user: Annotated[dict, Depends(get_current_user)],
    audit_logger: Annotated[AuditLogger, Depends(get_audit_logger)],
    _role: Annotated[object, Depends(require_min_role("member"))],
):
    dividend, account = await dividend_service.create_dividend(
        workspace_id=workspace_id,
        user_id=user["id"],
        dividend_in=dividend_in,
        audit_logger=audit_logger,
    )
    credit_account = (
        await account_repo.get_by_id(workspace_id, dividend.credit_account_id)
        if dividend.credit_account_id
        else None
    )
    return _dividend_response(dividend, account, credit_account)


@router.get("/dividends", response_model=PaginatedResponse[DividendResponse])
async def list_dividends(
    dividend_service: Annotated[DividendService, Depends(get_investing_dividend_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
    pagination: Annotated[PaginationParams, Depends()],
    symbol: str | None = None,
    account_id: uuid.UUID | None = None,
):
    rows, total, accounts = await dividend_service.list_dividends(
        workspace_id, pagination.limit, pagination.offset, account_id=account_id, symbol=symbol
    )
    items = [
        _dividend_response(
            d,
            accounts[d.account_id],
            accounts.get(d.credit_account_id) if d.credit_account_id else None,
        )
        for d in rows
        if d.account_id in accounts
    ]
    return build_page(items, total, pagination)


@router.get("/dividends/history", response_model=DividendHistoryResponse)
async def get_dividend_history(
    performance_service: Annotated[PerformanceService, Depends(get_investing_performance_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
):
    return await performance_service.get_dividend_history(workspace_id)


@router.get("/dividends/{dividend_id}", response_model=DividendResponse)
async def get_dividend(
    dividend_id: uuid.UUID,
    dividend_service: Annotated[DividendService, Depends(get_investing_dividend_service)],
    account_repo: Annotated[AccountRepository, Depends(get_finance_account_repo)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
):
    dividend, account = await dividend_service.get_dividend(workspace_id, dividend_id)
    credit_account = (
        await account_repo.get_by_id(workspace_id, dividend.credit_account_id)
        if dividend.credit_account_id
        else None
    )
    return _dividend_response(dividend, account, credit_account)


@router.patch("/dividends/{dividend_id}", response_model=DividendResponse)
async def update_dividend(
    dividend_id: uuid.UUID,
    dividend_in: DividendUpdate,
    dividend_service: Annotated[DividendService, Depends(get_investing_dividend_service)],
    account_repo: Annotated[AccountRepository, Depends(get_finance_account_repo)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    user: Annotated[dict, Depends(get_current_user)],
    audit_logger: Annotated[AuditLogger, Depends(get_audit_logger)],
    _role: Annotated[object, Depends(require_min_role("member"))],
):
    dividend, account = await dividend_service.update_dividend(
        workspace_id=workspace_id,
        public_id=dividend_id,
        dividend_in=dividend_in,
        actor_id=user["id"],
        audit_logger=audit_logger,
    )
    credit_account = (
        await account_repo.get_by_id(workspace_id, dividend.credit_account_id)
        if dividend.credit_account_id
        else None
    )
    return _dividend_response(dividend, account, credit_account)


@router.delete("/dividends/{dividend_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_dividend(
    dividend_id: uuid.UUID,
    dividend_service: Annotated[DividendService, Depends(get_investing_dividend_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    user: Annotated[dict, Depends(get_current_user)],
    audit_logger: Annotated[AuditLogger, Depends(get_audit_logger)],
    _role: Annotated[object, Depends(require_min_role("member"))],
):
    await dividend_service.delete_dividend(
        workspace_id=workspace_id,
        public_id=dividend_id,
        actor_id=user["id"],
        audit_logger=audit_logger,
    )


def _holding_verification_response(
    verification, account_cache: dict[int, tuple[uuid.UUID, str]]
) -> HoldingVerificationResponse:
    pub_id, name = account_cache.get(verification.account_id, (uuid.UUID(int=0), "Unknown"))
    data = {
        "public_id": verification.public_id,
        "account_id": pub_id,
        "account_name": name,
        "source": verification.source,
        "statement_date": verification.statement_date,
        "match_count": verification.match_count,
        "quantity_drift_count": verification.quantity_drift_count,
        "missing_in_lifestack_count": verification.missing_in_lifestack_count,
        "missing_at_depository_count": verification.missing_at_depository_count,
        "report": verification.report_json,
        "created_at": verification.created_at,
    }
    return HoldingVerificationResponse.model_validate(data)


@router.get("/holding-verifications", response_model=PaginatedResponse[HoldingVerificationResponse])
async def list_holding_verifications(
    verification_repo: Annotated[
        HoldingVerificationRepository, Depends(get_investing_holding_verification_repo)
    ],
    account_service: Annotated[AccountService, Depends(get_finance_account_service)],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
    pagination: Annotated[PaginationParams, Depends()],
    account_id: uuid.UUID | None = None,
):
    """Depository-vs-Lifestack holdings verification history (spec-060).

    Written by Demat CAS import commits; read-only from this endpoint —
    there is no create/update/delete surface here beyond the import flow.
    """
    account_internal_id: int | None = None
    if account_id is not None:
        account = await account_service.account_repository.get_by_public_id(
            workspace_id, account_id
        )
        if not account or account.id is None:
            return build_page([], 0, pagination)
        account_internal_id = account.id
    verifications, total = await verification_repo.list_by_workspace(
        workspace_id,
        pagination.limit,
        pagination.offset,
        account_id=account_internal_id,
    )
    if not verifications:
        return build_page([], total, pagination)
    account_cache = await _build_account_cache(account_service, workspace_id)
    items = [_holding_verification_response(v, account_cache) for v in verifications]
    return build_page(items, total, pagination)


def _portfolio_report_item(report: PortfolioReportItem, include_payload: bool) -> dict[str, Any]:
    data = {
        "public_id": report.public_id,
        "as_of": report.as_of,
        "run_id": report.run_id,
        "theme_weights": report.theme_weights,
        "harvest_candidates": report.harvest_candidates,
        "lrs_headroom_inr": (
            str(report.lrs_headroom_inr) if report.lrs_headroom_inr is not None else None
        ),
        "tax_buckets": report.tax_buckets,
        "created_at": report.created_at,
    }
    if include_payload:
        data.update({
            "scalars_json": report.scalars_json,
            "foundation_json": report.foundation_json,
            "actions_md": report.actions_md,
        })
    return data


@router.get(
    "/portfolio-reports",
    response_model=PortfolioReportList,
    response_model_exclude_none=True,
)
async def list_portfolio_reports(
    portfolio_report_service: Annotated[
        PortfolioReportService, Depends(get_investing_portfolio_report_service)
    ],
    _user: Annotated[dict, Depends(get_current_user)],
    workspace_repo: Annotated[WorkspaceRepository, Depends(get_workspace_repo)],
    membership_repo: Annotated[MembershipRepository, Depends(get_membership_repo)],
    workspace_public_id: Annotated[
        uuid.UUID | None,
        Query(
            description="Workspace public ID (UUID). Defaults to current user's active workspace."
        ),
    ] = None,
    current_workspace_id: Annotated[int, Depends(get_current_workspace_id)] = None,
    from_date: date | None = Query(
        None, description="Filter reports with as_of on or after this ISO date (YYYY-MM-DD)."
    ),
    to_date: date | None = Query(
        None, description="Filter reports with as_of on or before this ISO date (YYYY-MM-DD)."
    ),
    limit: int = Query(20, ge=1, le=100, description="Max number of reports to return."),
    cursor: int | None = Query(
        None,
        ge=0,
        description="Offset cursor for pagination; skips that many newest-first rows before the page.",
    ),
    include_payload: bool = Query(
        False,
        description="Include the heavy payload columns (scalars_json, foundation_json, actions_md).",
    ),
):
    """List portfolio report history for the workspace, newest ``as_of`` first.

    Cursor-paginated (``cursor`` is the offset) with a total count so callers
    can verify no page was cut off. Mirrors the MCP tool ``list_portfolio_reports``:
    denormalised columns are always returned; ``scalars_json``,
    ``foundation_json`` and ``actions_md`` only with ``include_payload=true``.
    """
    # Resolve workspace: use provided public_id or fall back to current user's active workspace
    effective_workspace_id = current_workspace_id
    if workspace_public_id is not None:
        workspace = await workspace_repo.get_by_public_id(workspace_public_id)
        if workspace is None or workspace.id is None or not workspace.is_active:
            raise NotFoundError(detail="Workspace not found or is inactive")
        # An explicit workspace must be one the caller belongs to.
        if not await membership_repo.get_membership(workspace.id, _user["id"]):
            raise ForbiddenError(detail="Not a member of this workspace")
        effective_workspace_id = workspace.id

    items, total = await portfolio_report_service.list_reports(
        workspace_id=effective_workspace_id,
        from_date=from_date,
        to_date=to_date,
        limit=limit,
        cursor=cursor,
    )
    offset = cursor or 0
    next_cursor = offset + len(items) if offset + len(items) < total else None
    return PortfolioReportList(
        total=total,
        next_cursor=next_cursor,
        items=[
            PortfolioReportItem.model_validate(_portfolio_report_item(item, include_payload))
            for item in items
        ],
    )


@router.get(
    "/portfolio-reports/{public_id}",
    response_model=PortfolioReportItem,
    response_model_exclude_none=True,
)
async def get_portfolio_report(
    public_id: uuid.UUID,
    portfolio_report_service: Annotated[
        PortfolioReportService, Depends(get_investing_portfolio_report_service)
    ],
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    _user: Annotated[dict, Depends(get_current_user)],
    include_payload: bool = Query(
        False,
        description="Include the heavy payload columns (scalars_json, foundation_json, actions_md).",
    ),
):
    """Fetch one portfolio report by public_id (404 when not in this workspace)."""
    report = await portfolio_report_service.get_report(
        workspace_id=workspace_id, public_id=public_id
    )
    if report is None:
        raise NotFoundError(detail=f"No portfolio report {public_id} in this workspace")
    return PortfolioReportItem.model_validate(_portfolio_report_item(report, include_payload))


# ------------------------------------------------------ capital gains tax
# (spec-099)


def _tax_summary_response(estimate) -> TaxSummaryResponse:
    """Shape a TaxEstimate for the API."""
    buckets = {
        key: {
            "regime": str(bucket.regime),
            "section": bucket.section,
            "rate_pct": str(bucket.rate_pct),
            "gain_native": str(bucket.gain_native),
            "gain_inr": str(bucket.gain_inr),
            "fees_native": str(bucket.fees_native),
            "fees_inr": str(bucket.fees_inr),
            "exemption_applied": str(bucket.exemption_applied),
            "tax": str(bucket.tax),
            "sell_count": bucket.sell_count,
            "lot_count": bucket.lot_count,
            "set_off_inr": str(bucket.set_off_inr),
            "carry_forward_set_off_inr": str(bucket.carry_forward_set_off_inr),
            "taxable_inr": str(bucket.taxable_inr),
        }
        for key, bucket in estimate.buckets.items()
    }
    slab = None
    if estimate.slab is not None:
        slab = {
            "rate_pct": str(estimate.slab.rate_pct),
            "source": estimate.slab.source,
            "tax_regime": estimate.slab.tax_regime,
            "surcharge_pct": str(estimate.slab.surcharge_pct),
            "surcharge_source": estimate.slab.surcharge_source,
            "cess_pct": str(estimate.slab.cess_pct),
            "rebate_amount": str(estimate.slab.rebate_amount),
            "total_income_considered": str(estimate.slab.total_income_considered),
            "marginal_relief_applied": estimate.slab.marginal_relief_applied,
        }
    positions = [
        {
            "symbol": lot.symbol,
            "account_name": lot.account_name,
            "instrument_type": lot.instrument_type,
            "currency": lot.currency,
            "quantity": str(lot.quantity),
            "cost_per_unit": str(lot.cost_per_unit),
            "acquired_at": lot.acquired_at.isoformat(),
            "sold_at": lot.sold_at.isoformat(),
            "long_term_mark_date": lot.long_term_mark_date.isoformat(),
            "holding_months": lot.holding_months,
            "is_long_term": lot.is_long_term,
            "regime": str(lot.regime),
            "classified_by": lot.classified_by,
            "classification_detail": lot.classification_detail,
            "gain_native": str(lot.gain_native),
            "gain_inr": str(lot.gain_inr),
            "fees_native": str(lot.fees_native),
            "sale_price_per_unit": str(lot.sale_price_per_unit),
        }
        for lot in estimate.lots
    ]
    return TaxSummaryResponse(
        status=estimate.status,
        fy_label=estimate.fy_label,
        currency=estimate.currency,
        buckets=buckets,
        total_gain_inr=str(estimate.total_gain_inr),
        total_tax_inr=str(estimate.total_tax_inr),
        effective_rate_pct=str(estimate.effective_rate_pct),
        slab=slab,
        fx_rates=[f.as_dict() for f in estimate.fx_rates],
        positions=positions,
        assumptions=estimate.assumptions,
        disclaimers=estimate.disclaimers,
        reconciliation_failures=estimate.reconciliation_failures,
        missing_fx_rates=estimate.missing_fx_rates,
        message=estimate.message,
        unabsorbed_loss={k: str(v) for k, v in estimate.unabsorbed_loss.items()},
        set_off_steps=estimate.set_off_steps,
        carry_forward=estimate.carry_forward,
    )


@router.get("/tax/summary", response_model=TaxSummaryResponse)
async def get_tax_summary(
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    tax_service: Annotated[TaxService, Depends(get_investing_tax_service)],
    fy: str | None = None,
    account_id: str | None = None,
) -> TaxSummaryResponse:
    """Capital gains tax estimate for the workspace.

    This is an estimate, not a filing-ready liability. The response
    carries the assumptions (regime, slab derivation, FX rate and its
    source) so the caller can show them.
    """
    try:
        estimate = await tax_service.compute(workspace_id, fy=fy, account_id=account_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _tax_summary_response(estimate)


@router.get("/tax/regimes", response_model=list[TaxRegimeResponse])
async def list_tax_regimes(
    _user: Annotated[dict, Depends(get_current_user)],
) -> list[TaxRegimeResponse]:
    """The two capital-gains regimes, as data.

    The Tax tab renders its regime explanations from this so the copy
    lives in one place rather than being duplicated in the UI.
    """
    return [
        TaxRegimeResponse(
            key=str(spec.key),
            label=spec.label,
            description=spec.description,
            ltcg_holding_months=spec.ltcg_holding_months,
            stcg_section=spec.stcg_section,
            ltcg_section=spec.ltcg_section,
            ltcg_rate_pct=str(spec.ltcg_rate_pct),
            ltcg_exemption_inr=str(spec.ltcg_exemption_inr),
            stcg_is_flat=spec.stcg_is_flat,
            stcg_flat_rate_pct=(
                str(spec.stcg_flat_rate_pct) if spec.stcg_flat_rate_pct is not None else None
            ),
            cess_pct=str(spec.cess_pct),
        )
        for spec in REGIMES.values()
    ]


@router.get("/tax/profile", response_model=TaxProfileResponse)
async def get_tax_profile(
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    tax_service: Annotated[TaxService, Depends(get_investing_tax_service)],
) -> TaxProfileResponse:
    """The workspace's capital-gains tax configuration."""
    row = await tax_service.get_profile(workspace_id)
    return TaxProfileResponse(
        public_id=str(row.public_id),
        resident_status=row.resident_status,
        tax_regime=row.tax_regime,
        other_income=str(row.other_income),
        slab_override_pct=(
            str(row.slab_override_pct) if row.slab_override_pct is not None else None
        ),
        surcharge_override_pct=(
            str(row.surcharge_override_pct) if row.surcharge_override_pct is not None else None
        ),
        cess_pct=str(row.cess_pct),
        explicit_regime=row.explicit_regime,
        apply_carry_forward=bool(row.apply_carry_forward),
        fx_overrides=dict(row.fx_overrides or {}),
        notes=row.notes,
    )


@router.patch("/tax/profile", response_model=TaxProfileResponse)
async def update_tax_profile(
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    tax_service: Annotated[TaxService, Depends(get_investing_tax_service)],
    payload: TaxProfileUpdate,
) -> TaxProfileResponse:
    """Update the workspace's capital-gains tax configuration."""
    changes = payload.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(status_code=422, detail="No fields to update.")
    row = await tax_service.update_profile(workspace_id, changes)
    return TaxProfileResponse(
        public_id=str(row.public_id),
        resident_status=row.resident_status,
        tax_regime=row.tax_regime,
        other_income=str(row.other_income),
        slab_override_pct=(
            str(row.slab_override_pct) if row.slab_override_pct is not None else None
        ),
        surcharge_override_pct=(
            str(row.surcharge_override_pct) if row.surcharge_override_pct is not None else None
        ),
        cess_pct=str(row.cess_pct),
        explicit_regime=row.explicit_regime,
        apply_carry_forward=bool(row.apply_carry_forward),
        fx_overrides=dict(row.fx_overrides or {}),
        notes=row.notes,
    )


def _carry_forward_response(row) -> TaxLossCarryForwardResponse:
    return TaxLossCarryForwardResponse(
        public_id=str(row.public_id),
        applies_to_fy=row.applies_to_fy,
        arising_fy=row.arising_fy,
        term=row.term,
        amount_inr=str(row.amount_inr),
        note=row.note,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


@router.get("/tax/carry-forward", response_model=list[TaxLossCarryForwardResponse])
async def list_tax_carry_forward(
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    tax_service: Annotated[TaxService, Depends(get_investing_tax_service)],
    fy: str | None = None,
) -> list[TaxLossCarryForwardResponse]:
    """Losses brought into ``fy`` (default: the current FY), from the owner's filed return."""
    _fy, rows = await tax_service.list_carry_forward(workspace_id, fy)
    return [_carry_forward_response(row) for row in rows]


@router.post(
    "/tax/carry-forward",
    response_model=TaxLossCarryForwardResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_tax_carry_forward(
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    tax_service: Annotated[TaxService, Depends(get_investing_tax_service)],
    payload: TaxLossCarryForwardCreate,
) -> TaxLossCarryForwardResponse:
    """Record a brought-forward capital loss. 409 if that year/term is already recorded."""
    row = await tax_service.create_carry_forward(workspace_id, **payload.model_dump())
    return _carry_forward_response(row)


@router.patch("/tax/carry-forward/{public_id}", response_model=TaxLossCarryForwardResponse)
async def update_tax_carry_forward(
    public_id: uuid.UUID,
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    tax_service: Annotated[TaxService, Depends(get_investing_tax_service)],
    payload: TaxLossCarryForwardUpdate,
) -> TaxLossCarryForwardResponse:
    changes = payload.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(status_code=422, detail="No fields to update.")
    row = await tax_service.update_carry_forward(workspace_id, public_id, changes)
    return _carry_forward_response(row)


@router.delete("/tax/carry-forward/{public_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_tax_carry_forward(
    public_id: uuid.UUID,
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    tax_service: Annotated[TaxService, Depends(get_investing_tax_service)],
) -> None:
    await tax_service.delete_carry_forward(workspace_id, public_id)


router.include_router(tax_whatif_router)
router.include_router(theme_router)
