"""Identifier resolution against the bundled `reference_securities` catalog."""

from __future__ import annotations

from typing import Literal

from app.investing.models import ReferenceSecurity
from app.investing.repository import ReferenceSecurityRepository

IdentifierStatus = Literal["resolved", "unresolved", "ambiguous"]


class ReferenceResolveService:
    def __init__(self, reference_repo: ReferenceSecurityRepository):
        self.reference_repo = reference_repo

    async def resolve(
        self,
        *,
        isin: str | None = None,
        ticker: str | None = None,
        exchange: str | None = None,
        security_type: str | None = None,
    ) -> tuple[ReferenceSecurity | None, IdentifierStatus]:
        if isin:
            match = await self.reference_repo.get_by_isin(isin)
            if match is not None:
                return match, "resolved"

        if ticker:
            if exchange:
                match = await self.reference_repo.get_by_ticker_exchange(ticker, exchange)
                if match is not None:
                    return match, "resolved"
            else:
                candidates = await self.reference_repo.list_by_ticker(ticker)
                if len(candidates) > 1:
                    # Same ticker string, multiple markets, and the caller
                    # didn't say which — don't guess (spec-083 §6.1).
                    return None, "ambiguous"
                elif len(candidates) == 1:
                    return candidates[0], "resolved"

        return None, "unresolved"
