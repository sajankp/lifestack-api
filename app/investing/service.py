"""Compatibility facade re-exporting investing domain services and price helpers."""

from app.investing.analytics_service import (
    ConstituentService,
    ExposureAnalyticsService,
    PortfolioReportService,
    RecordedPortfolioReport,
)
from app.investing.dividend_service import (
    _DIVIDEND_AUDIT_FIELDS,
    DividendService,
    _snapshot_dividend,
)
from app.investing.holding_service import (
    _CASH_BALANCE_AUDIT_FIELDS,
    _HOLDING_AUDIT_FIELDS,
    MONEY_QUANT,
    CashBalanceService,
    HoldingService,
    _snapshot_cash_balance,
    _snapshot_holding,
)
from app.investing.market_data_service import (
    InstrumentService,
    _fetch_all_amfi_navs,
    _fetch_nse_bhavcopy,
    _fetch_stock_price,
    _get_amfi_nav,
    _latest_completed_market_close,
    _latest_completed_nse_trading_day,
    _previous_weekday,
    fetch_yahoo_identity,
)

__all__ = [
    "_CASH_BALANCE_AUDIT_FIELDS",
    "_DIVIDEND_AUDIT_FIELDS",
    "_HOLDING_AUDIT_FIELDS",
    "CashBalanceService",
    "ConstituentService",
    "DividendService",
    "ExposureAnalyticsService",
    "HoldingService",
    "InstrumentService",
    "MONEY_QUANT",
    "PortfolioReportService",
    "RecordedPortfolioReport",
    "_fetch_all_amfi_navs",
    "_fetch_nse_bhavcopy",
    "_fetch_stock_price",
    "_get_amfi_nav",
    "_latest_completed_market_close",
    "_latest_completed_nse_trading_day",
    "_previous_weekday",
    "_snapshot_cash_balance",
    "_snapshot_dividend",
    "_snapshot_holding",
    "fetch_yahoo_identity",
]
