import uuid
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, status

from app.core.audit import AuditLogger
from app.core.dependencies import (
    get_audit_logger,
    get_current_user,
    get_current_workspace_id,
    get_finance_account_repo,
    get_finance_account_service,
    get_investing_dividend_service,
    get_investing_holding_verification_repo,
    get_investing_order_service,
    get_investing_performance_service,
    get_investing_snapshot_repo,
    require_min_role,
)
from app.core.pagination import PaginatedResponse, PaginationParams, build_page
from app.finance.repository import AccountRepository
from app.finance.service import AccountService
from app.investing.order_service import InvestingOrderService
from app.investing.performance_service import PerformanceService
from app.investing.repository import HoldingVerificationRepository, PortfolioSnapshotRepository
from app.investing.router_helpers import (
    _build_account_cache,
    _corporate_action_response,
    _dividend_response,
    _holding_verification_response,
    _order_response,
)
from app.investing.schemas import (
    CorporateActionCreate,
    CorporateActionResponse,
    DividendCreate,
    DividendHistoryResponse,
    DividendResponse,
    DividendUpdate,
    HoldingVerificationResponse,
    InvestingOrderBulkCreate,
    InvestingOrderCreate,
    InvestingOrderResponse,
    InvestingOrderUpdate,
)
from app.investing.service import (
    DividendService,
)

router = APIRouter()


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
    account_id: uuid.UUID | None = None,
    sort_by: Literal["occurred_at", "symbol"] = "occurred_at",
    sort_dir: Literal["asc", "desc"] = "desc",
):
    account = (
        await account_service.account_repository.get_by_public_id(workspace_id, account_id)
        if account_id is not None
        else None
    )
    if account_id is not None and (account is None or account.id is None):
        return build_page([], 0, pagination)
    orders, total = await order_service.list_orders(
        workspace_id,
        pagination.limit,
        pagination.offset,
        symbol=symbol,
        account_id=account.id if account is not None else None,
        order_type=order_type,
        search=search,
        sort_by=sort_by,
        sort_dir=sort_dir,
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
    snapshot_repo: Annotated[PortfolioSnapshotRepository, Depends(get_investing_snapshot_repo)],
    _role: Annotated[object, Depends(require_min_role("member"))],
):
    await dividend_service.delete_dividend(
        workspace_id=workspace_id,
        public_id=dividend_id,
        actor_id=user["id"],
        audit_logger=audit_logger,
    )
    await snapshot_repo.delete_for_date(workspace_id, datetime.now(UTC).date())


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
