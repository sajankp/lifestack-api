# spec-118 — Cut duplicate workspace reads in the hot read paths

**Status:** Implemented
**Date:** 2026-12-17
**Scope:** `lifestack-api` (backend only)

> **Note on the original brief.** The first pass at this work was triggered by a
> Grafana reading that showed 45 slow queries/hour and 8-27 s p95 on the financial
> routes. That reading was **wrong**: the Prometheus window straddled the API
> container restart at the 16:45 UTC cutover, and `increase()` extrapolates across
> a counter reset. On a clean post-restart window the homelab shows **zero slow
> queries and zero 5xx** -- the move to 16 GB fixed the memory bottleneck. The
> remaining problem was always the duplicate fetching measured here, which the
> move did not touch because it was never memory-bound.

## Problem

After the Oracle VM (1 GB) → homelab (16 GB) cutover at **2026-12-17 16:45:43 UTC**, the
memory bottleneck that caused 15–50 s request stalls is gone:

| Gauge | Oracle VM | Homelab |
|---|---|---|
| `lifestack_host_memory_available_bytes` | ~0.2 GB | 8.7 GB |
| `lifestack_host_memory_pressure_some_avg10` | sustained > 50 % | 0 % |
| `process_resident_memory_bytes` (API) | 62 MB (mostly swapped out) | 231 MB (fully resident) |
| `lifestack_db_slow_queries_total` | 60 in the last 24 h | **0** in the clean post-cutover window |

Prometheus now shows **zero slow queries and zero 5xx** on the homelab. The infrastructure
bottleneck is fixed. What remains is an **application-layer** problem that the move did not
touch, because it is not memory-bound: the same rows are fetched **2–3× per request**.

Measured against the live production database (read-only, rolled back) on 2026-12-17:

```
NetWorthService._compute_net_worth : 21 statements, 46.4 ms wall, 23.7 ms SQL
InvestingSummaryService.get_summary : 13 statements, 28.8 ms wall, 14.0 ms SQL
```

The 21 statements of `_compute_net_worth` are only **12 distinct** SQL texts. The repeated
ones are:

| Statement | Times fetched | Wasted |
|---|---|---|
| `SELECT accounts … FROM accounts` | 3× | 2 |
| `SELECT count(*) … FROM (SELECT accounts …)` | 3× | 2 |
| `SELECT investing_cash_balances …` (latest per account/currency) | 3× | 2 |
| `SELECT DISTINCT ON … fx_rates …` (latest per pair) | 3× | 2 |
| `SELECT workspace_finance_settings …` | 2× | 1 |

### Where the duplication comes from

`NetWorthService._compute_net_worth` (`app/finance/net_worth_service.py:75`) fans out into
`InvestingSummaryService.get_summary` (`app/investing/performance_service.py:1028`), and
`_live_cash_total` (`app/investing/performance_service.py:950`) re-fetches the **same**
rows that its caller already has in hand:

1. `get_summary` loads accounts (`:1037`) and cash balances (`:1030`), then calls
   `_live_cash_total`, which loads accounts again (`:967`) and cash balances again (`:963`).
2. `_compute_net_worth` loads accounts (`:85`), cash balances (`:103`) and FX rates
   (`:123`), then `get_summary` loads them a second time, and `_live_cash_total` a third.
3. `AccountRepository.list_workspace_accounts` (`app/finance/repository.py:93`) always runs
   a `count(*)` sub-query, but every internal caller discards the total
   (`accounts, _ = await …`). The same is true of `HoldingRepository.get_all`
   (`app/investing/holding_repository.py:21`).

The result is that a single-user read of net worth issues **21 round trips where 12
distinct ones would do** — 9 of them pure duplicates.

### Why it is worth fixing now

The homelab makes every query fast enough that the duplicates no longer show up as
slow queries — but they are the reason the financial routes are still the slowest in the
product, and they scale linearly with the number of holdings, accounts and FX pairs.
Cutting them is a pure win with no behavioural change.

## Goals

- **G1** — A net-worth read issues each distinct query at most once.
- **G2** — A read that does not need a row count does not pay for a `count(*)`.
- **G3** — No behaviour change: identical responses, identical values.
- **G4** — The change is enforced by tests that count real SQL statements.

## Non-goals

- No new indexes. `pg_stat_statements` on production shows a max mean execution of **4.2 ms**
  over the whole workload — the queries are not slow, they are *repeated*. The skill's
  "do not add an index from the top-statement list alone" rule applies: the DB is tens of MB
  and a slow plan is unlikely.
- No caching layer, no materialised views. The dashboard already caches via
  `ResponseCache` (`spec-087`); the remaining win is removing round trips, not hiding them.
- No change to the MCP surface, the response schemas, or the public API.

## Design

### Fix 1 — Pass what the caller already has into `_live_cash_total`

`_live_cash_total` is a private helper of `app/investing/performance_service.py`. It
currently re-derives three things its callers already have. Give it optional
pre-fetched inputs so a caller that already loaded them does not load them again:

```python
async def _live_cash_total(
    workspace_id, reporting_currency, cash_repo, account_repo, fx_rate_repo,
    as_of=None,
    *,
    brokerage_account_ids=None,  # set[int] of brokerage account ids
    fx_lookup=None,              # dict[(base, quote)] -> FxRate
    fx_pairs=frozenset(),        # the pair set fx_lookup was fetched for
) -> Decimal | None
```

When a pre-fetched value is supplied it is used as-is; when it is `None` the helper
fetches it, so every existing call site keeps working unchanged.

`InvestingSummaryService.get_summary` already loads the brokerage account-id set
(`:1040`) and already computes an FX lookup for the currencies it converts (`:1168`).
It passes both down.

**Careful — two traps, both found while implementing:**

1. **The cash set is NOT shared.** `_live_cash_total`'s `as_of` argument is load-bearing:
   the snapshot path passes a *historical* snapshot date, so its cash query is
   `as_of <= end-of-that-day`. The cash that `get_summary` loads is the *latest* row per
   account/currency with no date bound. Handing the unbounded set to the helper would
   change the reported cash total on a historical snapshot. The cash query therefore
   stays per-caller.

2. **An FX lookup may only be reused when the query behind it covered every requested
   pair.** `conversion_rate` resolves direct → inverse → cross-via-USD. A lookup fetched
   for a narrower pair set can resolve to the *cross* rate where a fresh fetch would have
   found the *direct* one — a different number. So the prefetch carries `fx_pairs`, the
   pair set the lookup was fetched for, and reuse requires
   `required_pairs.issubset(fx_pairs)`. Checking only the pairs that happen to have rows
   would not be enough.

### Fix 2 — `_compute_net_worth` reuses the summary's already-loaded data

`NetWorthService._compute_net_worth` loads accounts, cash balances, workspace settings and
FX rates, then calls `summary_service.get_summary()`, which loads them again.

`get_summary` gains an optional `SummaryPrefetch` bundle carrying the accounts, the cash
balances, the reporting currency and the FX lookup (plus its pair set) the caller already
has. `_compute_net_worth` passes what it loaded.

The summary reuses each prefetched value only when it is provably equivalent:

- **accounts / cash balances** — used as-is.
- **reporting currency** — used as-is, including `None` (no reporting currency
  configured), which is why the bundle is a distinct object rather than a set of
  optional arguments: `None` must mean "no reporting currency", not "not provided".
- **FX lookup** — reused only when `required_pairs ⊆ fx_pairs` (see trap 2 above).
  `_compute_net_worth` builds its lookup from the **spending + cash** currencies while
  `get_summary` needs the **holding + cash** currencies, so the two sets are usually
  *different* and the summary fetches its own. When they happen to coincide the fetch is
  shared. Either way the numbers are unchanged.

**Careful:** `brokerage_ids` is tri-state. `None` means "there is no account repository,
so cash is not narrowed" (the pre-existing behaviour); an *empty set* means "there are
accounts but none is a brokerage account", which narrows the cash to nothing. Collapsing
those two cases would change the summary for a workspace with no brokerage account.

### Fix 3 — Do not pay for a `count(*)` nobody reads

`AccountRepository.list_workspace_accounts` and `HoldingRepository.get_all` both return
`(rows, total)` and always run the `count(*)` sub-query. Every internal caller writes
`rows, _ = await …`. Add a `get_all_rows` / `list_workspace_account_rows` sibling that
returns rows only, and switch the internal callers to it. The paginated router paths
(`app/finance/router.py:93`, `app/investing/router_holdings.py`) keep the counting
variant, because they need the total.

## Acceptance criteria

1. **`NetWorthService._compute_net_worth` issues each distinct statement once.** A
   DB-backed test counts real statements through SQLAlchemy's `before_cursor_execute`
   and asserts the count does not exceed the number of distinct statements.
2. **No `count(*)` on the account/holding read paths** unless the total is used.
3. **The response is unchanged.** The existing net-worth and investing-summary tests
   stay green; a new test asserts the values a net-worth read returns are identical
   before and after the change.
4. **A missing FX rate still yields `None`/`partial`, not a wrong number.** The
   existing FX-conversion tests stay green.
5. **Full suite green** with `pytest --cov=app --cov-fail-under=80`, and
   `pre-commit run --all-files` exits 0.

## Verification

- RED: the DB-backed statement-count tests fail before the change (they count the
  duplicates) and pass after it.
- The statement counts are measured against a real Postgres (testcontainers), not mocks,
  so the test fails for the production reason and not for a mock artefact.
- A duplicate is the same SQL **with the same parameters**. Two queries with the same
  text but different bind values (e.g. two different FX pair lists) are genuinely
  different reads and must not be collapsed — so the test keys on `(sql, params)`.
- The live production database is used only for the *measurement* below (read-only,
  rolled back); the tests run against the testcontainer.

## Measured result (production database, workspace 1, INR reporting, FX active)

| Path | Statements before | Statements after | Wall time |
|---|---|---|---|
| `/finance/net-worth` | 21 (13 distinct) | **11 (11 distinct)** | 42.9 ms → 24.8 ms |
| `/investing/summary` | 13 (10 distinct) | **8 (8 distinct)** | 24.5 ms → 22.3 ms |

Every duplicate is gone. The response payloads were compared field by field between the
baseline commit (`be8d2be`) and this branch against the same production database:
**identical** for net worth (13 fields), the net-worth snapshot (6 fields) and the
investing summary (9 fields).

## Risk

Low. The change is a plumbing change: the same rows are read, just once. The risk is a
behavioural difference if a pre-fetched value does not match what the helper would have
fetched — mitigated by keeping every existing call site on the fetch path and by the
value-equality test in acceptance criterion 3.

## Implementation order

Each on its own commit, each with its own RED test, on one `fix/` branch, so any single
step can be reverted alone:

| Commit | Change |
|---|---|
| `fbf9191` | spec + the RED statement-count tests |
| `60bf726` | Fix 3 — the `count(*)` removal |
| `395246d` | Fix 1 + Fix 2 — the prefetch bundle and `_live_cash_total` inputs |
