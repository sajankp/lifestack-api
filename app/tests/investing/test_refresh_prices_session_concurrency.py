"""Regression test for AsyncSession concurrency in PerformanceService.refresh_workspace_prices."""

import asyncio
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.investing.models import InstrumentType
from app.investing.performance_service import PerformanceService


class _ExclusiveSessionGuard:
    """Fake AsyncSession that fails if two coroutines await execute() at the same time."""

    def __init__(self, isin_to_amfi: dict[str, str]):
        self._isin_to_amfi = isin_to_amfi
        self._in_flight = 0
        self.max_concurrent = 0

    async def execute(self, stmt):
        self._in_flight += 1
        self.max_concurrent = max(self.max_concurrent, self._in_flight)
        try:
            # Yield control so concurrent tasks inside asyncio.gather overlap here.
            await asyncio.sleep(0.01)
            if self._in_flight > 1:
                raise RuntimeError(
                    "Concurrent operations are not permitted on a single AsyncSession"
                )

            # Identify whether this is a ticker query or ISIN query from compiled params.
            params = stmt.compile().params
            matched_row = None
            for val in params.values():
                if isinstance(val, str) and val in self._isin_to_amfi:
                    matched_row = SimpleNamespace(amfi_code=self._isin_to_amfi[val])
                    break

            result = MagicMock()
            result.scalar_one_or_none.return_value = matched_row
            result.scalars.return_value.all.return_value = [matched_row] if matched_row else []
            return result
        finally:
            self._in_flight -= 1


@pytest.mark.asyncio
async def test_refresh_workspace_prices_does_not_access_session_concurrently() -> None:
    """Multiple non-digit INR mutual funds must not share AsyncSession across gather tasks."""
    session_guard = _ExclusiveSessionGuard({
        "INF179K01BB8": "120503",
        "INF209K01VD3": "122639",
    })

    holdings = [
        SimpleNamespace(
            id=1,
            symbol="INF179K01BB8",
            currency="INR",
            instrument_id=10,
        ),
        SimpleNamespace(
            id=2,
            symbol="INF209K01VD3",
            currency="INR",
            instrument_id=20,
        ),
    ]
    instruments = {
        10: SimpleNamespace(instrument_type=InstrumentType.mutual_fund.value),
        20: SimpleNamespace(instrument_type=InstrumentType.mutual_fund.value),
    }

    holding_repo = MagicMock()
    holding_repo.get_all = AsyncMock(return_value=(holdings, 2))

    cash_repo = MagicMock()

    holding_price_repo = MagicMock()
    holding_price_repo.session = session_guard
    holding_price_repo.latest_prices_on_or_before_bulk = AsyncMock(return_value={})
    holding_price_repo.upsert_price = AsyncMock()

    snapshot_repo = MagicMock()
    snapshot_repo.delete_for_date = AsyncMock()

    instrument_repo = MagicMock()
    instrument_repo.get_by_ids = AsyncMock(return_value=instruments)

    service = PerformanceService(
        holding_repo=holding_repo,
        cash_repo=cash_repo,
        holding_price_repo=holding_price_repo,
        snapshot_repo=snapshot_repo,
        instrument_repo=instrument_repo,
    )

    nav_date = date(2026, 12, 1)
    with (
        patch(
            "app.investing.service._latest_completed_market_close",
            return_value=datetime(2026, 12, 1, 12, 0, tzinfo=UTC).date(),
        ),
        patch(
            "app.investing.service._fetch_all_amfi_navs",
            new_callable=AsyncMock,
            return_value={
                "120503": (nav_date, Decimal("112.45")),
                "122639": (nav_date, Decimal("90.14")),
            },
        ),
    ):
        updated = await service.refresh_workspace_prices(workspace_id=1)

    assert session_guard.max_concurrent <= 1
    assert updated == {
        "INF179K01BB8": Decimal("112.45"),
        "INF209K01VD3": Decimal("90.14"),
    }
