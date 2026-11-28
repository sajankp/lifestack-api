"""Capital gains tax service (spec-099).

The DB-facing half of the feature: assembles the engine's inputs (orders,
instruments, accounts, reference securities, the tax profile), calls the
pure engine, and shapes the result for the API and the MCP tools.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError, NotFoundError, ValidationError
from app.finance.models import Account, TaxLossCarryForward, WorkspaceTaxProfile
from app.investing.models import Instrument
from app.investing.repository import (
    InvestingOrderRepository,
    ReferenceSecurityRepository,
)
from app.investing.tax.engine import (
    REPORTING_CURRENCY,
    TaxEstimate,
    compute_tax_estimate,
    sale_month_key,
    specified_fx_date,
)
from app.investing.tax.exchanges import resolve_exchange
from app.investing.tax.fy import current_fy_label, parse_fy_label
from app.investing.tax.gains import OrderView
from app.investing.tax.regime import RegimeSpec, RegimeType, classify_regime
from app.investing.tax.tax_profile import TaxProfile
from app.investing.tax_carry_forward import (
    TaxLossCarryForwardRepository,
    to_engine_row,
    validate_carry_forward,
)


@dataclass
class TaxProfileRecord:
    """A tax profile row plus its public id."""

    row: WorkspaceTaxProfile


MAX_FX_AUDIT_DAYS = 366  # one Indian FY, inclusive (leap year)
_CURRENCY_RE = re.compile(r"[A-Z]{3}")


def normalize_currency_code(currency: str) -> str:
    """Upper-case a 3-letter currency code or raise a 422 ``ValidationError``."""
    code = (currency or "").strip().upper()
    if not _CURRENCY_RE.fullmatch(code):
        raise ValidationError(detail="currency must be a 3-letter code (e.g., USD)")
    return code


MAX_FX_BATCH = 400  # one Indian FY of daily rates, with headroom
MAX_FX_RATE = Decimal("1000")
_FX_ENTRY_FIELDS = {"date", "currency", "rate"}


def canonical_fx_rate(value: str | Decimal) -> str:
    """Plain decimal text (no exponent, no trailing zeros) or a 422 ``ValidationError``."""
    try:
        rate = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise ValidationError(detail="rate must be a decimal string") from None
    if not rate.is_finite() or rate <= 0 or rate > MAX_FX_RATE:
        raise ValidationError(detail=f"rate must be finite and between 0 and {MAX_FX_RATE}")
    return format(rate.normalize(), "f")


def fx_override_key(on_date: date, currency: str) -> str:
    """The storage key: ``YYYY-MM-DD:CCY``."""
    return f"{on_date.isoformat()}:{normalize_currency_code(currency)}"


def parse_fx_entries(items: object, *, today: date | None = None) -> dict[str, str]:
    """Validate a batch of ``{date, currency, rate}`` entries into ``{key: canonical rate}``.

    All-or-nothing: the first problem raises a ``ValidationError`` naming the entry
    (``rates[3]: ...``) so nothing is ever half-applied. Dates must be real ISO calendar
    days not after tomorrow (UTC); a key may appear only once per batch.
    """
    if not isinstance(items, list) or not items:
        raise ValidationError(detail="rates must be a non-empty list")
    if len(items) > MAX_FX_BATCH:
        raise ValidationError(detail=f"rates must not exceed {MAX_FX_BATCH} entries")
    latest = (today or datetime.now(UTC).date()) + timedelta(days=1)
    parsed: dict[str, str] = {}
    for index, item in enumerate(items):
        where = f"rates[{index}]"
        if not isinstance(item, dict):
            raise ValidationError(detail=f"{where}: must be an object with date, currency, rate")
        unknown = set(item) - _FX_ENTRY_FIELDS
        missing = _FX_ENTRY_FIELDS - set(item)
        if unknown or missing:
            raise ValidationError(
                detail=(
                    f"{where}: expected exactly date, currency, rate"
                    + (f"; unknown {sorted(unknown)}" if unknown else "")
                    + (f"; missing {sorted(missing)}" if missing else "")
                )
            )
        raw_date = str(item["date"])
        try:
            on_date = date.fromisoformat(raw_date)
        except ValueError:
            raise ValidationError(detail=f"{where}: date must be a valid YYYY-MM-DD") from None
        if on_date.isoformat() != raw_date:
            raise ValidationError(detail=f"{where}: date must be YYYY-MM-DD")
        if on_date > latest:
            raise ValidationError(detail=f"{where}: date is in the future")
        try:
            key = fx_override_key(on_date, str(item["currency"]))
            rate = canonical_fx_rate(item["rate"])
        except ValidationError as exc:
            raise ValidationError(detail=f"{where}: {exc.detail}") from None
        if key in parsed:
            raise ValidationError(detail=f"{where}: duplicate entry for {key}")
        parsed[key] = rate
    return parsed


@dataclass
class FxOverrideResult:
    """What a ``set_fx_overrides`` call did (or, as a preview, would do)."""

    added: list[str]
    updated: list[str]
    skipped_existing: list[str]
    unchanged: list[str]


class TaxProfileRepository:
    """Read/write access to the workspace tax profile."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_or_create(self, workspace_id: int) -> WorkspaceTaxProfile:
        result = await self.session.execute(
            select_workspace_tax_profile().where(WorkspaceTaxProfile.workspace_id == workspace_id)
        )
        row = result.scalar_one_or_none()
        if row is not None:
            return row
        row = WorkspaceTaxProfile(workspace_id=workspace_id)
        self.session.add(row)
        await self.session.flush()
        return row

    async def get_or_create_locked(self, workspace_id: int) -> WorkspaceTaxProfile:
        """``get_or_create`` that also takes a row lock until the transaction ends.

        Read-modify-write of ``fx_overrides`` (a whole JSON document) must not interleave:
        two writers that both read the old document would each save only their own entries.
        """
        row = await self.get_or_create(workspace_id)
        locked = await self.session.execute(
            select_workspace_tax_profile()
            .where(WorkspaceTaxProfile.id == row.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return locked.scalar_one()

    async def get(self, workspace_id: int) -> WorkspaceTaxProfile | None:
        """Read-only lookup: unlike ``get_or_create`` it never inserts a row."""
        result = await self.session.execute(
            select_workspace_tax_profile().where(WorkspaceTaxProfile.workspace_id == workspace_id)
        )
        return result.scalar_one_or_none()

    async def update(self, row: WorkspaceTaxProfile, **changes) -> WorkspaceTaxProfile:
        for key, value in changes.items():
            if value is not None or key in (
                "slab_override_pct",
                "surcharge_override_pct",
                "explicit_regime",
                "notes",
            ):
                setattr(row, key, value)
        row.updated_at = datetime.now(UTC)
        self.session.add(row)
        await self.session.flush()
        return row


def select_workspace_tax_profile():
    return select(WorkspaceTaxProfile)


def profile_to_domain(row: WorkspaceTaxProfile) -> TaxProfile:
    """Map a tax profile row to the engine's domain object."""
    overrides: dict[str, Decimal] = {}
    for month, rate in (row.fx_overrides or {}).items():
        try:
            overrides[month] = Decimal(str(rate))
        except Exception:
            continue
    explicit = None
    if row.explicit_regime:
        try:
            explicit = RegimeType(row.explicit_regime)
        except ValueError:
            explicit = None
    return TaxProfile(
        resident_status=row.resident_status,
        tax_regime=row.tax_regime,
        other_income=Decimal(row.other_income or 0),
        slab_override_pct=(
            Decimal(row.slab_override_pct) if row.slab_override_pct is not None else None
        ),
        surcharge_override_pct=(
            Decimal(row.surcharge_override_pct) if row.surcharge_override_pct is not None else None
        ),
        cess_pct=Decimal(row.cess_pct if row.cess_pct is not None else 4),
        explicit_regime=explicit,
        apply_carry_forward=bool(row.apply_carry_forward),
        fx_overrides=overrides,
        notes=row.notes,
    )


def country_from_reference_rows(rows) -> str | None:
    """The country of a ticker's reference row; None if unresolved or ambiguous."""
    if len(rows) != 1:
        # Unresolved or ambiguous — do not guess (spec-083 §6.1).
        return None
    return rows[0].country_code


def classify_symbol(
    *,
    profile: TaxProfile,
    instrument: Instrument | None,
    country: str | None,
    account: Account | None,
    currency: str,
) -> tuple[RegimeSpec, str, str]:
    """``(regime spec, classification source, detail)`` for one symbol in one account.

    The single place the regime inputs (workspace override, instrument
    override, security master, account market scope, currency) are wired
    into :func:`classify_regime` — shared by the estimate and the what-if
    tools so a simulation can never classify differently from the filing.
    """
    classification = classify_regime(
        explicit_regime=profile.explicit_regime,
        instrument_country_override=(instrument.exchange_country_override if instrument else None),
        security_country_code=country,
        account_market_scope=(account.market_scope if account else None),
        holding_currency=currency,
    )
    return classification.regime, classification.source.value, classification.detail


class TaxService:
    """Computes the capital gains tax estimate for a workspace."""

    def __init__(
        self,
        session: AsyncSession,
        order_repository: InvestingOrderRepository,
        reference_repository: ReferenceSecurityRepository,
        account_repository,
        instrument_repository,
        fx_rate_repository=None,
    ) -> None:
        self.session = session
        self.order_repository = order_repository
        self.reference_repository = reference_repository
        self.account_repository = account_repository
        self.instrument_repository = instrument_repository
        self.fx_rate_repository = fx_rate_repository
        self.profile_repository = TaxProfileRepository(session)
        self.carry_forward_repository = TaxLossCarryForwardRepository(session)

    # ------------------------------------------------------------ loading

    async def _load_orders(
        self,
        workspace_id: int,
        *,
        account_public_id: str | None = None,
    ) -> list[OrderView]:
        internal_account_id: int | None = None
        if account_public_id is not None:
            account = await self.account_repository.get_by_public_id(
                workspace_id, uuid.UUID(account_public_id)
            )
            if account is None or account.id is None:
                raise ValueError("Account not found")
            internal_account_id = account.id
        orders, _total = await self.order_repository.list_by_workspace(
            workspace_id, limit=100000, offset=0, account_id=internal_account_id
        )
        accounts = await self.account_repository.get_by_ids(
            workspace_id, {o.account_id for o in orders}
        )
        instruments = await self.instrument_repository.get_by_ids([
            o.instrument_id for o in orders if o.instrument_id is not None
        ])
        views: list[OrderView] = []
        for order in orders:
            account = accounts.get(order.account_id)
            instrument = instruments.get(order.instrument_id) if order.instrument_id else None
            views.append(
                OrderView(
                    public_id=str(order.public_id),
                    order_type=order.order_type,
                    symbol=order.symbol,
                    quantity=Decimal(order.quantity),
                    price_per_unit=Decimal(order.price_per_unit),
                    gross_amount=Decimal(order.gross_amount),
                    brokerage_fee=Decimal(order.brokerage_fee or 0),
                    tax_amount=Decimal(order.tax_amount or 0),
                    other_fees=Decimal(order.other_fees or 0),
                    occurred_at=order.occurred_at,
                    currency=order.currency,
                    created_at=order.created_at,
                    account_id=order.account_id,
                    account_public_id=str(account.public_id) if account else "",
                    account_name=account.name if account else "",
                    instrument_id=order.instrument_id,
                    instrument_type=(instrument.instrument_type if instrument else "stock"),
                    realized_gain_loss=(
                        Decimal(order.realized_gain_loss)
                        if order.realized_gain_loss is not None
                        else None
                    ),
                    avg_cost_at_sale=(
                        Decimal(order.avg_cost_at_sale)
                        if order.avg_cost_at_sale is not None
                        else None
                    ),
                )
            )
        return views

    async def _security_country(self, symbol: str) -> str | None:
        rows = await self.reference_repository.list_by_ticker(symbol)
        return country_from_reference_rows(rows)

    async def security_countries(self, symbols) -> dict[str, str | None]:
        """Security-master country per symbol, resolved in ONE query."""
        grouped = await self.reference_repository.list_by_tickers(list(symbols))
        return {
            symbol.upper(): country_from_reference_rows(grouped.get(symbol.upper(), []))
            for symbol in symbols
        }

    async def load_profile(self, workspace_id: int) -> TaxProfile:
        """The workspace's tax profile as the engine's domain object."""
        return profile_to_domain(await self.profile_repository.get_or_create(workspace_id))

    async def regimes_for_holdings(
        self,
        workspace_id: int,
        profile: TaxProfile,
        holdings,
        accounts: dict[int, Account],
    ) -> dict[int, tuple[RegimeSpec, str, str]]:
        """Classify many holdings (keyed by holding id) with two queries total."""
        symbols = sorted({h.symbol.upper() for h in holdings})
        instruments = await self.instrument_repository.get_by_symbols(workspace_id, symbols)
        instrument_by_symbol = {i.symbol.upper(): i for i in instruments.values()}
        countries = await self.security_countries(symbols)
        return {
            h.id: classify_symbol(
                profile=profile,
                instrument=instrument_by_symbol.get(h.symbol.upper()),
                country=countries.get(h.symbol.upper()),
                account=accounts.get(h.account_id),
                currency=h.currency,
            )
            for h in holdings
        }

    async def app_fx_rates(self, months: list[tuple[str, str]]) -> dict[tuple[str, str], Decimal]:
        """The app's stored rates, keyed ``(month, currency)``.

        Rule 115 uses the SBI TT buying rate on the last day of the month
        before the month of transfer. The app stores daily market rates,
        so for each (month, currency) we take the latest rate on or before
        that specified date. A pair with no stored rate is simply absent —
        the engine then reports it as missing rather than inventing one.
        """
        if self.fx_rate_repository is None:
            return {}
        by_key: dict[tuple[str, str], Decimal] = {}
        for month, currency in months:
            if currency == REPORTING_CURRENCY:
                continue
            specified = specified_fx_date(datetime.strptime(month, "%Y-%m").date().replace(day=1))
            found = await self.fx_rate_repository.get_latest_rate(
                base_currency_code=currency,
                quote_currency_code=REPORTING_CURRENCY,
                as_of=specified,
            )
            if found is not None:
                by_key[(month, currency)] = Decimal(str(found.rate))
        return by_key

    # ------------------------------------------------------------- compute

    async def compute(
        self,
        workspace_id: int,
        *,
        fy: str | None = None,
        account_id: str | None = None,
    ) -> TaxEstimate:
        """Compute the tax estimate for a workspace."""
        fy_label = (fy or current_fy_label()).strip()
        # Validate the label so a bad value fails loudly rather than
        # silently computing nothing.
        parse_fy_label(fy_label)

        profile_row = await self.profile_repository.get_or_create(workspace_id)
        profile = profile_to_domain(profile_row)

        orders = await self._load_orders(workspace_id, account_public_id=account_id)
        if not orders:
            return TaxEstimate(status="success", fy_label=fy_label)

        accounts = await self.account_repository.get_by_ids(
            workspace_id, {o.account_id for o in orders}
        )
        # Look the instruments up by symbol, not by the order's instrument_id:
        # an order may reference a symbol that has no instrument row (or whose
        # instrument was created after the order), and the regime resolution
        # keys off the symbol.
        instruments = await self.instrument_repository.get_by_symbols(
            workspace_id, [o.symbol for o in orders]
        )

        # Build a symbol -> country cache; the reference lookup is per ticker.
        country_cache: dict[str, str | None] = {}
        instrument_by_symbol: dict[str, Instrument] = {}
        for instrument in instruments.values():
            instrument_by_symbol[instrument.symbol.upper()] = instrument

        async def resolve(order):
            symbol = order.symbol.upper()
            if symbol not in country_cache:
                country_cache[symbol] = await self._security_country(symbol)
            instrument = instrument_by_symbol.get(symbol)
            return classify_symbol(
                profile=profile,
                instrument=instrument,
                country=country_cache.get(symbol),
                account=accounts.get(order.account_id),
                currency=order.currency,
            )

        # The engine is pure and synchronous (spec-099 §2.1), so resolve
        # every sell's classification here, where the awaits are allowed,
        # and hand the engine a plain dict lookup.
        resolved: dict[str, tuple[RegimeType, str, str]] = {}
        for order in orders:
            if order.order_type != "sell":
                continue
            resolved[order.public_id] = await resolve(order)

        def sync_resolver(order):
            return resolved[order.public_id]

        # The Rule 115 rate is keyed by the month of transfer, so collect
        # the (month, currency) pairs the sell orders need and resolve one
        # rate for each.
        sell_pairs = sorted({
            (
                sale_month_key(o.occurred_at.date()),
                o.currency.upper(),
            )
            for o in orders
            if o.order_type == "sell"
        })
        app_fx = await self.app_fx_rates(sell_pairs)
        return compute_tax_estimate(
            orders=orders,
            fy_label=fy_label,
            profile=profile,
            regime_resolver=sync_resolver,
            app_fx_rates=app_fx,
            carry_forward_rows=await self.carry_forward_rows(workspace_id, fy_label),
        )

    # ------------------------------------------------- brought-forward losses

    async def carry_forward_rows(self, workspace_id: int, fy_label: str):
        """The engine's view of the rows recorded for ``fy_label`` (spec-114 §2.3)."""
        rows = await self.carry_forward_repository.list_for_fy(workspace_id, fy_label)
        return [to_engine_row(row) for row in rows]

    async def list_carry_forward(
        self, workspace_id: int, fy: str | None = None
    ) -> tuple[str, list[TaxLossCarryForward]]:
        fy_label = (fy or current_fy_label()).strip()
        try:
            parse_fy_label(fy_label)
        except ValueError as exc:
            raise ValidationError(detail=str(exc)) from None
        return fy_label, await self.carry_forward_repository.list_for_fy(workspace_id, fy_label)

    async def create_carry_forward(
        self,
        workspace_id: int,
        *,
        applies_to_fy: str,
        arising_fy: str,
        term: str,
        amount_inr: str | Decimal,
        note: str | None = None,
    ) -> TaxLossCarryForward:
        applies, arising, term, amount, note = validate_carry_forward(
            applies_to_fy=applies_to_fy,
            arising_fy=arising_fy,
            term=term,
            amount_inr=amount_inr,
            note=note,
        )
        existing = await self.carry_forward_repository.get_by_key(
            workspace_id, applies, arising, term
        )
        if existing is not None:
            raise ConflictError(
                detail=(
                    f"A {term.replace('_', '-')} loss from FY {arising} is already recorded for "
                    f"FY {applies}; update it instead."
                )
            )
        return await self.carry_forward_repository.create(
            TaxLossCarryForward(
                workspace_id=workspace_id,
                applies_to_fy=applies,
                arising_fy=arising,
                term=term,
                amount_inr=amount,
                note=note,
            )
        )

    async def _carry_forward_or_404(
        self, workspace_id: int, public_id: uuid.UUID
    ) -> TaxLossCarryForward:
        row = await self.carry_forward_repository.get_by_public_id(workspace_id, public_id)
        if row is None:
            raise NotFoundError(detail="Carry-forward loss not found")
        return row

    async def update_carry_forward(
        self, workspace_id: int, public_id: uuid.UUID, changes: dict
    ) -> TaxLossCarryForward:
        row = await self._carry_forward_or_404(workspace_id, public_id)
        merged = {
            "applies_to_fy": row.applies_to_fy,
            "arising_fy": row.arising_fy,
            "term": row.term,
            "amount_inr": row.amount_inr,
            "note": row.note,
            **changes,
        }
        applies, arising, term, amount, note = validate_carry_forward(**merged)
        key_changed = (applies, arising, term) != (row.applies_to_fy, row.arising_fy, row.term)
        if key_changed:
            other = await self.carry_forward_repository.get_by_key(
                workspace_id, applies, arising, term
            )
            if other is not None and other.id != row.id:
                raise ConflictError(detail="Another loss is already recorded for that key.")
        return await self.carry_forward_repository.update(
            row,
            applies_to_fy=applies,
            arising_fy=arising,
            term=term,
            amount_inr=amount,
            note=note,
        )

    async def delete_carry_forward(self, workspace_id: int, public_id: uuid.UUID) -> None:
        row = await self._carry_forward_or_404(workspace_id, public_id)
        await self.carry_forward_repository.delete(row)

    async def upsert_carry_forward(
        self,
        workspace_id: int,
        *,
        applies_to_fy: str,
        arising_fy: str,
        term: str,
        amount_inr: str | Decimal,
        note: str | None = None,
        dry_run: bool = False,
    ) -> tuple[str, TaxLossCarryForward | None, dict]:
        """Idempotent write on the unique key: ``(outcome, row, normalised_values)``.

        ``outcome`` is ``created`` / ``updated`` / ``unchanged``; with ``dry_run`` nothing is
        written and ``row`` is the existing row (or ``None``). Invalid input raises
        ``ValidationError`` in both modes, so a dry run predicts the real run.
        """
        applies, arising, term, amount, note = validate_carry_forward(
            applies_to_fy=applies_to_fy,
            arising_fy=arising_fy,
            term=term,
            amount_inr=amount_inr,
            note=note,
        )
        values = {
            "applies_to_fy": applies,
            "arising_fy": arising,
            "term": term,
            "amount_inr": amount,
            "note": note,
        }
        existing = await self.carry_forward_repository.get_by_key(
            workspace_id, applies, arising, term
        )
        if existing is None:
            if dry_run:
                return "created", None, values
            row = await self.carry_forward_repository.create(
                TaxLossCarryForward(workspace_id=workspace_id, **values)
            )
            return "created", row, values
        # ``note`` is only replaced when one is supplied: omitting it keeps the existing text.
        new_note = note if note is not None else existing.note
        if Decimal(existing.amount_inr) == amount and existing.note == new_note:
            return "unchanged", existing, values
        if dry_run:
            return "updated", existing, values
        row = await self.carry_forward_repository.update(existing, amount_inr=amount, note=new_note)
        return "updated", row, values

    # ------------------------------------------------------------- profile

    async def get_profile(self, workspace_id: int) -> WorkspaceTaxProfile:
        return await self.profile_repository.get_or_create(workspace_id)

    async def update_profile(self, workspace_id: int, changes: dict) -> WorkspaceTaxProfile:
        row = await self.profile_repository.get_or_create(workspace_id)
        return await self.profile_repository.update(row, **changes)

    async def set_fx_overrides(
        self,
        workspace_id: int,
        entries: dict[str, str],
        *,
        overwrite: bool,
        apply: bool = True,
    ) -> FxOverrideResult:
        """Merge ``{key: rate}`` into the workspace's Rule 115 rates under a row lock.

        An existing key with a *different* value is kept unless ``overwrite`` is true; the
        same value is reported as unchanged. With ``apply=False`` nothing is written (and no
        profile row is created) -- the result is a preview of what would happen.
        """
        if apply:
            row = await self.profile_repository.get_or_create_locked(workspace_id)
            current = dict(row.fx_overrides or {})
        else:
            current = await self._fx_overrides(workspace_id)
            row = None
        result = FxOverrideResult(added=[], updated=[], skipped_existing=[], unchanged=[])
        merged = dict(current)
        for key, rate in sorted(entries.items()):
            if key not in current:
                result.added.append(key)
                merged[key] = rate
            elif current[key] == rate:
                result.unchanged.append(key)
            elif overwrite:
                result.updated.append(key)
                merged[key] = rate
            else:
                result.skipped_existing.append(key)
        if apply and row is not None and (result.added or result.updated):
            await self.profile_repository.update(row, fx_overrides=merged)
        return result

    # ---------------------------------------------------- Rule 115 FX reads
    # ``set_fx_rate`` writes user-provided Rule 115 rates into the workspace tax
    # profile (``fx_overrides``), keyed ``YYYY-MM-DD:CURRENCY``. These make every
    # stored rate queryable. Reads never create a profile row.

    async def _fx_overrides(self, workspace_id: int) -> dict:
        profile = await self.profile_repository.get(workspace_id)
        return dict(profile.fx_overrides or {}) if profile is not None else {}

    async def get_fx_rate(self, workspace_id: int, on_date: date, currency: str) -> str | None:
        """Stored Rule 115 rate (INR per 1 unit) for ``on_date`` + ``currency``, or None.

        Exact ``YYYY-MM-DD:CURRENCY`` match only -- no nearest-date fallback; the
        caller maps None to 404 / "not found".
        """
        code = normalize_currency_code(currency)
        value = (await self._fx_overrides(workspace_id)).get(f"{on_date.isoformat()}:{code}")
        return None if value is None else str(value)

    async def list_missing_fx_rates(
        self, workspace_id: int, from_date: date, to_date: date, currency: str
    ) -> list[date]:
        """Dates in ``[from_date, to_date]`` with no stored rate, ascending."""
        code = normalize_currency_code(currency)
        if to_date < from_date:
            raise ValidationError(detail="to_date must not be before from_date")
        if (to_date - from_date).days + 1 > MAX_FX_AUDIT_DAYS:
            raise ValidationError(detail=f"date range must not exceed {MAX_FX_AUDIT_DAYS} days")
        stored = await self._fx_overrides(workspace_id)
        missing: list[date] = []
        current = from_date
        while current <= to_date:
            if f"{current.isoformat()}:{code}" not in stored:
                missing.append(current)
            current += timedelta(days=1)
        return missing

    # ------------------------------------------------- account / holding flags

    async def set_account_market_scope(
        self,
        workspace_id: int,
        account_public_id: str,
        market_scope: str | None,
    ) -> Account:
        account = await self.account_repository.get_by_public_id(
            workspace_id, uuid.UUID(account_public_id)
        )
        if account is None:
            raise ValueError("Account not found")
        if account.account_type != "brokerage":
            raise ValueError(
                f"Account '{account.name}' is type '{account.account_type}'; "
                "market_scope only applies to brokerage accounts."
            )
        account.market_scope = market_scope
        account.updated_at = datetime.now(UTC)
        self.session.add(account)
        await self.session.flush()
        return account

    async def set_instrument_country_override(
        self,
        workspace_id: int,
        instrument_public_id: str,
        country: str | None,
    ) -> Instrument:
        instrument = await self.instrument_repository.get_by_public_id(
            workspace_id, uuid.UUID(instrument_public_id)
        )
        if instrument is None:
            raise ValueError("Instrument not found")
        instrument.exchange_country_override = country
        instrument.updated_at = datetime.now(UTC)
        self.session.add(instrument)
        await self.session.flush()
        return instrument

    async def list_account_instruments(
        self,
        workspace_id: int,
        account_public_id: str,
    ) -> list[Instrument]:
        """Instruments held in an account, for the MCP status tool."""
        account = await self.account_repository.get_by_public_id(
            workspace_id, uuid.UUID(account_public_id)
        )
        if account is None or account.id is None:
            return []
        orders, _ = await self.order_repository.list_by_workspace(
            workspace_id, limit=100000, offset=0, account_id=account.id
        )
        symbols = {o.symbol.upper() for o in orders if o.account_id == account.id}
        if not symbols:
            return []
        # Resolve by symbol, not by the order's instrument_id: the
        # workspace-scoped copy (which carries the override) shadows the
        # global reference row, and the two can have different ids.
        rows = await self.instrument_repository.get_by_symbols(workspace_id, symbols)
        return sorted(rows.values(), key=lambda i: i.symbol.upper())


def exchange_country_for(name: str | None) -> str | None:
    """The country for an exchange name, or None if unrecognised."""
    return resolve_exchange(name)[1]
