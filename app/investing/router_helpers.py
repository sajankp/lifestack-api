import uuid
from typing import Any

from app.finance.service import AccountService
from app.investing.schemas import (
    CorporateActionResponse,
    DividendResponse,
    HoldingVerificationResponse,
    InvestingOrderResponse,
    PortfolioReportItem,
)
from app.investing.tax_schemas import (
    TaxLossCarryForwardResponse,
    TaxSummaryResponse,
)


async def _build_account_cache(
    account_service: AccountService, workspace_id: int
) -> dict[int, tuple[uuid.UUID, str]]:
    accounts, _ = await account_service.list_accounts(workspace_id, limit=10000, offset=0)
    return {a.id: (a.public_id, a.name) for a in accounts if a.id is not None}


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
