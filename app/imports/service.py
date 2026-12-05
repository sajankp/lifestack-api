from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.finance.service import FxRateService, NetWorthService
from app.imports.commit_service import ImportCommitMixin, run_background_commit
from app.imports.repository import ImportRepository
from app.imports.validation_service import (
    CommentStrippedStream,
    ImportValidationMixin,
    run_background_validate,
)
from app.investing.order_service import InvestingOrderService
from app.investing.service import DividendService

try:
    import boto3  # type: ignore
except Exception:  # pragma: no cover
    boto3 = None


class ImportService(ImportValidationMixin, ImportCommitMixin):
    def __init__(
        self,
        repository: ImportRepository,
        session: AsyncSession,
        order_service: InvestingOrderService | None = None,
        dividend_service: DividendService | None = None,
        fx_rate_service: FxRateService | None = None,
        net_worth_service: NetWorthService | None = None,
    ):
        self.repository = repository
        self.session = session
        self.order_service = order_service
        self.dividend_service = dividend_service
        self.fx_rate_service = fx_rate_service
        self.net_worth_service = net_worth_service
        self._cash_balance_cache: dict[tuple[int, str], Decimal] = {}
        self._cache_session: AsyncSession = session

    def _ensure_cache_session(self) -> None:
        """Clear the in-memory instance cache if the current session differs
        from the one it was built against. Entities/values cached against a
        stale session (e.g. a closed or replaced AsyncSession) must not leak
        into work done under a new session."""
        if self._cache_session is not self.session:
            self._cash_balance_cache = {}
            self._cache_session = self.session


__all__ = [
    "CommentStrippedStream",
    "ImportService",
    "run_background_commit",
    "run_background_validate",
]
