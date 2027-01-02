"""Read-only parity validator comparing legacy cash snapshots against derived cash (spec-122).

    uv run python -m scripts.validate_derived_cash [--workspace-id N] [--all]

Strictly read-only: never writes to the database and intentionally has no ``--apply`` flag.
"""

import argparse
import asyncio
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

import app.core.database.models  # noqa: F401
from app.application.cash_balance import compute_brokerage_cash_balances
from app.core.database import postgres
from app.finance.models import Account, AccountType, CapitalTransfer
from app.finance.repository import AccountRepository
from app.investing.models import CashBalance, Dividend, InvestingOrder

ZERO = Decimal("0.00")
DERIVED_TRIGGERS = frozenset({"transfer", "order", "dividend"})


@dataclass(frozen=True)
class AccountParityReport:
    workspace_id: int
    account_id: int
    account_name: str
    account_type: str
    currency: str
    is_active: bool
    opening_balance: Decimal
    derived_balance: Decimal
    legacy_snapshot_balance: Decimal | None
    legacy_snapshot_as_of: datetime | None
    legacy_trigger_type: str | None
    diff: Decimal | None
    suggested_opening_balance: Decimal | None
    flags: tuple[str, ...]


def _account_type_str(value: object) -> str:
    return value.value if hasattr(value, "value") else str(value)


async def validate_derived_cash(
    session: AsyncSession,
    workspace_id: int | None = None,
) -> list[AccountParityReport]:
    """Compare every account's derived balance against its latest legacy snapshot."""
    stmt = select(Account).order_by(Account.workspace_id, Account.name, Account.id)
    if workspace_id is not None:
        stmt = stmt.where(Account.workspace_id == workspace_id)
    accounts = [a for a in (await session.execute(stmt)).scalars().all() if a.id is not None]
    if not accounts:
        return []

    by_ws: dict[int, list[Account]] = {}
    for account in accounts:
        by_ws.setdefault(account.workspace_id, []).append(account)

    account_repo = AccountRepository(session)
    reports: list[AccountParityReport] = []

    for ws_id, ws_accounts in sorted(by_ws.items()):
        spending_ids = [
            a.id
            for a in ws_accounts
            if a.id is not None and _account_type_str(a.account_type) != AccountType.brokerage.value
        ]
        spending_bulk = (
            await account_repo.get_spending_balances_bulk(ws_id, spending_ids)
            if spending_ids
            else {}
        )
        brokerage_rows = await compute_brokerage_cash_balances(session, ws_id, accounts=ws_accounts)
        brokerage_by_id = {row.account_id: row for row in brokerage_rows}

        for account in ws_accounts:
            assert account.id is not None
            acct_type = _account_type_str(account.account_type)
            currency = account.default_currency_code.upper()
            opening = Decimal(str(account.opening_balance or ZERO)).quantize(Decimal("0.01"))

            if acct_type == AccountType.brokerage.value:
                derived_row = brokerage_by_id.get(account.id)
                derived_balance = derived_row.balance if derived_row is not None else opening
            else:
                derived_balance = spending_bulk.get(account.id, (opening, 0, 0, None, None))[0]
                derived_balance = Decimal(str(derived_balance)).quantize(Decimal("0.01"))

            legacy_rows = (
                (
                    await session.execute(
                        select(CashBalance)
                        .where(
                            CashBalance.workspace_id == ws_id,
                            CashBalance.account_id == account.id,
                        )
                        .order_by(CashBalance.created_at.desc(), CashBalance.id.desc())
                    )
                )
                .scalars()
                .all()
            )

            latest_legacy = legacy_rows[0] if legacy_rows else None
            legacy_balance = (
                Decimal(str(latest_legacy.balance)).quantize(Decimal("0.01"))
                if latest_legacy is not None
                else None
            )
            legacy_as_of = latest_legacy.as_of if latest_legacy is not None else None
            legacy_trigger = latest_legacy.trigger_type if latest_legacy is not None else None

            diff = (legacy_balance - derived_balance) if legacy_balance is not None else None
            suggested_ob = (opening + diff) if diff is not None else None

            flags: list[str] = []
            legacy_currencies = {row.currency.upper() for row in legacy_rows}
            if len(legacy_currencies) > 1:
                flags.append("MULTI_CURRENCY_SNAPSHOTS")

            mismatch = any(c != currency for c in legacy_currencies)
            if not mismatch:
                mismatch = await _has_currency_mismatch(session, ws_id, account.id, currency)
            if mismatch:
                flags.append("CURRENCY_MISMATCH")

            has_manual_snapshot = any(
                row.trigger_type is None or row.trigger_type not in DERIVED_TRIGGERS
                for row in legacy_rows
            )
            if has_manual_snapshot:
                flags.append("MANUAL_SNAPSHOT_PRESENT")

            has_pre_049_outflow = False
            if acct_type == AccountType.brokerage.value:
                has_pre_049_outflow = await _has_pre_spec_049_outflow(
                    session, ws_id, account.id, legacy_rows
                )
                if has_pre_049_outflow:
                    flags.append("PRE_SPEC_049_OUTFLOW")

            if (
                diff is not None
                and diff != ZERO
                and not has_manual_snapshot
                and not has_pre_049_outflow
            ):
                flags.append("LEGACY_DRIFT_SUSPECTED")

            if acct_type == AccountType.brokerage.value and derived_balance < ZERO:
                flags.append("NEGATIVE_DERIVED_BALANCE")

            reports.append(
                AccountParityReport(
                    workspace_id=ws_id,
                    account_id=account.id,
                    account_name=account.name,
                    account_type=acct_type,
                    currency=currency,
                    is_active=account.is_active,
                    opening_balance=opening,
                    derived_balance=derived_balance,
                    legacy_snapshot_balance=legacy_balance,
                    legacy_snapshot_as_of=legacy_as_of,
                    legacy_trigger_type=legacy_trigger,
                    diff=diff,
                    suggested_opening_balance=suggested_ob,
                    flags=tuple(flags),
                )
            )

    return reports


async def _has_currency_mismatch(
    session: AsyncSession, workspace_id: int, account_id: int, currency: str
) -> bool:
    in_mismatch = (
        await session.execute(
            select(CapitalTransfer.id)
            .where(
                CapitalTransfer.workspace_id == workspace_id,
                CapitalTransfer.to_account_id == account_id,
                func.upper(CapitalTransfer.to_currency_code) != currency,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if in_mismatch is not None:
        return True

    out_mismatch = (
        await session.execute(
            select(CapitalTransfer.id)
            .where(
                CapitalTransfer.workspace_id == workspace_id,
                CapitalTransfer.from_account_id == account_id,
                func.upper(CapitalTransfer.from_currency_code) != currency,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if out_mismatch is not None:
        return True

    order_mismatch = (
        await session.execute(
            select(InvestingOrder.id)
            .where(
                InvestingOrder.workspace_id == workspace_id,
                InvestingOrder.account_id == account_id,
                func.upper(InvestingOrder.currency) != currency,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if order_mismatch is not None:
        return True

    div_mismatch = (
        await session.execute(
            select(Dividend.id)
            .where(
                Dividend.workspace_id == workspace_id,
                func.coalesce(Dividend.credit_account_id, Dividend.account_id) == account_id,
                func.upper(Dividend.currency) != currency,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    return div_mismatch is not None


async def _has_pre_spec_049_outflow(
    session: AsyncSession,
    workspace_id: int,
    account_id: int,
    legacy_rows: list[CashBalance],
) -> bool:
    outflows = (
        (
            await session.execute(
                select(CapitalTransfer.public_id).where(
                    CapitalTransfer.workspace_id == workspace_id,
                    CapitalTransfer.from_account_id == account_id,
                    CapitalTransfer.from_module == "investing",
                )
            )
        )
        .scalars()
        .all()
    )
    if not outflows:
        return False
    snap_refs = {row.trigger_ref for row in legacy_rows if row.trigger_ref is not None}
    return any(public_id not in snap_refs for public_id in outflows)


async def _run(workspace_id: int | None, show_all: bool) -> int:
    async with postgres.async_session_maker() as session:
        reports = await validate_derived_cash(session, workspace_id=workspace_id)

    total = len(reports)
    no_snapshot = sum(1 for r in reports if r.legacy_snapshot_balance is None)
    needs_attention = sum(1 for r in reports if r.flags or (r.diff is not None and r.diff != ZERO))
    ok = (
        total
        - needs_attention
        - sum(1 for r in reports if r.legacy_snapshot_balance is None and not r.flags)
    )

    print(
        f"{total} account(s) checked: {ok} ok, {needs_attention} need attention, "
        f"{no_snapshot} without legacy snapshot"
    )
    for r in reports:
        flagged = bool(r.flags) or (r.diff is not None and r.diff != ZERO)
        if not show_all and not flagged:
            continue
        legacy_str = (
            f"{r.legacy_snapshot_balance} ({r.legacy_trigger_type or 'manual'})"
            if r.legacy_snapshot_balance is not None
            else "none"
        )
        diff_str = f"{r.diff:+}" if r.diff is not None else "n/a"
        suggested_str = (
            f" suggested_opening_balance={r.suggested_opening_balance}"
            if r.diff is not None and r.diff != ZERO
            else ""
        )
        flags_str = f" flags={','.join(r.flags)}" if r.flags else ""
        print(
            f"ws={r.workspace_id} acct_id={r.account_id} {r.account_name} "
            f"[{r.account_type}/{r.currency}] active={r.is_active} "
            f"opening={r.opening_balance} derived={r.derived_balance} "
            f"legacy={legacy_str} diff={diff_str}{suggested_str}{flags_str}"
        )
    return 1 if needs_attention > 0 else 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--workspace-id", type=int, default=None)
    parser.add_argument("--all", action="store_true", help="include accounts with zero issues")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(_run(args.workspace_id, args.all)))


if __name__ == "__main__":
    main()
