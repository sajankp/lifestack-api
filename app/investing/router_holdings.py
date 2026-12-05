import uuid
from datetime import UTC, date, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status

from app.core.audit import AuditLogger
from app.core.dependencies import (
    get_audit_logger,
    get_current_user,
    get_current_workspace_id,
    get_finance_account_service,
    get_investing_analytics_service,
    get_investing_cash_balance_service,
    get_investing_constituent_service,
    get_investing_holding_compliance_service,
    get_investing_holding_service,
    get_investing_instrument_service,
    get_investing_performance_service,
    get_investing_return_metrics_service,
    get_investing_snapshot_repo,
    get_investing_summary_service,
    get_reference_resolve_service,
    require_min_role,
)
from app.core.exceptions import NotFoundError
from app.core.pagination import PaginatedResponse, PaginationParams, build_page
from app.finance.service import AccountService
from app.investing.compliance_service import HoldingComplianceService
from app.investing.performance_service import InvestingSummaryService, PerformanceService
from app.investing.reference_resolve_service import ReferenceResolveService
from app.investing.repository import PortfolioSnapshotRepository
from app.investing.return_metrics_service import ReturnMetricsService
from app.investing.router_helpers import (
    _build_account_cache,
)
from app.investing.schemas import (
    CashBalanceCreate,
    CashBalanceResponse,
    CashBalanceUpdate,
    ExposureAnalyticsResponse,
    HoldingComplianceResponse,
    HoldingComplianceUpsert,
    HoldingPriceBulkCreate,
    HoldingResponse,
    HoldingUpdate,
    InstrumentConstituentResponse,
    InstrumentConstituentUpsert,
    InstrumentCreate,
    InstrumentResponse,
    InstrumentUpdate,
    InvestingSummaryResponse,
    OverlapAnalyticsResponse,
    PerformanceHistoryResponse,
    PerformanceSummaryResponse,
    PortfolioAllocationResponse,
    PurificationEstimateResponse,
    ReferenceResolveResponse,
    ReferenceSecurityResponse,
    ReturnMetricsResponse,
)
from app.investing.service import (
    CashBalanceService,
    ConstituentService,
    ExposureAnalyticsService,
    HoldingService,
    InstrumentService,
)

router = APIRouter()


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
