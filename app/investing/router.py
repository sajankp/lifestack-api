"""Investing API router composition."""

from fastapi import APIRouter

from app.investing.router_helpers import _portfolio_report_item as _portfolio_report_item
from app.investing.router_holdings import router as holdings_router
from app.investing.router_orders import router as orders_router
from app.investing.router_reports_tax import router as reports_tax_router
from app.investing.tax_whatif_router import router as tax_whatif_router
from app.investing.theme_router import router as theme_router

router = APIRouter(prefix="/investing", tags=["investing"])
router.include_router(holdings_router)
router.include_router(orders_router)
router.include_router(reports_tax_router)
router.include_router(tax_whatif_router)
router.include_router(theme_router)
