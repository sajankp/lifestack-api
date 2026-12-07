from typing import Annotated

from fastapi import Depends, Request
from slowapi import Limiter
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.workflows import (
    DashboardSummaryWorkflow,
    MorningBriefingWorkflow,
    UserRegistrationWorkflow,
)
from app.auth.dependencies import get_auth_service as get_auth_service
from app.auth.dependencies import get_auth_session_repo as get_auth_session_repo
from app.auth.dependencies import get_current_user as get_current_user
from app.auth.dependencies import get_current_user_optional as get_current_user_optional
from app.auth.dependencies import get_user_repo as get_user_repo
from app.auth.repository import UserRepository
from app.auth.service import AuthService
from app.config import settings
from app.core.audit import AuditLogger
from app.core.cache import ResponseCache
from app.core.database.postgres import get_db_session
from app.core.exceptions import ForbiddenError
from app.exports.repository import ExportRepository
from app.exports.service import ExportService
from app.finance.activity_service import ActivityFeedService
from app.finance.lrs_service import LrsService
from app.finance.period_change import PeriodChangeService
from app.finance.repository import (
    AccountRepository,
    CapitalTransferRepository,
    CurrencyRepository,
    FinanceSettingRepository,
    FxRateRepository,
    NetWorthSnapshotRepository,
    PeriodChangeRepository,
)
from app.finance.service import (
    AccountService,
    CapitalTransferService,
    CurrencyService,
    FinanceSettingService,
    FxRateService,
    NetWorthService,
)
from app.finance.statement_service import StatementService
from app.health.measurements.service import MeasurementService
from app.health.repository import MedicationEventRepository, MedicationRepository
from app.health.service import HealthService
from app.imports.repository import ImportRepository
from app.imports.service import ImportService
from app.investing.compliance_service import HoldingComplianceService
from app.investing.order_service import InvestingOrderService
from app.investing.performance_service import InvestingSummaryService, PerformanceService
from app.investing.reference_resolve_service import ReferenceResolveService
from app.investing.repository import (
    CashBalanceRepository,
    CompanyRepository,
    CorporateActionRepository,
    DividendRepository,
    HoldingComplianceRepository,
    HoldingPriceRepository,
    HoldingRepository,
    HoldingVerificationRepository,
    InstrumentConstituentRepository,
    InstrumentRepository,
    InvestingOrderRepository,
    LotRepository,
    PortfolioSnapshotRepository,
    ReferenceSecurityRepository,
)
from app.investing.return_metrics_service import ReturnMetricsService
from app.investing.service import (
    CashBalanceService,
    ConstituentService,
    DividendService,
    ExposureAnalyticsService,
    HoldingService,
    InstrumentService,
    PortfolioReportService,
)
from app.investing.tax_service import TaxService
from app.investing.tax_whatif_service import TaxWhatIfService
from app.investing.theme_repository import (
    HoldingThemeTagRepository,
    LatestConstituentSnapshotRepository,
    SectorThemeMapRepository,
)
from app.investing.theme_service import (
    HoldingThemeTagService,
    SectorThemeMapService,
    ThemeExposureService,
)
from app.notifications.repository import NotificationRepository, PushSubscriptionRepository
from app.notifications.service import NotificationService, PushSubscriptionService
from app.platform.repository import MembershipRepository, WorkspaceRepository
from app.platform.service import WorkspaceService
from app.spending.repository import (
    BudgetRepository,
    CategoryGroupRepository,
    CategoryRepository,
    KpiRepository,
    RecurringTransactionRepository,
    TagRepository,
    TransactionRepository,
)
from app.spending.service import (
    BudgetService,
    CategoryGroupService,
    CategoryService,
    KpiService,
    RecurringTransactionService,
    TagService,
    TransactionService,
)
from app.summaries.repository import (
    MonthlySummaryRepository,
    WeeklySummaryRepository,
    WorkspaceSummarySettingRepository,
)
from app.summaries.service import (
    MonthlySummaryService,
    SummarySettingsService,
    WeeklySummaryService,
)
from app.todo.repository import TodoRepository
from app.todo.service import TodoService


def get_client_ip(request: Request) -> str:
    """Resolve the real client IP address checking TRUSTED_PROXIES."""
    client_host = request.client.host if request.client else None
    if not client_host:
        return "unknown"

    if client_host in settings.TRUSTED_PROXIES:
        xff = request.headers.get("x-forwarded-for")
        if xff:
            ips = [ip.strip() for ip in xff.split(",")]
            if ips:
                return ips[0]
    return client_host


def _rate_limit_key_func(request: Request) -> str:
    """Use authenticated user ID when available, fall back to IP."""
    if hasattr(request.state, "user_id") and request.state.user_id:
        return f"user:{request.state.user_id}"
    return get_client_ip(request)


limiter = Limiter(
    key_func=_rate_limit_key_func,
    storage_uri=settings.RATE_LIMIT_STORAGE_URI,
    enabled=settings.RATE_LIMIT_ENABLED,
)

response_cache = ResponseCache(settings.REDIS_URL, settings.ENABLE_RESPONSE_CACHE)


async def get_response_cache() -> ResponseCache:
    return response_cache


async def get_audit_logger(session: AsyncSession = Depends(get_db_session)) -> AuditLogger:
    return AuditLogger(session)


async def get_current_user_timezone(
    current_user: Annotated[dict, Depends(get_current_user)],
    user_repo: Annotated[UserRepository, Depends(get_user_repo)],
) -> str | None:
    """Resolve the signed-in user's configured IANA timezone via core dependencies."""
    user = await user_repo.get_by_id(current_user["id"])
    return user.timezone if user is not None and user.timezone else None


# ---------------------------------------------------------------------------
# Todo
# ---------------------------------------------------------------------------


async def get_todo_repo(session: AsyncSession = Depends(get_db_session)) -> TodoRepository:
    return TodoRepository(session)


async def get_todo_service(repo: TodoRepository = Depends(get_todo_repo)) -> TodoService:
    return TodoService(repo)


# ---------------------------------------------------------------------------
# Health (spec-069)
# ---------------------------------------------------------------------------


async def get_medication_repo(
    session: AsyncSession = Depends(get_db_session),
) -> MedicationRepository:
    return MedicationRepository(session)


async def get_medication_event_repo(
    session: AsyncSession = Depends(get_db_session),
) -> MedicationEventRepository:
    return MedicationEventRepository(session)


async def get_measurement_service(
    session: AsyncSession = Depends(get_db_session),
) -> MeasurementService:
    return MeasurementService.from_session(session)


async def get_health_service(
    medication_repo: MedicationRepository = Depends(get_medication_repo),
    event_repo: MedicationEventRepository = Depends(get_medication_event_repo),
    measurements: MeasurementService = Depends(get_measurement_service),
) -> HealthService:
    return HealthService(medication_repo, event_repo, measurements)


# ---------------------------------------------------------------------------
# Platform (workspaces)
# ---------------------------------------------------------------------------


async def get_workspace_repo(
    session: AsyncSession = Depends(get_db_session),
) -> WorkspaceRepository:
    return WorkspaceRepository(session)


async def get_membership_repo(
    session: AsyncSession = Depends(get_db_session),
) -> MembershipRepository:
    return MembershipRepository(session)


async def get_workspace_service(
    workspace_repo: WorkspaceRepository = Depends(get_workspace_repo),
    membership_repo: MembershipRepository = Depends(get_membership_repo),
) -> WorkspaceService:
    return WorkspaceService(workspace_repo, membership_repo)


# ---------------------------------------------------------------------------
# Spending  (must be defined BEFORE get_current_workspace_id and
# get_user_registration_workflow)
# ---------------------------------------------------------------------------


async def get_category_repo(
    session: AsyncSession = Depends(get_db_session),
) -> CategoryRepository:
    return CategoryRepository(session)


async def get_category_group_repo(
    session: AsyncSession = Depends(get_db_session),
) -> CategoryGroupRepository:
    return CategoryGroupRepository(session)


async def get_transaction_repo(
    session: AsyncSession = Depends(get_db_session),
) -> TransactionRepository:
    return TransactionRepository(session)


async def get_tag_repo(
    session: AsyncSession = Depends(get_db_session),
) -> TagRepository:
    return TagRepository(session)


async def get_budget_repo(
    session: AsyncSession = Depends(get_db_session),
) -> BudgetRepository:
    return BudgetRepository(session)


async def get_recurring_repo(
    session: AsyncSession = Depends(get_db_session),
) -> RecurringTransactionRepository:
    return RecurringTransactionRepository(session)


async def get_kpi_repo(
    session: AsyncSession = Depends(get_db_session),
) -> KpiRepository:
    return KpiRepository(session)


async def get_spending_category_service(
    repo: CategoryRepository = Depends(get_category_repo),
    budget_repo: BudgetRepository = Depends(get_budget_repo),
    group_repo: CategoryGroupRepository = Depends(get_category_group_repo),
    session: AsyncSession = Depends(get_db_session),
) -> CategoryService:
    return CategoryService(repo, budget_repo, group_repo, session)


async def get_spending_category_group_service(
    group_repo: CategoryGroupRepository = Depends(get_category_group_repo),
    budget_repo: BudgetRepository = Depends(get_budget_repo),
    category_repo: CategoryRepository = Depends(get_category_repo),
) -> CategoryGroupService:
    return CategoryGroupService(group_repo, budget_repo, category_repo)


async def get_spending_transaction_service(
    tx_repo: TransactionRepository = Depends(get_transaction_repo),
    cat_repo: CategoryRepository = Depends(get_category_repo),
    session: AsyncSession = Depends(get_db_session),
    tag_repo: TagRepository = Depends(get_tag_repo),
) -> TransactionService:
    account_repo = AccountRepository(session)
    setting_repo = FinanceSettingRepository(session)
    return TransactionService(tx_repo, cat_repo, account_repo, setting_repo, tag_repo)


async def get_spending_tag_service(
    tag_repo: TagRepository = Depends(get_tag_repo),
) -> TagService:
    return TagService(tag_repo)


async def get_spending_budget_service(
    budget_repo: BudgetRepository = Depends(get_budget_repo),
    cat_repo: CategoryRepository = Depends(get_category_repo),
    group_repo: CategoryGroupRepository = Depends(get_category_group_repo),
) -> BudgetService:
    return BudgetService(budget_repo, cat_repo, group_repo)


async def get_spending_kpi_service(
    kpi_repo: KpiRepository = Depends(get_kpi_repo),
    cat_repo: CategoryRepository = Depends(get_category_repo),
    group_repo: CategoryGroupRepository = Depends(get_category_group_repo),
    tx_repo: TransactionRepository = Depends(get_transaction_repo),
    session: AsyncSession = Depends(get_db_session),
) -> KpiService:
    account_repo = AccountRepository(session)
    return KpiService(kpi_repo, cat_repo, group_repo, account_repo, tx_repo)


async def get_spending_recurring_service(
    recurring_repo: RecurringTransactionRepository = Depends(get_recurring_repo),
    tx_repo: TransactionRepository = Depends(get_transaction_repo),
    cat_repo: CategoryRepository = Depends(get_category_repo),
    session: AsyncSession = Depends(get_db_session),
) -> RecurringTransactionService:
    account_repo = AccountRepository(session)
    setting_repo = FinanceSettingRepository(session)
    return RecurringTransactionService(
        recurring_repo, tx_repo, cat_repo, account_repo, setting_repo
    )


# ---------------------------------------------------------------------------
# Investing
# ---------------------------------------------------------------------------


async def get_investing_holding_repo(
    session: AsyncSession = Depends(get_db_session),
) -> HoldingRepository:
    return HoldingRepository(session)


async def get_investing_cash_balance_repo(
    session: AsyncSession = Depends(get_db_session),
) -> CashBalanceRepository:
    return CashBalanceRepository(session)


async def get_investing_dividend_repo(
    session: AsyncSession = Depends(get_db_session),
) -> DividendRepository:
    return DividendRepository(session)


async def get_investing_instrument_repo(
    session: AsyncSession = Depends(get_db_session),
) -> InstrumentRepository:
    return InstrumentRepository(session)


async def get_investing_company_repo(
    session: AsyncSession = Depends(get_db_session),
) -> CompanyRepository:
    return CompanyRepository(session)


async def get_reference_security_repo(
    session: AsyncSession = Depends(get_db_session),
) -> ReferenceSecurityRepository:
    return ReferenceSecurityRepository(session)


async def get_reference_resolve_service(
    reference_repo: ReferenceSecurityRepository = Depends(get_reference_security_repo),
) -> ReferenceResolveService:
    return ReferenceResolveService(reference_repo)


async def get_investing_constituent_repo(
    session: AsyncSession = Depends(get_db_session),
) -> InstrumentConstituentRepository:
    return InstrumentConstituentRepository(session)


async def get_investing_holding_price_repo(
    session: AsyncSession = Depends(get_db_session),
) -> HoldingPriceRepository:
    return HoldingPriceRepository(session)


async def get_investing_snapshot_repo(
    session: AsyncSession = Depends(get_db_session),
) -> PortfolioSnapshotRepository:
    return PortfolioSnapshotRepository(session)


async def get_finance_setting_repo(
    session: AsyncSession = Depends(get_db_session),
) -> FinanceSettingRepository:
    return FinanceSettingRepository(session)


async def get_finance_fx_rate_repo(
    session: AsyncSession = Depends(get_db_session),
) -> FxRateRepository:
    return FxRateRepository(session)


async def get_finance_transfer_repo(
    session: AsyncSession = Depends(get_db_session),
) -> CapitalTransferRepository:
    return CapitalTransferRepository(session)


async def get_finance_currency_repo(
    session: AsyncSession = Depends(get_db_session),
) -> CurrencyRepository:
    return CurrencyRepository(session)


async def get_finance_account_repo(
    session: AsyncSession = Depends(get_db_session),
) -> AccountRepository:
    return AccountRepository(session)


async def get_finance_activity_feed_service(
    session: AsyncSession = Depends(get_db_session),
    account_repo: AccountRepository = Depends(get_finance_account_repo),
) -> ActivityFeedService:
    return ActivityFeedService(session, account_repo)


async def get_investing_order_repo(
    session: AsyncSession = Depends(get_db_session),
) -> InvestingOrderRepository:
    return InvestingOrderRepository(session)


async def get_investing_holding_service(
    repo: HoldingRepository = Depends(get_investing_holding_repo),
    instrument_repo: InstrumentRepository = Depends(get_investing_instrument_repo),
    company_repo: CompanyRepository = Depends(get_investing_company_repo),
    account_repo: AccountRepository = Depends(get_finance_account_repo),
    currency_repo: CurrencyRepository = Depends(get_finance_currency_repo),
    holding_price_repo: HoldingPriceRepository = Depends(get_investing_holding_price_repo),
    order_repo: InvestingOrderRepository = Depends(get_investing_order_repo),
) -> HoldingService:
    return HoldingService(
        repo,
        instrument_repo,
        company_repo,
        account_repo,
        currency_repo,
        holding_price_repo,
        order_repo,
    )


async def get_investing_holding_compliance_repo(
    session: AsyncSession = Depends(get_db_session),
) -> HoldingComplianceRepository:
    return HoldingComplianceRepository(session)


async def get_investing_holding_compliance_service(
    holding_repo: HoldingRepository = Depends(get_investing_holding_repo),
    compliance_repo: HoldingComplianceRepository = Depends(get_investing_holding_compliance_repo),
    dividend_repo: DividendRepository = Depends(get_investing_dividend_repo),
) -> HoldingComplianceService:
    return HoldingComplianceService(holding_repo, compliance_repo, dividend_repo)


async def get_investing_cash_balance_service(
    repo: CashBalanceRepository = Depends(get_investing_cash_balance_repo),
    account_repo: AccountRepository = Depends(get_finance_account_repo),
    currency_repo: CurrencyRepository = Depends(get_finance_currency_repo),
) -> CashBalanceService:
    return CashBalanceService(repo, account_repo, currency_repo)


async def get_investing_dividend_service(
    repo: DividendRepository = Depends(get_investing_dividend_repo),
    cash_balance_repo: CashBalanceRepository = Depends(get_investing_cash_balance_repo),
    account_repo: AccountRepository = Depends(get_finance_account_repo),
    holding_repo: HoldingRepository = Depends(get_investing_holding_repo),
    currency_repo: CurrencyRepository = Depends(get_finance_currency_repo),
    transaction_repo: TransactionRepository = Depends(get_transaction_repo),
    category_repo: CategoryRepository = Depends(get_category_repo),
) -> DividendService:
    return DividendService(
        repo,
        cash_balance_repo,
        account_repo,
        holding_repo,
        currency_repo,
        transaction_repo,
        category_repo,
    )


async def get_investing_portfolio_report_service(
    session: AsyncSession = Depends(get_db_session),
) -> PortfolioReportService:
    return PortfolioReportService(session=session)


async def get_investing_summary_service(
    holding_repo: HoldingRepository = Depends(get_investing_holding_repo),
    cash_repo: CashBalanceRepository = Depends(get_investing_cash_balance_repo),
    finance_setting_repo: FinanceSettingRepository = Depends(get_finance_setting_repo),
    fx_rate_repo: FxRateRepository = Depends(get_finance_fx_rate_repo),
    holding_price_repo: HoldingPriceRepository = Depends(get_investing_holding_price_repo),
    snapshot_repo: PortfolioSnapshotRepository = Depends(get_investing_snapshot_repo),
    account_repo: AccountRepository = Depends(get_finance_account_repo),
) -> InvestingSummaryService:
    return InvestingSummaryService(
        holding_repo,
        cash_repo,
        finance_setting_repo,
        fx_rate_repo,
        holding_price_repo,
        snapshot_repo,
        account_repo,
    )


async def get_investing_instrument_service(
    instrument_repo: InstrumentRepository = Depends(get_investing_instrument_repo),
    company_repo: CompanyRepository = Depends(get_investing_company_repo),
) -> InstrumentService:
    return InstrumentService(instrument_repo, company_repo)


async def get_investing_constituent_service(
    instrument_repo: InstrumentRepository = Depends(get_investing_instrument_repo),
    company_repo: CompanyRepository = Depends(get_investing_company_repo),
    constituent_repo: InstrumentConstituentRepository = Depends(get_investing_constituent_repo),
) -> ConstituentService:
    return ConstituentService(instrument_repo, company_repo, constituent_repo)


async def get_investing_analytics_service(
    holding_repo: HoldingRepository = Depends(get_investing_holding_repo),
    instrument_repo: InstrumentRepository = Depends(get_investing_instrument_repo),
    company_repo: CompanyRepository = Depends(get_investing_company_repo),
    constituent_repo: InstrumentConstituentRepository = Depends(get_investing_constituent_repo),
    holding_price_repo: HoldingPriceRepository = Depends(get_investing_holding_price_repo),
    finance_setting_repo: FinanceSettingRepository = Depends(get_finance_setting_repo),
    fx_rate_repo: FxRateRepository = Depends(get_finance_fx_rate_repo),
) -> ExposureAnalyticsService:
    return ExposureAnalyticsService(
        holding_repo,
        instrument_repo,
        company_repo,
        constituent_repo,
        holding_price_repo,
        finance_setting_repo,
        fx_rate_repo,
    )


async def get_investing_performance_service(
    holding_repo: HoldingRepository = Depends(get_investing_holding_repo),
    cash_repo: CashBalanceRepository = Depends(get_investing_cash_balance_repo),
    holding_price_repo: HoldingPriceRepository = Depends(get_investing_holding_price_repo),
    snapshot_repo: PortfolioSnapshotRepository = Depends(get_investing_snapshot_repo),
    finance_setting_repo: FinanceSettingRepository = Depends(get_finance_setting_repo),
    fx_rate_repo: FxRateRepository = Depends(get_finance_fx_rate_repo),
    instrument_repo: InstrumentRepository = Depends(get_investing_instrument_repo),
    account_repo: AccountRepository = Depends(get_finance_account_repo),
    analytics_service: ExposureAnalyticsService = Depends(get_investing_analytics_service),
) -> PerformanceService:
    return PerformanceService(
        holding_repo,
        cash_repo,
        holding_price_repo,
        snapshot_repo,
        finance_setting_repo,
        fx_rate_repo,
        instrument_repo,
        account_repo,
        analytics_service,
    )


async def get_investing_tax_service(
    session: AsyncSession = Depends(get_db_session),
    order_repo: InvestingOrderRepository = Depends(get_investing_order_repo),
    reference_repo: ReferenceSecurityRepository = Depends(get_reference_security_repo),
    account_repo: AccountRepository = Depends(get_finance_account_repo),
    instrument_repo: InstrumentRepository = Depends(get_investing_instrument_repo),
    fx_rate_repo: FxRateRepository = Depends(get_finance_fx_rate_repo),
) -> TaxService:
    return TaxService(
        session=session,
        order_repository=order_repo,
        reference_repository=reference_repo,
        account_repository=account_repo,
        instrument_repository=instrument_repo,
        fx_rate_repository=fx_rate_repo,
    )


async def get_investing_lot_repo(
    session: AsyncSession = Depends(get_db_session),
) -> LotRepository:
    return LotRepository(session)


async def get_investing_tax_whatif_service(
    tax_service: TaxService = Depends(get_investing_tax_service),
    holding_repo: HoldingRepository = Depends(get_investing_holding_repo),
    lot_repo: LotRepository = Depends(get_investing_lot_repo),
    price_repo: HoldingPriceRepository = Depends(get_investing_holding_price_repo),
) -> TaxWhatIfService:
    return TaxWhatIfService(tax_service, holding_repo, lot_repo, price_repo)


async def get_investing_corporate_action_repo(
    session: AsyncSession = Depends(get_db_session),
) -> CorporateActionRepository:
    return CorporateActionRepository(session)


async def get_investing_holding_verification_repo(
    session: AsyncSession = Depends(get_db_session),
) -> HoldingVerificationRepository:
    return HoldingVerificationRepository(session)


async def get_investing_order_service(
    order_repo: InvestingOrderRepository = Depends(get_investing_order_repo),
    holding_repo: HoldingRepository = Depends(get_investing_holding_repo),
    cash_balance_repo: CashBalanceRepository = Depends(get_investing_cash_balance_repo),
    account_repo: AccountRepository = Depends(get_finance_account_repo),
    currency_repo: CurrencyRepository = Depends(get_finance_currency_repo),
    instrument_service: InstrumentService = Depends(get_investing_instrument_service),
    lot_repo: LotRepository = Depends(get_investing_lot_repo),
    corporate_action_repo: CorporateActionRepository = Depends(get_investing_corporate_action_repo),
) -> InvestingOrderService:
    return InvestingOrderService(
        order_repo,
        holding_repo,
        cash_balance_repo,
        account_repo,
        currency_repo,
        instrument_service,
        lot_repo,
        corporate_action_repo,
    )


# ---------------------------------------------------------------------------
# Imports
# ---------------------------------------------------------------------------


async def get_import_repo(
    session: AsyncSession = Depends(get_db_session),
) -> ImportRepository:
    return ImportRepository(session)


# ---------------------------------------------------------------------------
# Finance references
# ---------------------------------------------------------------------------


async def get_finance_currency_service(
    repo: CurrencyRepository = Depends(get_finance_currency_repo),
) -> CurrencyService:
    return CurrencyService(repo)


async def get_finance_account_service(
    account_repo: AccountRepository = Depends(get_finance_account_repo),
    currency_repo: CurrencyRepository = Depends(get_finance_currency_repo),
    setting_repo: FinanceSettingRepository = Depends(get_finance_setting_repo),
) -> AccountService:
    return AccountService(account_repo, currency_repo, setting_repo)


async def get_finance_statement_service(
    session: AsyncSession = Depends(get_db_session),
) -> StatementService:
    return StatementService(session)


async def get_finance_setting_service(
    setting_repo: FinanceSettingRepository = Depends(get_finance_setting_repo),
    currency_repo: CurrencyRepository = Depends(get_finance_currency_repo),
    account_repo: AccountRepository = Depends(get_finance_account_repo),
) -> FinanceSettingService:
    return FinanceSettingService(setting_repo, currency_repo, account_repo)


async def get_finance_fx_rate_service(
    fx_repo: FxRateRepository = Depends(get_finance_fx_rate_repo),
    currency_repo: CurrencyRepository = Depends(get_finance_currency_repo),
) -> FxRateService:
    return FxRateService(fx_repo, currency_repo)


async def get_finance_lrs_service(
    transfer_repo: CapitalTransferRepository = Depends(get_finance_transfer_repo),
    fx_rate_repo: FxRateRepository = Depends(get_finance_fx_rate_repo),
) -> LrsService:
    return LrsService(transfer_repo, fx_rate_repo)


async def get_finance_transfer_service(
    transfer_repo: CapitalTransferRepository = Depends(get_finance_transfer_repo),
    account_repo: AccountRepository = Depends(get_finance_account_repo),
    currency_repo: CurrencyRepository = Depends(get_finance_currency_repo),
    cash_balance_repo: CashBalanceRepository = Depends(get_investing_cash_balance_repo),
) -> CapitalTransferService:
    return CapitalTransferService(transfer_repo, account_repo, currency_repo, cash_balance_repo)


async def get_finance_net_worth_snapshot_repo(
    session: AsyncSession = Depends(get_db_session),
) -> NetWorthSnapshotRepository:
    return NetWorthSnapshotRepository(session)


async def get_finance_period_change_service(
    session: AsyncSession = Depends(get_db_session),
) -> PeriodChangeService:
    return PeriodChangeService(
        NetWorthSnapshotRepository(session),
        PeriodChangeRepository(session),
        FxRateRepository(session),
    )


async def get_investing_return_metrics_service(
    order_repo: InvestingOrderRepository = Depends(get_investing_order_repo),
    holding_repo: HoldingRepository = Depends(get_investing_holding_repo),
    holding_price_repo: HoldingPriceRepository = Depends(get_investing_holding_price_repo),
    dividend_repo: DividendRepository = Depends(get_investing_dividend_repo),
    account_repo: AccountRepository = Depends(get_finance_account_repo),
    net_worth_snapshot_repo: NetWorthSnapshotRepository = Depends(
        get_finance_net_worth_snapshot_repo
    ),
    fx_rate_service: FxRateService = Depends(get_finance_fx_rate_service),
    finance_setting_repo: FinanceSettingRepository = Depends(get_finance_setting_repo),
) -> ReturnMetricsService:
    return ReturnMetricsService(
        order_repo,
        holding_repo,
        holding_price_repo,
        dividend_repo,
        account_repo,
        net_worth_snapshot_repo,
        fx_rate_service,
        finance_setting_repo,
    )


async def get_finance_net_worth_service(
    session: AsyncSession = Depends(get_db_session),
    account_service: AccountService = Depends(get_finance_account_service),
    summary_service: InvestingSummaryService = Depends(get_investing_summary_service),
    cash_balance_repo: CashBalanceRepository = Depends(get_investing_cash_balance_repo),
    setting_repo: FinanceSettingRepository = Depends(get_finance_setting_repo),
    fx_rate_repo: FxRateRepository = Depends(get_finance_fx_rate_repo),
    net_worth_snapshot_repo: NetWorthSnapshotRepository = Depends(
        get_finance_net_worth_snapshot_repo
    ),
) -> NetWorthService:
    return NetWorthService(
        session=session,
        account_service=account_service,
        summary_service=summary_service,
        cash_balance_repo=cash_balance_repo,
        setting_repo=setting_repo,
        fx_rate_repo=fx_rate_repo,
        net_worth_snapshot_repo=net_worth_snapshot_repo,
    )


async def get_import_service(
    repo: ImportRepository = Depends(get_import_repo),
    session: AsyncSession = Depends(get_db_session),
    order_service: InvestingOrderService = Depends(get_investing_order_service),
    dividend_service: DividendService = Depends(get_investing_dividend_service),
    fx_rate_service: FxRateService = Depends(get_finance_fx_rate_service),
    net_worth_service: NetWorthService = Depends(get_finance_net_worth_service),
) -> ImportService:
    return ImportService(
        repo,
        session,
        order_service=order_service,
        dividend_service=dividend_service,
        fx_rate_service=fx_rate_service,
        net_worth_service=net_worth_service,
    )


# ---------------------------------------------------------------------------
# Exports
# ---------------------------------------------------------------------------


async def get_export_repo(session: AsyncSession = Depends(get_db_session)) -> ExportRepository:
    return ExportRepository(session)


async def get_export_service(repo: ExportRepository = Depends(get_export_repo)) -> ExportService:
    return ExportService(repo)


async def get_notification_repo(
    session: AsyncSession = Depends(get_db_session),
) -> NotificationRepository:
    return NotificationRepository(session)


async def get_notification_service(
    repo: NotificationRepository = Depends(get_notification_repo),
) -> NotificationService:
    return NotificationService(repo)


async def get_push_subscription_repo(
    session: AsyncSession = Depends(get_db_session),
) -> PushSubscriptionRepository:
    return PushSubscriptionRepository(session)


async def get_push_subscription_service(
    repo: PushSubscriptionRepository = Depends(get_push_subscription_repo),
) -> PushSubscriptionService:
    return PushSubscriptionService(repo)


async def get_weekly_summary_repo(
    session: AsyncSession = Depends(get_db_session),
) -> WeeklySummaryRepository:
    return WeeklySummaryRepository(session)


async def get_weekly_summary_service(
    repo: WeeklySummaryRepository = Depends(get_weekly_summary_repo),
    session: AsyncSession = Depends(get_db_session),
    notification_service: NotificationService = Depends(get_notification_service),
) -> WeeklySummaryService:
    return WeeklySummaryService(repo, session, notification_service)


async def get_monthly_summary_repo(
    session: AsyncSession = Depends(get_db_session),
) -> MonthlySummaryRepository:
    return MonthlySummaryRepository(session)


async def get_monthly_summary_service(
    repo: MonthlySummaryRepository = Depends(get_monthly_summary_repo),
    session: AsyncSession = Depends(get_db_session),
    notification_service: NotificationService = Depends(get_notification_service),
) -> MonthlySummaryService:
    return MonthlySummaryService(repo, session, notification_service)


async def get_summary_settings_repo(
    session: AsyncSession = Depends(get_db_session),
) -> WorkspaceSummarySettingRepository:
    return WorkspaceSummarySettingRepository(session)


async def get_summary_settings_service(
    repo: WorkspaceSummarySettingRepository = Depends(get_summary_settings_repo),
) -> SummarySettingsService:
    return SummarySettingsService(repo)


async def get_current_workspace_id(
    request: Request,
    current_user: dict = Depends(get_current_user),
    workspace_service: WorkspaceService = Depends(get_workspace_service),
    workspace_repo: WorkspaceRepository = Depends(get_workspace_repo),
    membership_repo: MembershipRepository = Depends(get_membership_repo),
    category_service: CategoryService = Depends(get_spending_category_service),
) -> int:
    """Resolve the active workspace for the current request.

    **Fallback provisioning (defense-in-depth):**
    If the authenticated user has no workspace (e.g. a registration that partially
    failed before the workspace step, or a user created via admin tooling), this
    dependency will provision a default workspace and seed spending categories.

    Under normal operation, ``UserRegistrationWorkflow`` handles all of this
    atomically during registration, so this fallback path should never execute.
    It exists as a safety net, not as the primary provisioning mechanism.
    """
    membership = None
    workspace_id = None

    if current_user.get("default_workspace_id") is not None:
        claimed_workspace_id = int(current_user["default_workspace_id"])
        membership = await membership_repo.get_membership(claimed_workspace_id, current_user["id"])
        if membership:
            workspace_id = claimed_workspace_id

    if workspace_id is None:
        workspaces = await workspace_service.get_user_workspaces(current_user["id"])
        if not workspaces:
            workspace = await workspace_service.ensure_default_workspace(
                current_user["id"], current_user["username"]
            )
            await category_service.provision_default_categories(workspace.id)
            workspace_id = workspace.id
        else:
            workspace_id = workspaces[0].id

        if membership is None or membership.workspace_id != workspace_id:
            membership = await membership_repo.get_membership(workspace_id, current_user["id"])

    # Enforce that the resolved workspace is active
    resolved_workspace = await workspace_repo.get_by_id(workspace_id)
    if not resolved_workspace or not resolved_workspace.is_active:
        raise ForbiddenError(detail="Workspace is inactive or does not exist")

    # Store resolved workspace_id, membership, and role on request state for downstream checks
    request.state.workspace_id = workspace_id
    if membership:
        request.state.membership = membership
        request.state.role = membership.role
    else:
        raise ForbiddenError(detail="Not a member of this workspace")

    return workspace_id


async def get_current_membership(
    request: Request,
    current_user: dict = Depends(get_current_user),
    workspace_id: int = Depends(get_current_workspace_id),
    membership_repo: MembershipRepository = Depends(get_membership_repo),
):
    if hasattr(request.state, "membership") and request.state.membership:
        return request.state.membership

    membership = await membership_repo.get_membership(workspace_id, current_user["id"])
    if not membership:
        raise ForbiddenError(detail="Not a member of this workspace")
    request.state.membership = membership
    request.state.role = membership.role
    return membership


ROLE_RANK = {
    "owner": 4,
    "admin": 3,
    "member": 2,
    "viewer": 1,
}


def _role_key(role) -> str:
    if hasattr(role, "value"):
        return str(role.value).lower()
    return str(role).split(".")[-1].lower()


def require_min_role(min_role: str):
    async def dependency(
        membership=Depends(get_current_membership),
    ):
        user_role = _role_key(membership.role)
        target_role = _role_key(min_role)

        if ROLE_RANK.get(user_role, 0) < ROLE_RANK.get(target_role, 0):
            raise ForbiddenError(detail="Insufficient workspace permissions")
        return membership

    return dependency


# ---------------------------------------------------------------------------
# Registration workflow  (needs spending category service)
# ---------------------------------------------------------------------------


async def get_user_registration_workflow(
    auth_service: AuthService = Depends(get_auth_service),
    workspace_service: WorkspaceService = Depends(get_workspace_service),
    category_service: CategoryService = Depends(get_spending_category_service),
) -> UserRegistrationWorkflow:
    return UserRegistrationWorkflow(auth_service, workspace_service, category_service)


async def get_dashboard_summary_workflow(
    todo_service: TodoService = Depends(get_todo_service),
    transaction_service: TransactionService = Depends(get_spending_transaction_service),
    budget_service: BudgetService = Depends(get_spending_budget_service),
    investing_performance_service: PerformanceService = Depends(get_investing_performance_service),
) -> DashboardSummaryWorkflow:
    return DashboardSummaryWorkflow(
        todo_service=todo_service,
        transaction_service=transaction_service,
        budget_service=budget_service,
        investing_performance_service=investing_performance_service,
    )


async def get_morning_briefing_workflow(
    todo_service: TodoService = Depends(get_todo_service),
    budget_service: BudgetService = Depends(get_spending_budget_service),
    investing_performance_service: PerformanceService = Depends(get_investing_performance_service),
    recurring_transaction_service: RecurringTransactionService = Depends(
        get_spending_recurring_service
    ),
    notification_service: NotificationService = Depends(get_notification_service),
    import_repo: ImportRepository = Depends(get_import_repo),
    weekly_summary_repo: WeeklySummaryRepository = Depends(get_weekly_summary_repo),
    finance_setting_repo: FinanceSettingRepository = Depends(get_finance_setting_repo),
    health_service: HealthService = Depends(get_health_service),
    tax_whatif_service: TaxWhatIfService = Depends(get_investing_tax_whatif_service),
) -> MorningBriefingWorkflow:
    return MorningBriefingWorkflow(
        todo_service=todo_service,
        budget_service=budget_service,
        investing_performance_service=investing_performance_service,
        recurring_transaction_service=recurring_transaction_service,
        notification_service=notification_service,
        import_repo=import_repo,
        weekly_summary_repo=weekly_summary_repo,
        finance_setting_repo=finance_setting_repo,
        health_service=health_service,
        tax_whatif_service=tax_whatif_service,
    )


# ---------------------------------------------------------------------------
# Theme tags / look-through exposure / allocation vs target (spec-105)
# ---------------------------------------------------------------------------


async def get_investing_theme_tag_service(
    session: AsyncSession = Depends(get_db_session),
) -> HoldingThemeTagService:
    return HoldingThemeTagService(HoldingThemeTagRepository(session))


async def get_investing_sector_theme_map_service(
    session: AsyncSession = Depends(get_db_session),
) -> SectorThemeMapService:
    return SectorThemeMapService(SectorThemeMapRepository(session))


async def get_investing_theme_exposure_service(
    session: AsyncSession = Depends(get_db_session),
    holding_repo: HoldingRepository = Depends(get_investing_holding_repo),
    instrument_repo: InstrumentRepository = Depends(get_investing_instrument_repo),
    company_repo: CompanyRepository = Depends(get_investing_company_repo),
    holding_price_repo: HoldingPriceRepository = Depends(get_investing_holding_price_repo),
    finance_setting_repo: FinanceSettingRepository = Depends(get_finance_setting_repo),
    fx_rate_repo: FxRateRepository = Depends(get_finance_fx_rate_repo),
) -> ThemeExposureService:
    return ThemeExposureService(
        holding_repo,
        instrument_repo,
        company_repo,
        LatestConstituentSnapshotRepository(session),
        holding_price_repo,
        finance_setting_repo,
        fx_rate_repo,
        HoldingThemeTagRepository(session),
        sector_theme_map_repo=SectorThemeMapRepository(session),
    )
