from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from app.investing.models import ReferenceSecurity
from app.investing.reference_resolve_service import ReferenceResolveService


def _security(**overrides) -> ReferenceSecurity:
    base = {
        "id": 1,
        "isin": "US0378331005",
        "ticker": "AAPL",
        "exchange": "XNAS",
        "amfi_code": None,
        "security_type": "stock",
        "name": "Apple Inc",
        "aliases": [],
        "country_code": "US",
        "source": "bundled:manual",
        "fetched_at": datetime.now(UTC),
    }
    base.update(overrides)
    return ReferenceSecurity(**base)


@pytest.mark.asyncio
class TestReferenceResolveService:
    async def test_resolves_by_isin(self):
        repo = AsyncMock()
        repo.get_by_isin.return_value = _security()
        service = ReferenceResolveService(repo)

        match, status = await service.resolve(isin="US0378331005")

        assert status == "resolved"
        assert match.ticker == "AAPL"
        repo.get_by_ticker_exchange.assert_not_awaited()

    async def test_resolves_by_ticker_and_exchange(self):
        repo = AsyncMock()
        repo.get_by_isin.return_value = None
        repo.get_by_ticker_exchange.return_value = _security()
        service = ReferenceResolveService(repo)

        match, status = await service.resolve(ticker="AAPL", exchange="XNAS")

        assert status == "resolved"
        assert match is not None

    async def test_ambiguous_ticker_without_exchange(self):
        repo = AsyncMock()
        repo.get_by_ticker_exchange.return_value = None
        repo.list_by_ticker.return_value = [
            _security(id=1, exchange="XNSE", country_code="IN"),
            _security(id=2, exchange="XBOM", country_code="IN"),
        ]
        service = ReferenceResolveService(repo)

        match, status = await service.resolve(ticker="RELIANCE")

        assert status == "ambiguous"
        assert match is None

    async def test_unresolved_when_nothing_matches_in_bundled_catalog(self):
        repo = AsyncMock()
        repo.get_by_ticker_exchange.return_value = None
        repo.list_by_ticker.return_value = []
        service = ReferenceResolveService(repo)

        match, status = await service.resolve(ticker="NOPE")

        assert status == "unresolved"
        assert match is None
        repo.upsert.assert_not_awaited()

    async def test_no_identifiers_given_is_unresolved(self):
        repo = AsyncMock()
        service = ReferenceResolveService(repo)

        match, status = await service.resolve()

        assert status == "unresolved"
        assert match is None
        repo.get_by_isin.assert_not_awaited()
