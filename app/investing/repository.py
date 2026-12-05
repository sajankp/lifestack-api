"""Compatibility barrel re-exporting investing repositories."""

from app.investing.holding_repository import (
    CashBalanceRepository,
    HoldingComplianceRepository,
    HoldingRepository,
)
from app.investing.instrument_repository import (
    CompanyRepository,
    InstrumentConstituentRepository,
    InstrumentRepository,
    ReferenceSecurityRepository,
    normalize_company_name,
)
from app.investing.market_repository import (
    DividendRepository,
    HoldingPriceRepository,
    PortfolioReportRepository,
    PortfolioSnapshotRepository,
)
from app.investing.order_repository import (
    _ORDER_WRITE_LOCK_NAMESPACE,
    CorporateActionRepository,
    HoldingVerificationRepository,
    InvestingOrderRepository,
    LotRepository,
)

__all__ = [
    "_ORDER_WRITE_LOCK_NAMESPACE",
    "CashBalanceRepository",
    "CompanyRepository",
    "CorporateActionRepository",
    "DividendRepository",
    "HoldingComplianceRepository",
    "HoldingPriceRepository",
    "HoldingRepository",
    "HoldingVerificationRepository",
    "InstrumentConstituentRepository",
    "InstrumentRepository",
    "InvestingOrderRepository",
    "LotRepository",
    "PortfolioReportRepository",
    "PortfolioSnapshotRepository",
    "ReferenceSecurityRepository",
    "normalize_company_name",
]
