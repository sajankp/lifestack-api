import uuid
from collections.abc import Sequence
from datetime import UTC, datetime

from app.core.exceptions import ConflictError, ForbiddenError, NotFoundError
from app.investing.models import Company, Instrument, InstrumentType
from app.investing.repository import CompanyRepository, InstrumentRepository
from app.investing.response_helpers import instrument_response
from app.investing.schemas import InstrumentCreate, InstrumentResponse, InstrumentUpdate


class InstrumentService:
    def __init__(
        self,
        instrument_repo: InstrumentRepository,
        company_repo: CompanyRepository,
    ):
        self.instrument_repo = instrument_repo
        self.company_repo = company_repo

    async def get_instrument(self, workspace_id: int, public_id: uuid.UUID) -> Instrument:
        instrument = await self.instrument_repo.get_by_public_id(workspace_id, public_id)
        if instrument is None:
            raise NotFoundError(detail=f"Instrument '{public_id}' not found")
        return instrument

    async def list_instruments_with_details(self, workspace_id: int) -> list[InstrumentResponse]:
        instruments = await self.list_instruments(workspace_id)
        company_ids = [item.company_id for item in instruments if item.company_id is not None]
        companies = await self.company_repo.get_by_ids(company_ids)
        return [
            await instrument_response(self, workspace_id, item, companies) for item in instruments
        ]

    async def create_instrument_with_details(
        self, workspace_id: int, payload: InstrumentCreate
    ) -> InstrumentResponse:
        instrument = await self.create_instrument(workspace_id, payload)
        return await instrument_response(self, workspace_id, instrument)

    async def get_instrument_with_details(
        self, workspace_id: int, public_id: uuid.UUID
    ) -> InstrumentResponse:
        instrument = await self.get_instrument(workspace_id, public_id)
        return await instrument_response(self, workspace_id, instrument)

    async def update_instrument_with_details(
        self, workspace_id: int, public_id: uuid.UUID, payload: InstrumentUpdate
    ) -> InstrumentResponse:
        instrument = await self.update_instrument(workspace_id, public_id, payload)
        return await instrument_response(self, workspace_id, instrument)

    async def list_instruments(self, workspace_id: int) -> Sequence[Instrument]:
        return await self.instrument_repo.list_workspace(workspace_id)

    async def create_instrument(self, workspace_id: int, payload: InstrumentCreate) -> Instrument:
        target_workspace_id = workspace_id

        existing = await self.instrument_repo.get_by_symbol(target_workspace_id, payload.symbol)
        if existing is not None:
            raise ConflictError(detail=f"Instrument '{payload.symbol}' already exists")

        company_id: int | None = None
        if payload.instrument_type == InstrumentType.stock:
            company = await self.company_repo.resolve_or_create_company(
                target_workspace_id,
                name=payload.name,
                ticker=payload.ticker or payload.symbol,
                isin=payload.isin,
            )
            company_id = company.id

        return await self.instrument_repo.create(
            Instrument(
                workspace_id=target_workspace_id,
                symbol=payload.symbol,
                name=payload.name,
                instrument_type=payload.instrument_type.value,
                isin=payload.isin,
                exchange=payload.exchange,
                company_id=company_id,
            )
        )

    async def find_or_create_instrument(
        self,
        workspace_id: int,
        symbol: str,
        instrument_type: InstrumentType,
        instrument_name: str | None = None,
    ) -> Instrument | None:
        symbol = symbol.strip().upper()
        instrument = await self.instrument_repo.get_by_symbol(workspace_id, symbol)
        if instrument is not None:
            if instrument_name and instrument.name == instrument.symbol:
                instrument.name = instrument_name
                instrument.updated_at = datetime.now(UTC)
                await self.instrument_repo.save(instrument)
            return instrument

        display_name = instrument_name or symbol

        target_workspace_id = workspace_id

        company: Company | None = None
        if instrument_type == InstrumentType.stock:
            company = await self.company_repo.resolve_or_create_company(
                target_workspace_id, name=display_name, ticker=symbol
            )

        return await self.instrument_repo.create(
            Instrument(
                workspace_id=target_workspace_id,
                symbol=symbol,
                name=display_name,
                instrument_type=instrument_type.value,
                company_id=company.id if company else None,
            )
        )

    async def _fork_instrument_for_workspace(
        self, workspace_id: int, global_instrument: Instrument
    ) -> Instrument:
        """Create a workspace-scoped copy of a global instrument.

        The global reference row is shared by every workspace and is not
        workspace-editable. A per-holding tax override is a workspace
        fact, so it needs a workspace-scoped row. The copy shadows the
        global one: ``get_by_symbol`` prefers the workspace row, and the
        tax engine resolves instruments by symbol.
        """
        existing = await self.instrument_repo.get_by_symbol(workspace_id, global_instrument.symbol)
        if existing is not None and existing.workspace_id == workspace_id:
            return existing
        forked = Instrument(
            workspace_id=workspace_id,
            symbol=global_instrument.symbol,
            name=global_instrument.name,
            instrument_type=global_instrument.instrument_type,
            isin=global_instrument.isin,
            exchange=global_instrument.exchange,
            lock_in_months=global_instrument.lock_in_months,
            company_id=global_instrument.company_id,
            provider_key=global_instrument.provider_key,
        )
        return await self.instrument_repo.create(forked)

    async def update_instrument(
        self, workspace_id: int, public_id: uuid.UUID, payload: InstrumentUpdate
    ) -> Instrument:
        instrument = await self.instrument_repo.get_by_public_id(workspace_id, public_id)
        if instrument is None:
            raise NotFoundError(detail=f"Instrument '{public_id}' not found")

        if instrument.workspace_id != workspace_id:
            # The security master is global and must not be workspace-editable.
            # A per-holding tax override (spec-099) is a workspace fact, so
            # fork the global row into a workspace-scoped one that shadows
            # it, then apply the change there. The global row is left alone.
            workspace_facts = {"exchange_country_override", "lock_in_months"}
            if not workspace_facts & payload.model_dump(exclude_unset=True).keys():
                raise ForbiddenError(detail="Cannot modify a global instrument reference")
            instrument = await self._fork_instrument_for_workspace(workspace_id, instrument)

        update_data = payload.model_dump(exclude_unset=True)
        if not update_data:
            return instrument

        if payload.name is not None:
            instrument.name = payload.name
        if payload.exchange is not None:
            instrument.exchange = payload.exchange
        # Per-holding tax-regime override (spec-099). An explicit null
        # clears it, so the field must be set even when it is None.
        if "exchange_country_override" in update_data:
            instrument.exchange_country_override = update_data["exchange_country_override"]
        # ELSS-style lock-in (spec-113 §5.5): the owner's confirmation; null clears it.
        if "lock_in_months" in update_data:
            instrument.lock_in_months = update_data["lock_in_months"]
        if payload.isin is not None:
            instrument.isin = payload.isin

        gains_company = payload.instrument_type is not None and instrument.company_id is None
        if payload.instrument_type is not None:
            instrument.instrument_type = payload.instrument_type.value

        if instrument.instrument_type != InstrumentType.stock.value:
            # Not a stock (anymore) — no company identity to track.
            instrument.company_id = None
        elif payload.ticker is not None or payload.isin is not None or gains_company:
            # Ticker/ISIN changed (or this instrument just became a stock):
            # re-resolve identity rather than mutating the currently-linked
            # Company row in place — that row may be shared by other
            # instruments (spec-083 §5.2).
            company = await self.company_repo.resolve_or_create_company(
                workspace_id,
                name=instrument.name,
                ticker=payload.ticker or instrument.symbol,
                isin=instrument.isin,
            )
            instrument.company_id = company.id
        instrument.updated_at = datetime.now(UTC)
        return await self.instrument_repo.save(instrument)
