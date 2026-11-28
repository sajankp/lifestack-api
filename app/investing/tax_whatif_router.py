"""REST for the tax what-if tools (spec-114 T3): lots, simulate-sale and harvest-candidates.

Thin routers over ``TaxWhatIfService``: the response of each is exactly the MCP tool's, and a
rejected request carries the same machine ``code`` and message (``WhatIfError``), mapped to an HTTP
status. Everything here is read-only.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any, NoReturn

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from app.auth.dependencies import get_user_repo
from app.auth.repository import UserRepository
from app.core.dependencies import (
    get_current_user,
    get_current_workspace_id,
    get_investing_tax_whatif_service,
)
from app.core.exceptions import ConflictError, NotFoundError, ValidationError
from app.investing.tax_whatif_service import (
    TaxWhatIfService,
    WhatIfError,
    local_today,
    parse_decimal,
    parse_sale_date,
    resolve_zone,
)
from app.investing.tax_whatif_views import (
    harvest_response,
    lot_listing_response,
    opportunities_response,
    simulation_response,
    tax_dates_response,
)

router = APIRouter()

_NOT_FOUND = {"holding_not_found", "account_not_found"}
_CONFLICT = {"ambiguous_holding"}


def _raise(exc: WhatIfError) -> NoReturn:
    """A ``WhatIfError`` as an RFC 7807 error that keeps its code and details."""
    error_cls = (
        NotFoundError
        if exc.code in _NOT_FOUND
        else ConflictError
        if exc.code in _CONFLICT
        else ValidationError
    )
    raise error_cls(detail=exc.message, code=exc.code, **exc.details)


async def _timezone_name(user_repo: UserRepository, current_user: dict) -> str | None:
    user = await user_repo.get_by_id(current_user["id"])
    return user.timezone if user is not None and user.timezone else None


class SimulateSaleRequest(BaseModel):
    """What to sell. ``sale_date`` defaults to today and ``price`` to the latest stored price."""

    holding_id: str
    quantity: str
    sale_date: str | None = None
    price: str | None = None
    sell_fees: str = "0"
    account_id: str | None = None


@router.get("/tax/lots")
async def list_tax_lots(
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    current_user: Annotated[dict, Depends(get_current_user)],
    user_repo: Annotated[UserRepository, Depends(get_user_repo)],
    service: Annotated[TaxWhatIfService, Depends(get_investing_tax_whatif_service)],
    holding_id: str,
    account_id: str | None = None,
    limit: int = 200,
    offset: int = 0,
) -> dict[str, Any]:
    """A holding's open FIFO tax lots with their long-term countdown (same as the MCP tool).

    ``holding_id`` is a holding public id or a symbol (add ``account_id`` when a symbol is held in
    several accounts). Lots are paged: ``limit`` 1-500, ``offset`` >= 0.
    """
    if not 1 <= limit <= 500 or offset < 0:
        _raise(WhatIfError("invalid_page", "limit must be 1-500 and offset non-negative."))
    try:
        listing = await service.list_lots(
            workspace_id,
            holding_ref=holding_id,
            account_id=account_id,
            timezone_name=await _timezone_name(user_repo, current_user),
        )
    except WhatIfError as exc:
        _raise(exc)
    response = lot_listing_response(listing)
    total = len(response["lots"])
    response["lot_count"] = total
    response["lots"] = response["lots"][offset : offset + limit]
    response["offset"] = offset
    response["has_more"] = offset + limit < total
    return response


@router.post("/tax/simulate-sale")
async def simulate_tax_sale(
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    current_user: Annotated[dict, Depends(get_current_user)],
    user_repo: Annotated[UserRepository, Depends(get_user_repo)],
    service: Annotated[TaxWhatIfService, Depends(get_investing_tax_whatif_service)],
    payload: SimulateSaleRequest,
) -> dict[str, Any]:
    """Read-only: the capital-gains tax of selling ``quantity`` units (same as the MCP tool).

    Nothing is sold or changed. The tax is incremental: the financial year's estimate with the sale
    minus without it, on top of the gains already realised that year.
    """
    timezone_name = await _timezone_name(user_repo, current_user)
    try:
        qty = parse_decimal("qty", payload.quantity, allow_zero=False, max_places=8)
        price: Decimal | None = (
            parse_decimal("price", payload.price, allow_zero=True, max_places=8)
            if payload.price is not None
            else None
        )
        fees = parse_decimal("sell_fees", payload.sell_fees, allow_zero=True, max_places=4)
        zone = resolve_zone(timezone_name)
        sale_dt = parse_sale_date(
            payload.sale_date or local_today(zone, datetime.now(UTC)).isoformat(), zone
        )
        outcome = await service.simulate_sale(
            workspace_id,
            holding_ref=payload.holding_id,
            account_id=payload.account_id,
            qty=qty,
            sale_date=sale_dt,
            sale_price=price,
            sell_fees=fees,
            timezone_name=timezone_name,
        )
    except WhatIfError as exc:
        _raise(exc)
    return simulation_response(outcome)


@router.get("/tax/harvest-candidates")
async def list_harvest_candidates(
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    current_user: Annotated[dict, Depends(get_current_user)],
    user_repo: Annotated[UserRepository, Depends(get_user_repo)],
    service: Annotated[TaxWhatIfService, Depends(get_investing_tax_whatif_service)],
    stcg_rate_percent: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Read-only: unrealised-loss lots worth realising, best first (same as the MCP tool).

    Each lot is valued by the engine: the drop in this year's estimated tax if only that lot is
    sold now. A loss no gain can absorb saves nothing now and adds to the carry-forward.
    ``stcg_rate_percent`` (0-100) overrides the slab rate used for foreign short-term gains.
    """
    if not 1 <= limit <= 200:
        _raise(WhatIfError("invalid_page", "limit must be between 1 and 200."))
    stcg_value: Decimal | None = None
    try:
        if stcg_rate_percent is not None:
            stcg_value = parse_decimal("stcg_rate_percent", stcg_rate_percent, allow_zero=True)
            if stcg_value > 100:
                raise WhatIfError("invalid_number", "stcg_rate_percent must be between 0 and 100.")
    except WhatIfError as exc:
        _raise(exc)
    report = await service.harvest(
        workspace_id,
        stcg_rate_percent=stcg_value,
        timezone_name=await _timezone_name(user_repo, current_user),
    )
    return harvest_response(report, limit)


@router.get("/tax/opportunities")
async def list_tax_opportunities(
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    current_user: Annotated[dict, Depends(get_current_user)],
    user_repo: Annotated[UserRepository, Depends(get_user_repo)],
    service: Annotated[TaxWhatIfService, Depends(get_investing_tax_whatif_service)],
    limit: int = 10,
) -> dict[str, Any]:
    """Read-only "Ways to pay less": harvest a loss, wait for long-term, use the exemption.

    One list ranked by what each saves this financial year (later-year savings follow). Every figure
    is the engine's, on top of the year's realised gains, set-off and carry-forward. ``limit`` caps
    the harvest and wait lists (1-50).
    """
    if not 1 <= limit <= 50:
        _raise(WhatIfError("invalid_page", "limit must be between 1 and 50."))
    report = await service.opportunities(
        workspace_id,
        limit=limit,
        timezone_name=await _timezone_name(user_repo, current_user),
    )
    return opportunities_response(report)


@router.get("/tax/dates")
async def list_tax_dates(
    workspace_id: Annotated[int, Depends(get_current_workspace_id)],
    current_user: Annotated[dict, Depends(get_current_user)],
    user_repo: Annotated[UserRepository, Depends(get_user_repo)],
    service: Annotated[TaxWhatIfService, Depends(get_investing_tax_whatif_service)],
    horizon_days: int = 90,
) -> dict[str, Any]:
    """Read-only upcoming tax dates, nearest first.

    Advance-tax instalments (from the estimate), the 180-day mark on foreign sale proceeds not
    reinvested, lots turning long-term and ELSS-style lock-ins ending. ``horizon_days`` (1-365)
    bounds the last two. The same dates feed the morning briefing when due within 7 days.
    """
    if not 1 <= horizon_days <= 365:
        _raise(WhatIfError("invalid_number", "horizon_days must be between 1 and 365."))
    report = await service.tax_dates(
        workspace_id,
        horizon_days=horizon_days,
        timezone_name=await _timezone_name(user_repo, current_user),
    )
    return tax_dates_response(report)
