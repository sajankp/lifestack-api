# Spec-116: Live Exposure Charts, Single Look-Through Source, and Country MCP Coverage

**Created:** 2026-12-07
**Status:** Implemented (2026-12-07) — full suite passed (2307 passed, 90% coverage)
**Scope:** `lifestack-api` (analytics, company/constituent services, MCP research/write tools), `lifestack-web` (Exposure tab, `PortfolioAllocationCard`, `ThemeSplitCard`, new `CountrySplitCard`), `lifestack-e2e` (Exposure tab tests)
**Depends on / Reconciles:** `spec-012`, `spec-083`, `spec-100`, `spec-105`, `spec-107`, `spec-113`

---

## 1. Problems (verified against `main` on 2026-12-07)

### 1.1 Report snapshot chart on the Exposure tab (`spec-107`, `spec-113`)
- `spec-113 §5.3` removed `PortfolioReportCards.tsx` (including `TaxBucketsCard`, `LrsHeadroomCard`, `HarvestCandidatesCard`, and the empty report-backed `CountrySplitCard`), leaving only **Portfolio Allocation** (Asset Classes / Sectors) and **Exposure (Look-through)** sourced from live LifeStack data.
- However, `spec-113 §5.3` moved `ThemeSplitCard` into `ExposureTab.tsx` still reading `latestReport.theme_weights` from `GET /investing/portfolio-reports` (`spec-107`):
  1. It displays an older report snapshot rather than live holdings and theme tags, and completely ignores the Exposure tab's **As of date** selector.
  2. It disappears entirely if no `PortfolioReport` exists, even when holdings have `HoldingThemeTag`s (`spec-105`).
  3. `PortfolioReport.theme_weights` is unvalidated JSON — some callers/tests write `0–1` fractions (`{"equity": "0.60"}`) while `ThemeSplitCard.tsx` assumes `0–100` percentages (`totalWeight < 99.5` renders `"1% grouped, 99% not itemised"`).

### 1.2 No live Country Split chart in the UI (`spec-105`, `spec-113`)
- `GET /investing/analytics/lookthrough-exposure` (`spec-105`) already computes `by_country`, and `get_lookthrough_exposure` exposes it over MCP, but `lifestack-web` has **no** live Country Split chart after `spec-113` removed the old report-based `CountrySplitCard`.

### 1.3 Country mapping gaps and incomplete MCP update tools (`spec-083`, `spec-100`, `spec-105`)
- `country_label(company)` in `app/investing/theme_service.py` returns `company.country_code or isin_to_country_code(isin) or "Unknown"` without stripping or uppercasing `company.country_code`, so `"us"` vs `"US"` can split buckets.
- Company creation paths (`HoldingService`, `MarketDataService`, `ConstituentService`, `investing_constituents_import`) do not copy `country_code` from `ReferenceSecurity` (`securities.json.gz` carries `country_code` for 31,659 rows: `IN`, `US`, `GB`) when creating a `Company`.
- Ticker-only holdings/constituents (common for US equities in constituent CSVs/snapshots without ISINs) end up with `country_code=None` and `isin=None`, falling into `"Unknown"`.
- MCP gaps for keeping country & theme data current inside LifeStack:
  - `write_investment_constituent_snapshot` (`InstrumentConstituentCreate`) accepts `sector` and `industry`, **not** `country_code`.
  - `set_company_details` edits `name` and `isin`, **not** `country_code`; `set_company_sector` accepts `country_code` only if `sector` is also provided (`sector` is required on every row). Thus an MCP agent cannot set `country_code` on a company whose sector isn't being changed in the same call without re-sending `sector`.

### 1.4 Inconsistencies on the Exposure tab & backend analytics (`spec-012`, `spec-100`, `spec-105`)
1. **Donut center mismatch in `PortfolioAllocationCard` (Sectors view):**
   - `PerformanceService.get_allocation_breakdown` returns `total_portfolio_value = holdings_value + cash_value`, while `AnalyticsService.sector_allocation` explicitly excludes cash so `sectors[*].value` sums to `holdings_value`.
   - `PortfolioAllocationCard.tsx` always shows `total_portfolio_value` in the donut center, so in **Sectors** view the center total disagrees with the sum of the sector rows whenever brokerage cash is non-zero.
2. **Multi-currency fallback divergence:**
   - When `reporting_currency_code` is unset and multiple currencies exist:
     - `PerformanceService.get_allocation_breakdown` picks `open_holdings[0].currency`.
     - `ThemeExposureService._load_portfolio` (called by `sector_allocation`) defaults to `DEFAULT_REPORTING_CURRENCY = "INR"` with a warning.
     - `AnalyticsService.exposure` returns `analysis_status="unavailable"` with empty `exposure=[]`.
   - Inside `PortfolioAllocationCard`, **Asset Classes** and **Sectors** can therefore value the same portfolio in different currencies.
3. **Cash balance date mismatch in `get_allocation_breakdown`:**
   - `get_allocation_breakdown` calls `cash_repo.get_latest_per_account_currency(workspace_id)` without passing `as_of`, mixing latest cash with historical holding prices when a past `as_of` date is selected.
4. **Two look-through engines (`spec-012` vs `spec-105`):**
   - **Sectors** (`PortfolioAllocationCard`) uses `ThemeExposureService.lookthrough_exposure` (`spec-105`), which scales down `weight_sum > 1`, excludes `OTHER-` placeholders, and puts missing/stale/uncovered values in `Not itemised`.
   - **Exposure (Look-through)** uses `AnalyticsService.exposure` (`spec-012`), which drops funds with missing/stale snapshots instead of bucketing them, does not scale `weight_sum > 1`, and does not exclude `OTHER-` placeholder companies.

---

## 2. Reconciliation with Past Specs (Single Source of Truth)

To eliminate ambiguity across prior specs:

| Topic | Prior Spec(s) | Decision under Spec-116 (Canonical Rule) |
|---|---|---|
| **Exposure tab data source** | `spec-107`, `spec-113 §5.3` | **All** Exposure tab cards (**Portfolio Allocation**, **Exposure (Look-through)**, **Theme Split**, **Country Split**, **Overlap**) read **only live LifeStack data** for the selected `as_of` date. `PortfolioReport` (`spec-107`) is **not** read on the Exposure tab. |
| **Role of `PortfolioReport`** | `spec-107`, `spec-113 §5.2, §6` | `PortfolioReport` remains an append-only history table for agent/cron runs and powers the **Hermes note** (`actions_md`) on the **Performance** tab (`spec-113 §5.2`). `theme_weights` remains stored on `PortfolioReport` for historical report auditing (`list_portfolio_reports`), not UI charts. |
| **Theme Split source** | `spec-105`, `spec-113 §5.3` | **Supersedes `spec-113 §5.3` bullet on Themes:** `ThemeSplitCard` reads `by_theme` + `unthemed_value` + `total_value` from `GET /investing/analytics/lookthrough-exposure` (`spec-105`), populated via `HoldingThemeTag`s (UI or MCP `set_holding_theme_tags`). |
| **Country Split in UI** | `spec-105`, `spec-113 §5.3` | **Supersedes `spec-113 §5.3` removal of `CountrySplitCard`:** the old report-based `CountrySplitCard` stays deleted; a new live `CountrySplitCard` renders `by_country` from `GET /investing/analytics/lookthrough-exposure`. |
| **Look-through calculation** | `spec-012`, `spec-100`, `spec-105` | `ThemeExposureService.lookthrough_exposure` (`spec-105`) is the single look-through ruleset for holdings valuation, FX fallback, `OTHER-` placeholder handling, `weight_sum > 1` capping, and single-snapshot selection. `AnalyticsService.exposure` / `overlap` keep their response shapes and coverage/threshold fields while adopting the shared valuation/snapshot/placeholder rules (detailed in §4.3). |
| **Company metadata updates** | `spec-083`, `spec-100` | `set_company_sector` (`spec-100`) updates `sector` + optional `industry`/`country_code` in bulk; `set_company_details` additionally allows updating `country_code` independently of `sector`; `write_investment_constituent_snapshot` accepts optional `country_code` per constituent row with the same `overwrite_existing` rule as `sector`/`industry`. |

---

## 3. UI & Chart Changes (`lifestack-web`)

### 3.1 `PortfolioAllocationCard`
- When `dimension === 'sector'`, display `allocation.holdings_value` (not `total_portfolio_value`) in the donut center and label it `Holdings Value` (while `dimension === 'asset_class'` continues showing `total_portfolio_value` labeled `Total Value`, since Asset Classes includes brokerage cash).
- Preserve all existing test IDs and currency formatting.

### 3.2 `ExposureTab`: Live `lookthrough-exposure` query
- Add a single React Query call in `ExposureTab.tsx` to `GET /investing/analytics/lookthrough-exposure?as_of=<analyticsAsOf>` (no `group_by` filter, so one request provides `by_theme`, `by_country`, `unthemed_value`, `total_value`, and `warnings` for the same `asOf` date).
- Remove the `getPortfolioReports` query from `ExposureTab.tsx`. (`HermesNote.tsx` on `PerformanceTab` remains the only UI consumer of `portfolio-reports`.)

### 3.3 `ThemeSplitCard` (switched to live LifeStack themes)
- Replace `latestReport.theme_weights` with live `by_theme`, `unthemed_value`, and `total_value` from `LookthroughExposureResponse` (while keeping `ThemeSplitCard` backward-compatible if passed explicit weights in unit tests, or updating its props cleanly to accept live theme rows + `totalValue` + `unthemedValue` + `currency`).
- **Overlapping themes rule (`spec-105 §4`):** Because a holding can carry multiple theme tags, each theme's `pct` is `(theme.value / total_value) * 100` and theme rows may sum to > 100%; do **not** rescale slices to 100% of each other.
  - Show each theme's currency value and `% of portfolio` (`theme.pct`).
  - If `unthemed_value > 0`, show an explicit `"Untagged"` / `"Not themed"` summary line or slice (distinct from `Not itemised`, showing `unthemed_value` and its `%`).
  - If `total_value === 0` or `by_theme` is empty, show `"No theme tags assigned — tag holdings via Settings or MCP"` (not hidden silently when holdings exist, so users know live themes are supported).
  - Keep `themeLabel()` readable formatting for snake_case theme keys if any exist.
  - Also normalize defensive `0–1` vs `0–100` handling only if legacy array/record props remain supported.

### 3.4 New `CountrySplitCard` (live `by_country`)
- Render a `CountrySplitCard` on `ExposureTab.tsx` powered by `by_country` from `GET /investing/analytics/lookthrough-exposure?as_of=<analyticsAsOf>`.
- Because `by_country` is an exact partition (`allocate_exact` in `spec-105`), slices sum to `100%` of `total_value` (including `Unknown` for missing country/ISIN and `Not itemised` for un-decomposed fund remainders/placeholders).
- Display readable country names for common ISO-2 codes (e.g. `IN` → `India`, `US` → `United States`, `GB` → `United Kingdom`, etc. via `Intl.DisplayNames(['en'], { type: 'region' })` with fallback to raw code / `Unknown` / `Not itemised`), currency value, and `%` per country.
- Group long tail beyond top N (e.g., top 8 countries, keeping `Unknown` and `Not itemised` distinct or rolled cleanly if tail > 8) so the donut stays legible on mobile/tablet (`spec-113 §5.3` responsive rule).

---

## 4. Backend & Engine Fixes (`lifestack-api`)

### 4.1 Reporting currency fallback alignment
- Align `PerformanceService.get_allocation_breakdown` (`performance_service.py`) with `ThemeExposureService._load_portfolio` (`theme_service.py`):
  - When `reporting_currency_code` is unset:
    - If all open holdings + brokerage cash share **one** currency → use that currency.
    - If multiple currencies exist → fall back to `DEFAULT_REPORTING_CURRENCY` (`"INR"`) and append a warning (`"No reporting currency configured; valuing in INR"`), instead of picking `open_holdings[0].currency`.
- Keep `AnalyticsService.exposure`'s explicit `analysis_status="unavailable"` guard when `reporting_currency_code` is unset on a multi-currency workspace (`spec-012` / `test_investing_lookthrough_does_not_mix_currencies_without_reporting_currency`), while aligning `PerformanceService.get_allocation_breakdown` with `ThemeExposureService`'s `"INR"` fallback so **Asset Classes** and **Sectors** inside `PortfolioAllocationCard` never disagree.

### 4.2 Historical `as_of` cash balances in `get_allocation_breakdown`
- When `as_of` is supplied to `PerformanceService.get_allocation_breakdown(workspace_id, as_of, ...)`, pass `as_of=datetime.combine(today, datetime.max.time(), tzinfo=UTC)` (using `effective_display_as_of` / end-of-day matching existing calls) to `cash_repo.get_latest_per_account_currency(workspace_id, as_of=...)`, so historical `as_of` queries do not mix latest cash with past holding prices.

### 4.3 Unify `AnalyticsService.exposure` look-through math with `ThemeExposureService`
- Update `AnalyticsService.exposure` (`analytics_service.py`) so it shares the same look-through invariants as `ThemeExposureService.lookthrough_exposure`:
  1. **Single snapshot per fund:** use `LatestConstituentSnapshotRepository.get_single_latest_many` (newest by `(as_of_date, fetched_at)`, tie-break `source`) instead of `get_latest_on_or_before_many`, preventing multi-source double counting on the same date.
  2. **Stale snapshots:** emit the staleness warning and **still decompose** stale snapshots (consistent with `spec-105` / `Sectors` / `Country`), rather than dropping the fund completely — OR if staleness exclusion is intentional for `snapshot_coverage`, record `stale` in `warnings` and keep `snapshot_coverage` measuring non-stale resolved share. *(Proposed: decompose stale snapshots with warning, matching `ThemeExposureService` so Company, Sector, and Country totals agree; `snapshot_coverage` still reflects resolved vs unresolved fund value).*
  3. **Placeholder & weight > 1 guard:** exclude `OTHER-` placeholder holdings and `OTHER-` constituent companies from company rows, and scale down constituent weights if `weight_sum > 1` (with warning above tolerance).
  4. **Explicit multi-currency guard preserved:** keep `AnalyticsService.exposure`'s `analysis_status="unavailable"` response when `reporting_currency_code` is unset on multi-currency holdings (`test_investing_lookthrough_does_not_mix_currencies_without_reporting_currency`).

---

## 5. Country Mapping & MCP Tooling (`lifestack-api`)

### 5.1 Normalize `country_label` (`theme_service.py`)
- Update `country_label(company)`:
  ```python
  code = (company.country_code or "").strip().upper()
  return code or isin_to_country_code(isin) or UNKNOWN_COUNTRY
  ```
- Uppercase/strip `country_code` in `CompanyRepository.resolve_or_create_company` before saving.

### 5.2 Propagate `country_code` from `ReferenceSecurity` on company creation
- When creating a `Company` in:
  - `HoldingService._resolve_or_create_instrument`
  - `MarketDataService.create_instrument` / `find_or_create_instrument` / `update_instrument`
  - `ConstituentService.upsert_constituents`
  - `investing_constituents_import.commit_constituents_chunk`
- If `country_code` is not explicitly provided:
  1. Check `ReferenceSecurityRepository` (by `isin`, else unique `ticker` / `ticker+exchange`) when available, and copy `ref.country_code` onto the newly created `Company` (and fill `company.country_code` if `None` when resolving an existing workspace company? Only fill if `company.country_code is None` and `company.workspace_id == workspace_id`, never mutating global companies).
  2. If no reference match exists and an ISIN is present, `country_label` already falls back to `isin_to_country_code(isin)` at read time.

### 5.3 Extend MCP & REST write schemas for `country_code`
1. **`write_investment_constituent_snapshot` (`InstrumentConstituentCreate`, `ConstituentService`):**
   - Add optional `country_code: str | None = Field(default=None, max_length=10)` to `InstrumentConstituentCreate` (validated: `strip().upper() or None`, 2-letter ISO code pattern `^[A-Z]{2}$` recommended or validated).
   - Update `ConstituentService._apply_constituent_metadata` (renamed from `_apply_constituent_sector`) to propagate `country_code` onto the constituent `Company` using the same rule as `sector`/`industry`: fill if empty (`None`), overwrite only when `overwrite_existing=True` (forking global companies into the workspace first).
   - Add `country_code: str | None = None` to `InstrumentConstituentResponse` so `get_investment_constituents` returns it too.
2. **`set_company_details` (MCP tool + `CompanySectorService.set_company_details`):**
   - Add optional `country_code: str | None = None` parameter alongside `name` and `isin` (at least one of `name`, `isin`, `country_code` required; validated `strip().upper()`, 2-letter ISO `^[A-Z]{2}$` or 2–10 chars matching `Company.country_code` — recommend `^[A-Z]{2}$` for ISO-3166-1 alpha-2 accuracy!).
   - Fork global company to workspace copy before writing; log `before`/`after`/`changed_fields` in `AuditLogger`.
3. **`set_company_sector` (existing MCP tool, `CompanySectorRow`):**
   - Keep `sector` required as documented in `spec-100` (bulk sector tagging), while `set_company_details` covers standalone `country_code` / `name` / `isin` updates (and let's also add a helper or note in `set_company_sector` docstring pointing to `set_company_details` when only changing `country_code`!).
   - Also validate `country_code` format (`^[A-Z]{2}$` after `strip().upper()`) consistently across `CompanySectorRow`, `InstrumentConstituentCreate`, and `set_company_details`.
4. **Check read-back completeness for MCP agents:**
   - `list_investment_holdings` already exposes holding & company fields — verify it returns `company_country_code` alongside `company_sector`/`company_industry` (add `company_country_code` if missing so agents can see which holdings still lack a country!).
   - `get_lookthrough_exposure` already returns `by_company[*].country_code` and `by_country`.

---

## 6. Out of Scope & Non-Retroactivity

- **Non-retroactive:** No automatic database backfill migration or script mutating existing global `Company` rows or historical `PortfolioReport` rows. Existing workspace holdings/companies retain their stored `country_code` until updated via MCP (`set_company_details`, `set_company_sector`, `write_investment_constituent_snapshot`) or newly resolved.
- **Out of scope:**
  - Revenue-based geographic exposure (e.g., splitting Apple's revenue across US/EU/China) — country exposure remains security/company primary market / domicile (`country_code`).
  - Automatic third-party constituent/country scraping beyond existing Yahoo identity / bundled `securities.json.gz`.
  - Removing `PortfolioReport` table or `create_portfolio_report` / `list_portfolio_reports` (still needed for `HermesNote` and historical audit).
  - Editing `HoldingThemeTag`s directly inside the Exposure tab UI (theme tags continue to be managed via REST API / MCP `set_holding_theme_tags`).

---

## 7. Acceptance Criteria

1. **Exposure tab single source of truth:**
   - Opening **Investments → Exposure** makes **no** call to `/investing/portfolio-reports`.
   - Changing **As of date** updates **Portfolio Allocation**, **Exposure (Look-through)**, **Theme Split**, **Country Split**, and **Overlap** together.
2. **Portfolio Allocation donut center:**
   - Switching between **Asset Classes** and **Sectors** updates the center total from `total_portfolio_value` (with cash) to `holdings_value` (without cash), matching the sum of the sector rows.
3. **Live Theme Split & Country Split:**
   - `ThemeSplitCard` displays live `by_theme` values and percentages from `/investing/analytics/lookthrough-exposure`, plus `unthemed_value` when untagged holdings exist.
   - `CountrySplitCard` displays live `by_country` values and percentages summing to 100% of holdings value (including `Unknown` and `Not itemised` when applicable).
4. **Consistent look-through & currency:**
   - Multi-currency portfolios without a configured reporting currency value both **Asset Classes** and **Sectors** in `INR` with a warning, rather than mixing `open_holdings[0].currency` and `INR`.
   - `AnalyticsService.exposure` uses single-snapshot selection, scales `weight_sum > 1`, excludes `OTHER-` placeholders, and matches `ThemeExposureService` totals.
5. **Country MCP tools & propagation:**
   - `set_company_details` can update `country_code` independently of `sector` (forking global companies safely, audit-logged).
   - `write_investment_constituent_snapshot` accepts `country_code` per constituent row and respects `overwrite_existing`.
   - `list_investment_holdings` and `get_investment_constituents` return `country_code` so an MCP agent can inspect and fix `Unknown` buckets end to end.
   - `country_label` normalizes case/whitespace (`"us"` → `"US"`).
6. **Verification gates:**
   - `lifestack-api`: Red/Green TDD tests, `uv run pytest --cov=app --cov-report=term-missing -q` (≥ 80% coverage), `uv run ruff check . && uv run ruff format --check .`.
   - `lifestack-web`: Red/Green Vitest tests, `npm run test:coverage` (≥ 70% line coverage), `npm run build`, `npm run lint`.
   - `lifestack-e2e`: Exposure tab E2E test updated/passing if selectors change.
