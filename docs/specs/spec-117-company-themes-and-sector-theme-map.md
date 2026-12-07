# Spec-117: Company-Level Themes and Workspace Sector→Theme Mapping

**Created:** 2026-12-07
**Status:** Implemented (2026-12-07)
**Scope:** `lifestack-api` (`app/investing/`, `app/mcp/`, Alembic migration `0080`, MCP golden catalog, and tests)
**Depends on / Reconciles:** `spec-083`, `spec-100`, `spec-105`, `spec-116`

---

## 1. Problem & Motivation

1. **Company themes have no home in LifeStack (`spec-105` gap):**
   - `HoldingThemeTag` (`spec-105`) attaches `theme_tags` only to held `Holding` rows.
   - Underlying constituent companies held through ETFs and mutual funds cannot carry a `theme` on `Company` (`investing_companies`), so external reports still maintain duplicate local override maps (`sector_theme_map.json`).
   - Adding `theme` on `Company` (durable across constituent snapshot refreshes, unlike per-snapshot rows) makes a company's theme a single source of truth inside LifeStack.
2. **Addressing constituent-only companies:**
   - `set_company_sector` currently accepts `holding_public_id`, `isin`, or `ticker + exchange` — omitting `company_id` / `company_public_id` even though `get_lookthrough_exposure(group_by="company")` returns `company_id` for every company (including rows with `company_ticker=None` or no `isin`).
   - Additionally, `set_company_sector` dry-run (`confirmed=False`) does not verify target company resolution, allowing invalid `ticker + exchange` rows to report success in preview before failing on confirm.
3. **No workspace `sector -> theme` fallback mapping:**
   - Look-through constituents without an explicit `company.theme` need a workspace-scoped fallback map (`sector -> theme`) stored and editable inside LifeStack via MCP (`get_sector_theme_map`, `set_sector_theme_map`) so partial company coverage decomposes cleanly by sector without duplicating rules externally.
4. **Backward compatibility of `by_theme`:**
   - `lifestack-web`'s live `ThemeSplitCard` (`spec-116`) consumes `by_theme` and `unthemed_value` from `GET /v1/investing/analytics/lookthrough-exposure` using holding-level `theme_tags`. Existing `by_theme` defaults must **not** silently change for existing consumers.

---

## 2. Database & Model Changes (`app/investing/models.py` & Alembic `0080`)

1. **`Company.theme` column on `investing_companies`:**
   - Add `theme: str | None = Field(default=None, max_length=64)`.
   - `CompanyRepository.fork_for_workspace` copies `theme=company.theme` when forking a global company into a workspace copy (never mutating global rows).
   - `CompanyMergeService.merge_companies` inherits `drop.theme` onto `keep.theme` when `keep.theme` is empty, records `"theme"` in `changed_fields`, and includes `"theme"` in `_company_snapshot`.
2. **`InvestingSectorThemeMap` table (`investing_sector_theme_mappings`):**
   - Workspace-scoped table keeping domain ownership inside `app/investing/` (preserving module boundaries):
     - `id: int | None` (PK)
     - `public_id: uuid.UUID` (unique, indexed)
     - `workspace_id: int` (FK `workspaces.id`, indexed, non-null)
     - `sector: str` (`max_length=100`, normalized with `normalise_sector`)
     - `theme: str` (`max_length=64`, normalized with `normalize_theme`)
     - `created_at`, `updated_at` (UTC `DateTime(timezone=True)`)
   - Unique index `uq_investing_sector_theme_workspace_sector` on `(workspace_id, sector)`.
3. **Alembic migration `0080_company_theme_and_sector_theme_map.py`:**
   - Adds `investing_companies.theme` and creates `investing_sector_theme_mappings` with clean `downgrade()` reversing both.

---

## 3. Company Addressing & Services (`app/investing/company_sector_service.py`, `schemas.py`)

### 3.1 `company_id` addressing across `set_company_sector` and `set_company_theme`
- Shared identifier fields on both `CompanySectorRow` and new `CompanyThemeRow`:
  - `company_id: uuid.UUID | None = Field(default=None, validation_alias=AliasChoices("company_id", "company_public_id"))`
  - `holding_public_id: uuid.UUID | None = None`
  - `isin: str | None = None`
  - `ticker: str | None = None` + `exchange: str | None = None`
- Validator enforces: supply **exactly one** of `company_id`, `holding_public_id`, `isin`, or `ticker` + `exchange`.
- `_resolve_company` resolves `company_id` via `CompanyRepository.get_by_public_id(workspace_id, company_id)` (preferring workspace copy over global row, then `fork_for_workspace` on write).
- Dry-run preview (`confirmed=False`) resolves each row inside a rolled-back savepoint / read-only check so invalid targets (such as unknown `ticker + exchange` or non-visible `company_id`) are surfaced in `errors` on dry run as well as confirm.

### 3.2 `CompanyThemeRow` & `set_company_theme`
- `CompanyThemeRow` accepts the shared company identifier plus `theme: str | None = Field(default=None, max_length=64)`.
  - Empty/whitespace-only string normalizes to `None` (clears `company.theme`); non-empty values normalize via `normalize_theme`.
- Bulk transactional write (`SET` per row inside SAVEPOINT) mirrors `set_company_sector`:
  - Forks global companies before editing.
  - Records `before: {"theme": ...}`, `after: {"theme": ...}`, `changed`, and `forked_from_global`.
  - Emits audit entries (`entity_type="company_theme"`, `action="update"`).

### 3.3 `SectorThemeMapService`
- Repository `SectorThemeMapRepository` + service methods:
  - `get_map(workspace_id) -> dict[str, str]` (returns `{sector: theme}` sorted by sector).
  - `replace_map(workspace_id, mapping: dict[str, str]) -> dict`: normalizes every key via `normalise_sector` (rejecting empty/duplicate normalized keys) and every value via `normalize_theme` (rejecting empty themes; `{}` clears the map), replaces rows atomically, and returns `{before, after, changed}`.

---

## 4. Look-Through Analytics Semantics (`app/investing/theme_service.py`, `theme_schemas.py`)

### 4.1 Read company theme on `by_company`
- Add `theme: str | None = None` to `LookthroughCompanyRow`.
- Populated directly from `company.theme` for all `by_company` rows (including rows with `company_ticker=None`), ordered as today.

### 4.2 Non-breaking look-through theme split (`by_theme_lookthrough`)
- **`by_theme` and `unthemed_value` keep existing direct-holding `HoldingThemeTag` behavior unchanged** when `include_company_themes` is `False` (default), ensuring zero surprise changes for `ThemeSplitCard` and existing consumers.
- When `group_by in (None, "theme")`:
  - Always populate additive fields:
    - `by_theme_lookthrough: list[LookthroughThemeDetailRow]` (`theme`, `direct_value`, `lookthrough_value`, `value`, `pct`)
    - `lookthrough_theme_summary: LookthroughThemeSummary` (`denominator_value`, `direct_themed_value`, `lookthrough_themed_value`, `not_itemised_value`, `not_itemised_pct`, `precedence_note`)
  - Optional flag `include_company_themes: bool = False` on `GET /v1/investing/analytics/lookthrough-exposure` and `get_lookthrough_exposure`: when `True`, callers opting in receive the look-through split while preserving `by_theme_lookthrough` on all full/`theme` responses.
- **Exact Precedence & No-Rescale Rules (denominator always `total_value`):**
  1. **Direct holding with `HoldingThemeTag`s:** holding's `theme_tags` win (counted under `direct_value`; holdings with multiple tags contribute full value to each tag).
  2. **Direct holding without `HoldingThemeTag`s:** falls back to linked `company.theme` → `sector_theme_map[normalise_sector(company.sector)]` → `"not_itemised"`.
  3. **Look-through fund constituent:** uses constituent `company.theme` → `sector_theme_map[normalise_sector(company.sector)]` → `"not_itemised"` (counted under `lookthrough_value`).
  4. **Uncovered fund remainder / `OTHER-*` placeholder / unknown company:** counted in `not_itemised` (`not_itemised_value` / `not_itemised_pct`).
  5. Partial coverage is **never** rescaled to 100%; every `pct` is `value / total_value * 100`.

---

## 5. MCP & HTTP Surface + Catalogue

- **New MCP tools (`app/mcp/tools/research.py`):**
  1. `set_company_theme(workspace_id: int, rows: list[dict[str, Any]], confirmed: bool = False)` (`mcp:write`)
  2. `get_sector_theme_map(workspace_id: int)` (`mcp:read`)
  3. `set_sector_theme_map(workspace_id: int, mapping: dict[str, str], confirmed: bool = False)` (`mcp:write`)
- **Updated MCP tools (`app/mcp/tools/research.py`):**
  - `set_company_sector`: accepts `company_id` / `company_public_id` and validates resolution cleanly on dry run.
  - `get_lookthrough_exposure`: accepts optional `include_company_themes: bool = False`, returns `theme` on `by_company` rows, plus `by_theme_lookthrough` and `lookthrough_theme_summary` when `group_by` is omitted or `"theme"`.
- **HTTP parity (`app/investing/theme_router.py`):**
  - `GET /v1/investing/analytics/sector-theme-map`
  - `PUT /v1/investing/analytics/sector-theme-map`
  - `GET /v1/investing/analytics/lookthrough-exposure?include_company_themes=false|true`
- **Catalog & tests:**
  - Add new tools to `test_mcp_tool_catalog_contains_all_expected_tools` (`app/tests/test_mcp_tools_suite.py`).
  - Regenerate `app/tests/mcp_surface/golden_catalog.json` (`UPDATE_GOLDEN=1`).

---

## 6. Verification Plan (Red → Green TDD)

- Alembic upgrade & downgrade verification on Postgres (`0080`).
- Service & MCP unit/integration tests covering:
  1. Setting/clearing `company.theme` via `set_company_theme` using `company_id` / `company_public_id` (including global-company workspace forking and `None`-ticker companies) + dry-run preview validation.
  2. `set_company_sector` addressing by `company_id` and rejecting invalid targets on dry run.
  3. `get_sector_theme_map` / `set_sector_theme_map` validation, sector canonicalisation, replacement, and workspace isolation.
  4. Look-through theme computation:
     - Direct-only company theme fallback when holding has no `HoldingThemeTag`.
     - Look-through constituent company theme inside an ETF.
     - Precedence when direct holding `theme_tags` AND `company.theme` both exist (`HoldingThemeTag` wins).
     - Sector-map fallback when `company.theme` is `None`, falling through to `"not_itemised"` when neither is set (never rescaled to 100%).
     - Default `by_theme` preservation (`include_company_themes=False`) vs opted-in / `by_theme_lookthrough` response.
     - Theme survival across `upsert_constituents` / snapshot refresh + preservation during `CompanyMergeService`.
- Full API suite (`uv run pytest --cov=app --cov-report=term-missing -q` ≥ 80%) and `ruff format --check . && ruff check .`.
