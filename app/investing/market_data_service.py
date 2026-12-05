import csv
import uuid
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    pass

import sys

import httpx

from app.core.exceptions import ConflictError, ForbiddenError, NotFoundError
from app.investing.models import (
    Company,
    Instrument,
    InstrumentType,
)
from app.investing.repository import (
    CompanyRepository,
    InstrumentRepository,
)
from app.investing.response_helpers import instrument_response
from app.investing.schemas import (
    InstrumentCreate,
    InstrumentResponse,
    InstrumentUpdate,
)


def _resolve_stock_price_fetcher():
    facade = sys.modules.get("app.investing.service")
    if facade is not None and hasattr(facade, "_fetch_stock_price"):
        return facade._fetch_stock_price
    return _fetch_stock_price


def _previous_weekday(value: date) -> date:
    candidate = value - timedelta(days=1)
    while candidate.weekday() >= 5:
        candidate -= timedelta(days=1)
    return candidate


def _latest_completed_nse_trading_day(now_utc: datetime) -> date:
    """Most recent NSE session that can have published a close, from the IST clock.

    An NSE session of IST date D closes 15:30 IST. At any instant, the latest
    session that can be complete is the previous IST weekday: before 15:30
    IST today's session is still running (or unstarted), and after midnight
    IST the new IST date's session has not run yet. Anchoring to the IST
    calendar date -- not the UTC date -- keeps the 04:15 IST bhavcopy run
    (22:45 UTC) on the session that just ended instead of the one before it.
    """
    ist_today = now_utc.astimezone(ZoneInfo("Asia/Kolkata")).date()
    return _previous_weekday(ist_today)


def _latest_completed_market_close(now_utc: datetime) -> date:
    """Most recent trading session considered closed at the 23:00 UTC refresh.

    spec-089 schedules investment_closing_prices_job at 23:00 UTC -- past the
    worst-case winter US settle with ~1h margin -- so on a weekday the same
    UTC date's session (US close just settled; NSE session closed that UTC
    morning) is the latest completed one. On weekends it steps back to Friday.
    """
    today = now_utc.date()
    if today.weekday() < 5:
        return today
    return _previous_weekday(today)


async def _fetch_stock_price(
    client: httpx.AsyncClient, symbol: str, currency: str | None = None
) -> tuple[date, Decimal] | None:
    sym = symbol.upper().strip()
    if currency and currency.upper() == "INR" and "." not in sym:
        sym = f"{sym}.NS"

    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/115.0.0.0 Safari/537.36"
    }
    try:
        resp = await client.get(
            url,
            headers=headers,
            params={"interval": "1d", "range": "10d", "events": "history"},
        )
        resp.raise_for_status()
        data = resp.json()
        result = data.get("chart", {}).get("result")
        if result and len(result) > 0:
            chart = result[0]
            timestamps = chart.get("timestamp") or []
            closes = ((chart.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
            today = datetime.now(UTC).date()
            completed = [
                (datetime.fromtimestamp(timestamp, UTC).date(), Decimal(str(close)))
                for timestamp, close in zip(timestamps, closes, strict=False)
                if close is not None and datetime.fromtimestamp(timestamp, UTC).date() < today
            ]
            if completed:
                return max(completed, key=lambda item: item[0])
    except Exception:
        pass
    return None


async def fetch_yahoo_identity(client: httpx.AsyncClient, symbol: str) -> dict | None:
    """Symbol -> name/exchange/currency/type quote lookup (spec-083 §7.2).

    Reuses the same Yahoo chart endpoint as `_fetch_stock_price` (its `meta`
    block already carries identity fields alongside price history) instead
    of a second provider integration. This is quote-level identity only —
    NOT the retired `topHoldings` constituent provider (spec-032), which
    stays retired.
    """
    sym = symbol.upper().strip()
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/115.0.0.0 Safari/537.36"
    }
    try:
        resp = await client.get(url, headers=headers, params={"interval": "1d", "range": "1d"})
        resp.raise_for_status()
        data = resp.json()
        result = (data.get("chart", {}).get("result") or [None])[0]
        if not result:
            return None
        meta = result.get("meta") or {}
        ticker = meta.get("symbol")
        name = meta.get("longName") or meta.get("shortName")
        if not ticker or not name:
            return None
        yahoo_type = (meta.get("instrumentType") or "").upper()
        security_type = {"ETF": "etf", "MUTUALFUND": "mutual_fund"}.get(yahoo_type, "stock")
        return {
            "ticker": ticker,
            "name": name,
            "exchange": meta.get("fullExchangeName") or meta.get("exchangeName"),
            "country_code": "IN" if ticker.endswith((".NS", ".BO")) else None,
            "security_type": security_type,
        }
    except Exception:
        return None


async def _fetch_all_amfi_navs(
    client: httpx.AsyncClient,
) -> dict[str, tuple[date, Decimal]]:
    navs: dict[str, tuple[date, Decimal]] = {}
    try:
        response = await client.get("https://portal.amfiindia.com/spages/NAVAll.txt")
        response.raise_for_status()
        for line in response.text.splitlines():
            fields = line.split(";")
            if len(fields) < 6:
                continue
            code = fields[0].strip()
            if not code.isdigit():
                continue
            try:
                nav = Decimal(fields[4].strip())
                nav_date = datetime.strptime(fields[5].strip(), "%d-%b-%Y").date()
                navs[code] = (nav_date, nav)
            except (ValueError, ArithmeticError):
                continue
    except httpx.HTTPError:
        return {}
    return navs


def _get_amfi_nav(
    scheme_code: str, navs: dict[str, tuple[date, Decimal]]
) -> tuple[date, Decimal] | None:
    code = scheme_code.strip()
    if not code.isdigit():
        return None
    return navs.get(code)


async def _fetch_nse_bhavcopy(
    client: httpx.AsyncClient, trade_date: date
) -> dict[str, tuple[date, Decimal]]:
    """Official NSE end-of-day security-wise price CSV (spec-057).

    NSE has rotated the bhavcopy URL/format before and requires session
    cookies from a prior request to the main site before archive requests
    reliably succeed; this returns {} on any failure (feed outage, trading
    holiday, unparseable format) so callers degrade to the existing
    Yahoo-backed fallback rather than blocking the whole refresh cycle —
    same failure contract as ``_fetch_all_amfi_navs``.
    """
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/115.0.0.0 Safari/537.36"
        ),
        "Accept": "text/csv,application/csv,*/*",
    }
    navs: dict[str, tuple[date, Decimal]] = {}
    try:
        await client.get("https://www.nseindia.com", headers=headers, follow_redirects=True)
        url = (
            "https://archives.nseindia.com/products/content/"
            f"sec_bhavdata_full_{trade_date.strftime('%d%m%Y')}.csv"
        )
        resp = await client.get(url, headers=headers, follow_redirects=True)
        resp.raise_for_status()
        for raw_row in csv.DictReader(resp.text.splitlines()):
            row = {
                (k or "").strip().upper(): (v.strip() if isinstance(v, str) else v)
                for k, v in raw_row.items()
            }
            if row.get("SERIES") != "EQ":
                continue
            symbol = row.get("SYMBOL", "")
            close_raw = row.get("CLOSE_PRICE") or row.get("CLOSE")
            if not symbol or not close_raw:
                continue
            try:
                close = Decimal(close_raw)
            except InvalidOperation:
                continue
            navs[symbol.upper()] = (trade_date, close)
    except Exception:
        return {}
    return navs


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
        try:
            async with httpx.AsyncClient() as client:
                price_info = await _resolve_stock_price_fetcher()(client, payload.symbol)
                if price_info is not None:
                    target_workspace_id = None
        except Exception:
            # Fallback to workspace-scoped instrument on external API failure
            pass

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
        try:
            async with httpx.AsyncClient() as client:
                price_info = await _resolve_stock_price_fetcher()(client, symbol)
                if price_info is not None:
                    target_workspace_id = None
        except Exception:
            pass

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
