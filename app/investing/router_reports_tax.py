import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.core.dependencies import (
    get_current_user,
    get_current_workspace_id,
    get_investing_portfolio_report_service,
    get_investing_tax_service,
    get_membership_repo,
    get_workspace_repo,
)
from app.core.exceptions import ForbiddenError, NotFoundError
from app.investing.router_helpers import (
    _carry_forward_response,
    _portfolio_report_item,
    _tax_summary_response,
)
from app.investing.schemas import (
    PortfolioReportItem,
    PortfolioReportList,
)
from app.investing.service import (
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

router = APIRouter()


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
