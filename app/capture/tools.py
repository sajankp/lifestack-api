"""Capture and MCP shared tool orchestration."""

from sqlalchemy.ext.asyncio import AsyncSession

from app.capture.tools_common import (  # noqa: F401
    _SPENDING_ACCOUNT_TYPES,
    _normalize_name,
    _parse_due_datetime,
    _parse_due_time,
    _parse_occurred_at,
    _round_money,
    _safe_timezone,
    _tool_error_message,
)
from app.capture.tools_finance import FinanceToolsMixin
from app.capture.tools_health import HealthToolsMixin
from app.capture.tools_spending import SpendingToolsMixin
from app.capture.tools_todo import TodoToolsMixin
from app.core.audit import AuditLogger
from app.finance.repository import (
    AccountRepository,
    CapitalTransferRepository,
    CurrencyRepository,
    FinanceSettingRepository,
    FxRateRepository,
)
from app.finance.service import CapitalTransferService, FxRateService
from app.health.measurements.service import MeasurementService
from app.health.repository import (
    MedicationEventRepository,
    MedicationRepository,
)
from app.health.service import HealthService
from app.investing.performance_service import InvestingSummaryService
from app.investing.repository import (
    CashBalanceRepository,
    DividendRepository,
    HoldingPriceRepository,
    HoldingRepository,
    PortfolioSnapshotRepository,
)
from app.investing.service import DividendService
from app.spending.repository import CategoryRepository, TagRepository, TransactionRepository
from app.spending.service import CategoryService, TagService, TransactionService
from app.todo.repository import TodoRepository
from app.todo.service import TodoService


class AgentTools(
    TodoToolsMixin,
    SpendingToolsMixin,
    FinanceToolsMixin,
    HealthToolsMixin,
):
    def __init__(
        self,
        session: AsyncSession,
        user_id: int,
        workspace_id: int,
        user_timezone: str = "UTC",
        source_channel: str = "voice_agent",
    ):
        self.session = session
        self.user_id = user_id
        self.workspace_id = workspace_id
        self.user_timezone = user_timezone
        self.source_channel = source_channel

        # Instantiate repositories and services directly with session
        self.todo_repo = TodoRepository(session)
        self.todo_service = TodoService(self.todo_repo)

        self.account_repo = AccountRepository(session)
        self.tx_repo = TransactionRepository(session)
        self.cat_repo = CategoryRepository(session)
        self.tag_repo = TagRepository(session)
        self.setting_repo = FinanceSettingRepository(session)
        self.currency_repo = CurrencyRepository(session)
        self.fx_rate_repo = FxRateRepository(session)
        self.fx_service = FxRateService(self.fx_rate_repo, self.currency_repo)

        self.tx_service = TransactionService(
            self.tx_repo, self.cat_repo, self.account_repo, self.setting_repo, self.tag_repo
        )
        self.category_service = CategoryService(self.cat_repo)
        self.tag_service = TagService(self.tag_repo)

        self.holding_repo = HoldingRepository(session)
        self.cash_balance_repo = CashBalanceRepository(session)
        self.holding_price_repo = HoldingPriceRepository(session)
        self.snapshot_repo = PortfolioSnapshotRepository(session)
        self.dividend_repo = DividendRepository(session)

        self.transfer_repo = CapitalTransferRepository(session)
        self.transfer_service = CapitalTransferService(
            self.transfer_repo,
            self.account_repo,
            self.currency_repo,
            self.cash_balance_repo,
        )
        self.dividend_service = DividendService(
            self.dividend_repo,
            self.cash_balance_repo,
            self.account_repo,
            self.holding_repo,
            self.currency_repo,
        )

        # Investing summary service
        self.summary_service = InvestingSummaryService(
            self.holding_repo,
            self.cash_balance_repo,
            self.setting_repo,
            self.fx_rate_repo,
            self.holding_price_repo,
            self.snapshot_repo,
            self.account_repo,
        )

        self.medication_repo = MedicationRepository(session)
        self.medication_event_repo = MedicationEventRepository(session)
        self.health_service = HealthService(
            self.medication_repo,
            self.medication_event_repo,
            MeasurementService.from_session(session),
        )

        self.audit_logger = AuditLogger(session)
