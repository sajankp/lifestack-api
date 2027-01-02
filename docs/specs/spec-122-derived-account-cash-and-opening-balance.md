# Spec-122: Derived Cash Balances and Account Opening Balance

**Created:** 2027-01-02
**Status:** Implemented
**Scope:** `lifestack-api` (`app/finance/`, `app/investing/`, `app/spending/`, `app/imports/`, `app/capture/`, `app/mcp/`, `alembic/`, `scripts/`), `lifestack-web` (`src/types/finance.ts`, `src/components/settings/AccountsSettingsTab.tsx`, `src/components/finance/AccountDetailView.tsx`), and docs (`docs/domain/cash-model-ledger-snapshots-reconciliation.md`)

---

## 1. Problem

Brokerage cash currently lives in `investing_cash_balances`, an append-only chain of precomputed absolute balances (`balance_n = balance_{n-1} + delta_n`). This creates recurring correctness and UX failures:

1. **Historical deletes and edits are blocked:** Deleting or editing an older transfer (`CapitalTransferService._check_no_newer_snapshot`) or dividend (`DividendService._check_no_newer_snapshot`) raises `409 ConflictError` whenever *any* newer snapshot exists for that `(account, currency)`.
2. **Deleting orders makes the block worse:** `InvestingOrderService.delete_order` appends a new reversing snapshot (`created_at = now`) rather than removing the original row, leaving even more newer snapshots behind and keeping earlier transfers/dividends permanently blocked.
3. **No UI exists for `investing_cash_balances`:** `lifestack-web` no longer mounts a Cash tab, so users have no UI path to view, adjust, or remove blocking snapshot rows (nor to enter an opening balance).
4. **Two independent money stores drift:** Spending accounts already derive their balance directly from events, while brokerage accounts maintain a brittle derived snapshot chain that required repeated hardening (`spec-048`, `spec-049`, `spec-050`, `spec-073`, and the 2026-10-16 / 2026-11-07 fixes).

---

## 2. Goals & Approved Design Decisions

1. **Single derived cash model across all accounts:**
   Every account gets an `opening_balance` (default `0`, from the beginning of time — **no** `opening_balance_as_of` column).
   - **Spending accounts (`bank`, `wallet`, `card`, `gift_card`):**
     `balance = opening_balance + SUM(income) - SUM(expense) + SUM(transfer_in.net_amount_received) - SUM(transfer_out.gross_amount)`
   - **Brokerage accounts (`brokerage`):**
     `balance = opening_balance + SUM(income) - SUM(expense) + SUM(transfer_in.net_amount_received) - SUM(transfer_out.gross_amount) + SUM(sell.net_amount) - SUM(buy.net_amount) + SUM(dividend.net_amount)`
     *(where dividends are included when `COALESCE(credit_account_id, account_id) == account_id` and credited to a brokerage account; bank/wallet dividends already appear as `spending_transactions` income rows).*
   - **Historical `as_of` derivation** (for `PerformanceService` snapshots / `_live_cash_total(as_of=...)`): apply the exact same formula filtering:
     - `SpendingTransaction.occurred_at <= as_of`
     - `CapitalTransfer.occurred_at <= as_of`
     - `InvestingOrder.occurred_at <= as_of`
     - `Dividend.pay_date <= as_of.date()` (matching the existing midnight-UTC `as_of` semantics in `DividendService._credit_cash`).
     - *(Note: `opening_balance` applies from the beginning of time, so it is always included.)*
2. **Initial balance lives in Account Settings only:**
   No new anchors table or anchor management UI. Users set/edit `opening_balance` directly in `AccountsSettingsTab` (both Create and Edit forms).
3. **`investing_cash_balances` table is kept untouched, made redundant and read-only:**
   - Do **not** drop the table or delete/mutate existing rows (preserves full audit history and enables lossless rollback).
   - Stop all active internal reads and writes against `investing_cash_balances`.
   - Freeze `POST /v1/investing/cash-balances`, `PATCH /v1/investing/cash-balances/{id}`, and `DELETE /v1/investing/cash-balances/{id}` as **read-only** (returning `410 Gone` with a detail directing callers to Account Settings `opening_balance`); keep `GET /v1/investing/cash-balances` working read-only against legacy rows.
4. **Read-only validation script before and after cutover:**
   Ship a dry-run script comparing every account's legacy `investing_cash_balances` snapshot against its new derived counterpart so the maintainer can verify parity and spot accounts that need attention (or an `opening_balance`).

---

## 3. Detailed Specification

### 3.1 Schema & Migration (`lifestack-api`)

- **`app/finance/models.py` (`Account`):**
  - Add `opening_balance: Decimal = Field(default=Decimal("0"), sa_type=sa.Numeric(precision=14, scale=2), sa_column_kwargs={"server_default": "0", "nullable": False})`.
  - Allow negative values (e.g., credit cards carrying an initial balance owed).
  - Match `CapitalTransfer` numeric precision (`Numeric(14, 2)`).
  - No `opening_balance_as_of` column.
- **Alembic migration:**
  - `upgrade()`: `op.add_column("accounts", sa.Column("opening_balance", sa.Numeric(14, 2), nullable=False, server_default="0"))`.
  - `downgrade()`: `op.drop_column("accounts", "opening_balance")`.
  - Existing rows default to `0`, leaving every existing spending account balance unchanged.
  - `investing_cash_balances` is **not** altered, truncated, or dropped.
- **`app/finance/schemas.py`:**
  - `AccountCreate`: add `opening_balance: Decimal = Field(default=Decimal("0"), max_digits=14, decimal_places=2)` (reject `NaN`/infinite via Pydantic Decimal rules; reject explicit `null` in `AccountUpdate`).
  - `AccountUpdate`: add `opening_balance: Decimal | None = Field(default=None, max_digits=14, decimal_places=2)`. Reject explicit `null` with `ValidationError(detail="opening_balance cannot be null")`.
  - `AccountResponse`: add `opening_balance: Decimal = Decimal("0")`.
- **`app/finance/account_service.py`:**
  - Persist `opening_balance` in `create_account` and `update_account` (included in audit log `before`/`after` snapshots).
  - Invalidate today's `PortfolioSnapshot` and `NetWorthSnapshot` when `opening_balance` changes on an account (same pattern as other cash-affecting mutations).
  - Keep `investing_cash_balances` in `AccountRepository.is_account_in_use` while the FK `fk_investing_cash_balances_account_workspace` still exists, preventing a DB `IntegrityError` if someone attempts to hard-delete a legacy account that owns frozen snapshot rows.

### 3.2 Shared Derived Cash Read Layer (`lifestack-api`)

Add a single canonical derived-cash query helper (so `NetWorthService`, `PerformanceService`, `InvestingSummaryService`, `InvestingOrderService`, `capture`, and `mcp` all share one definition and cannot diverge):

- **Single account (`account_id`, optional `as_of`):**
  Computes `opening_balance + tx_net + transfer_net + (orders_net + dividend_net if brokerage)` scoped by `workspace_id`, filtering event currency against `account.default_currency_code` on brokerage accounts (guarding against any pre-spec-050 multi-currency anomalies, reported by the validation script).
- **Bulk workspace (`workspace_id`, optional `account_ids` / `account_types`, optional `as_of`):**
  Uses O(1) grouped queries (mirroring `AccountRepository.get_spending_balances_bulk`):
  1. `accounts` (`id`, `public_id`, `name`, `account_type`, `default_currency_code`, `opening_balance`, `is_active`)
  2. `spending_transactions` grouped by `account_id`
  3. `capital_transfers` inflows grouped by `to_account_id` (and outflows grouped by `from_account_id`)
  4. `investing_orders` grouped by `account_id` (brokerage accounts)
  5. `investing_dividends` grouped by `COALESCE(credit_account_id, account_id)` (brokerage accounts)
  - Returns one entry per brokerage account `(account_id, currency_code, balance, as_of)` using the existing lightweight value object shape (so `SummaryPrefetch` in `spec-118` continues avoiding duplicate workspace reads).
  - `as_of` on the returned object is the requested `as_of` timestamp (or latest contributing event timestamp / `account.updated_at` when live; `None` if no events exist).
- **Call sites switched off `investing_cash_balances`:**
  1. `app/finance/repository.py`: `get_spending_balance` and `get_spending_balances_bulk` include `Account.opening_balance`.
  2. `app/spending/repository.py`: `get_account_net_balance` includes `Account.opening_balance` when `from_date is None` (unbounded running balance / paginated tail computation), so `AccountDetailView` ledger running balances match account balances. *(Wait: when `from_date` is set for a date-range net-flow query, `opening_balance` is excluded because a range delta is not a lifetime balance — note this explicitly in the docstring.)*
  3. `app/finance/net_worth_service.py`: `investing_accounts` and `SummaryPrefetch` come from the derived brokerage cash helper instead of `cash_balance_repo.get_latest_per_account_currency`.
  4. `app/investing/performance_service.py`: `create_snapshot` (line 96), line 501, `_live_cash_total` (line 821), and `InvestingSummaryService.get_summary` (line 946) read derived brokerage cash (with `as_of` filtering for historical snapshot dates).
  5. `app/investing/order_service.py`: `_get_cash_balance` reads derived brokerage cash for buy-order insufficient-cash checks. *(Note: during `update_order`, `available_cash = derived_current_cash + old_cash_reversal` keeps working identically.)*
  6. `app/capture/tools_finance.py`: `get_investing_cash_balances` returns derived brokerage cash (active brokerage accounts, same response shape).
  7. `app/mcp/tools/finance.py`: `get_investing_cash_balances` returns derived brokerage cash; update tool docstring and `app/tests/mcp_surface/golden_catalog.json`.
  8. `app/finance/repository.py` (`get_reconciliation_summary`): `projected_balance` includes `Account.opening_balance`. Because `investing_cash_balances` is retired as a live source, `snapshot_balance`, `snapshot_as_of`, and `discrepancy` return `None` (no false drift against a frozen legacy table).

### 3.3 Stop All Derived Snapshot Writes & Remove Blocking Guards

- **`app/finance/transfer_service.py`:**
  - Remove `InvestingCashBalance` writes in `create_transfer` and `update_transfer`.
  - Remove `InvestingCashBalance` deletes in `delete_transfer`.
  - Remove `_check_no_newer_snapshot` and `_check_no_newer_snapshot_for_account` (no more `409` on historical transfer edit/delete).
  - Keep `StatementService.break_matches_for_transfer` (spec-078 unaffected).
- **`app/investing/dividend_service.py`:**
  - Remove `_credit_cash` and `CashBalance` deletion in `delete_dividend` and `_update_dividend_loaded`.
  - Remove `_check_no_newer_snapshot` (no more `409` on historical dividend edit/delete).
  - Keep `_credit_spending` for non-brokerage credit accounts untouched.
- **`app/investing/order_service.py`:**
  - Remove `_update_cash_balance` calls in `create_order`, `delete_order`, and `update_order`.
  - Keep chronological FIFO lot replay (`_replay_orders`), corporate actions (already cash-neutral), and insufficient-cash check on buy orders (now reading derived cash).
- **`app/imports/finance_transfers_import.py` & `app/imports/commit_service.py` & `app/imports/investing_orders_import.py`:**
  - Stop creating `InvestingCashBalance` rows during transfer import commits.
  - Stop deleting `investing_cash_balances` rows during transfer/order import rollbacks (existing rows remain untouched audit records; derived cash updates automatically when the underlying transfer/order rows are deleted).
- **`app/investing/router_holdings.py` (`/investing/cash-balances`):**
  - `GET /v1/investing/cash-balances`: unchanged (read-only view of legacy rows).
  - `POST`, `PATCH`, `DELETE /v1/investing/cash-balances*`: return `410 Gone` with detail `"Cash balance snapshots are retired and read-only. Set the account's opening_balance in Account Settings instead."`.
  - Invalidating today's `PortfolioSnapshot` / `NetWorthSnapshot` stays wired on all transfer, dividend, order, and import-rollback mutations.

### 3.4 Read-Only Validation / Parity Script (`lifestack-api/scripts/`)

Create `scripts/validate_derived_cash.py` (strictly read-only — never writes to the database, no `--apply` flag):

- Checks **every** active and inactive account in the requested `--workspace-id` (or all workspaces if omitted):
  - **Spending accounts (`bank`, `wallet`, `card`, `gift_card`):**
    - Computes `derived_balance` (`opening_balance + income - expense + transfer_in - transfer_out`).
    - If legacy `investing_cash_balances` rows exist for the account, shows `latest_snapshot_balance`, `latest_snapshot_as_of`, and `diff = latest_snapshot_balance - derived_balance`.
  - **Brokerage accounts (`brokerage`):**
    - Computes `derived_balance` (`opening_balance + income - expense + transfer_in - transfer_out + sells - buys + dividends`).
    - Fetches the latest legacy `investing_cash_balances` row (`latest_snapshot_balance`, `latest_snapshot_as_of`, `trigger_type`).
    - Prints `diff = latest_snapshot_balance - derived_balance` and `suggested_opening_balance = opening_balance + diff` (the exact `opening_balance` that would reproduce the legacy snapshot, **for human review only** — not blindly recommended if the legacy snapshot was stale!).
- **Attention flags per account** (so the operator immediately sees *why* an account differs):
  - `MULTI_CURRENCY_SNAPSHOTS`: legacy `investing_cash_balances` has >1 currency on this account.
  - `CURRENCY_MISMATCH`: any transfer, order, dividend, or legacy snapshot currency differs from `account.default_currency_code`.
  - `PRE_SPEC_049_OUTFLOW`: outbound brokerage transfer has no matching from-side legacy snapshot row (explains why legacy snapshot was higher than derived cash).
  - `MANUAL_SNAPSHOT_PRESENT`: legacy table contains non-derived (`trigger_type IS NULL` or not in `transfer`/`order`/`dividend`) rows whose manual offset may need to be moved into `opening_balance`.
  - `LEGACY_DRIFT_SUSPECTED`: mismatch exists without manual snapshots or pre-spec-049 outflows (likely caused by prior mid-chain delete/edit bugs — verify against real broker statement!).
  - `NEGATIVE_DERIVED_BALANCE`: `derived_balance < 0` on a brokerage account (strong signal of a missing deposit transfer or missing `opening_balance`).
- **Output & exit code:**
  - Summary table + counts (`total`, `ok`, `needs_attention`, `no_legacy_snapshot`).
  - Exit code `0` when all accounts match and have zero attention flags; `1` otherwise.
- **`scripts/audit_brokerage_cash.py` / `app/investing/cash_audit.py`:**
  - Keep existing read-only code in place (or mark deprecated in docstring pointing to `validate_derived_cash.py`) so historical references don't break; `--apply` refuses to write once `/investing/cash-balances` is frozen (or note deprecation in spec — no production writes).

### 3.5 Frontend (`lifestack-web`)

- **`src/types/finance.ts`:**
  - Add `opening_balance: z.union([z.string(), z.number()]).transform(String).default('0')` (matching repo Zod convention) to `AccountSchema`.
  - Add `opening_balance?: string | number` to `AccountCreate` and `AccountUpdate`.
- **`src/components/settings/AccountsSettingsTab.tsx`:**
  - Add an **Initial balance** numeric input (`data-testid="master-account-opening-balance"` on Create and `master-account-edit-opening-balance` on Edit) beside Currency/Type.
  - Show a short helper line: *"Balance before your first recorded entry in this account (negative allowed for cards). Changing it updates the live balance immediately."*
  - Invalidate `queryKeys.finance.netWorth()` and `queryKeys.investing.summary()` / performance keys alongside account keys on create/update when `opening_balance` changes.
- **`src/components/finance/AccountDetailView.tsx`:**
  - Update the "Why this balance?" panel copy so when `snapshot_balance == null`, it explains the balance is computed directly from the account's initial balance and recorded activity (no longer implying a missing snapshot is pending).
  - Verify the running balance table displays correctly when an account has a non-zero `opening_balance`.
- **`src/services/investing.ts`:**
  - Keep read helper types untouched or mark cash-balance write methods deprecated (unused in UI).

---

## 4. Retroactivity, Data Safety & Rollback

- **Zero destructive migration:** `investing_cash_balances` and all existing rows remain intact in PostgreSQL. No historical ledger rows (`spending_transactions`, `capital_transfers`, `investing_orders`, `investing_dividends`) are modified or deleted.
- **Non-retroactive cutover:** Adding `accounts.opening_balance` with default `0` does not guess or backfill any account's starting balance.
- **Cutover checklist (run manually by maintainer — never executed automatically by agents against prod):**
  1. Deploy schema + run `uv run python -m scripts.validate_derived_cash --all` (read-only) to inspect every account's legacy snapshot vs. derived balance and attention flags.
  2. Verify each flagged account against the real bank/broker statement, and enter the true `opening_balance` in **Settings → Accounts** (do **not** blindly copy stale legacy drift).
  3. Re-run `validate_derived_cash.py` until every account is verified.
- **Rollback:** Because `investing_cash_balances` is never dropped or mutated, reverting the code restores the previous snapshot-based reads immediately (any transactions entered while on derived cash would simply need a one-time manual catch-up if rolling back after live writes).

---

## 5. Out of Scope

- Dropping, renaming, or truncating the `investing_cash_balances` table.
- Adding `opening_balance_as_of` or multiple dated checkpoint/anchor rows.
- Adding a new anchors / cash-snapshots management UI.
- Changing FIFO lot replay (`_replay_orders`), corporate actions (`spec-051`), or bank statement matching (`spec-078`).
- Changing `net_worth_snapshots` or `portfolio_snapshots` historical daily chart series (only today's snapshot is invalidated on mutation, same as existing behavior).
- Modifying auth, CSRF, or security code.
- Adding any new third-party dependencies.
- Changing the `daily_change` holdings-vs-cash scope (existing open product question).
- Running any script or mutation against the production database.

---

## 6. Verification Plan

1. **Backend (`lifestack-api`, Red → Green):**
   - **Account `opening_balance`:** create/update/get returns `opening_balance`; negative allowed; explicit `null` rejected with `422`; invalidates today's snapshots.
   - **Derived cash (all account types):** `opening_balance` included in `get_spending_balance`, `get_spending_balances_bulk`, `get_account_net_balance` (when `from_date is None`, excluded when `from_date` is set), `NetWorthService`, `InvestingSummaryService`, `PerformanceService` (including historical `as_of` filtering), `capture`, and `mcp`.
   - **Unblocked edits & deletes:**
     - Create Transfer → Buy Order → Dividend → Sell Order → Delete Transfer returns `200/204` (no `409`) and immediately reflects the new derived balance everywhere.
     - Delete Dividend after newer orders returns `204` and immediately updates cash.
     - Delete Order writes **zero** rows to `investing_cash_balances` and immediately restores cash.
     - Bulk transfer import commit and rollback write/delete **zero** rows in `investing_cash_balances`.
   - **Frozen endpoints:** `GET /v1/investing/cash-balances` still returns legacy rows; `POST`/`PATCH`/`DELETE /v1/investing/cash-balances*` return `410`.
   - **Validation script (`scripts/validate_derived_cash.py`):** unit/integration tests covering matching account, drifting brokerage account, `MULTI_CURRENCY_SNAPSHOTS`, `CURRENCY_MISMATCH`, `PRE_SPEC_049_OUTFLOW`, `MANUAL_SNAPSHOT_PRESENT`, `LEGACY_DRIFT_SUSPECTED`, and `NEGATIVE_DERIVED_BALANCE`; confirm script performs zero writes.
   - **Full suite:** `uv run pytest --cov=app --cov-report=term-missing -q` (≥ 80% coverage) and `uv run ruff check . && uv run ruff format .`.
   - Update `app/tests/mcp_surface/golden_catalog.json` for updated `get_investing_cash_balances` description.
   - Update `docs/domain/cash-model-ledger-snapshots-reconciliation.md` change log in the same pass.
2. **Frontend (`lifestack-web`, Red → Green):**
   - `AccountsSettingsTab.test.tsx`: create & edit account with `opening_balance` (including `0` and negative values for cards), verify payload and query invalidation.
   - `AccountDetailView.test.tsx`: verify "Why this balance?" copy when `snapshot_balance` is `null` and running balance with `opening_balance`.
   - Full suite: `npm test -- --run`, `npm run build`, `npm run lint` (≥ 70% line coverage).
3. **E2E (`lifestack-e2e`):**
   - Golden scenario: create brokerage account with `opening_balance`, transfer in, buy, record dividend, sell, then delete the older transfer and dividend — verify zero `409` errors and Net Worth / Investing / Account Ledger all agree.
