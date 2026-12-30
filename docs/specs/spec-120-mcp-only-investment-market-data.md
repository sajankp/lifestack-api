# Spec 120: MCP-only investment market data

## Status

Approved and implemented.

## Problem

Automatic market-data refreshes and multiple browser write paths can conflict with the portfolio's intended workflow. Users should supply investment market data explicitly through MCP. This covers holding prices and constituent snapshots, and removes external provider lookups that enrich investment instruments.

## Proposed behavior

1. Remove every automatic external holding-price source: Yahoo chart prices, AMFI NAV refresh, and NSE bhavcopy prefill. Remove scheduled, CLI, and on-demand refresh triggers.
2. Make MCP `set_instrument_price` the only supported way to create or update holding prices. Keep its preview/confirmation, date, source label, and audit behavior. Remove web price editing and browser-facing price-write endpoints.
3. Make MCP `write_investment_constituent_snapshot` the only supported way to add or replace constituent snapshots. Remove the browser settings form and browser-facing constituent write endpoint. Keep MCP read and delete tools.
4. Remove on-demand Yahoo instrument identity resolution. Continue using the bundled reference-security catalog and existing local/manual identity fields.
5. Keep existing manually supplied holding prices and constituent snapshots, including history. They remain inputs to current valuation, performance, exposure, analytics, and tax calculations. Do not delete existing rows.
6. Keep cost basis fields and trade/order records unchanged; price updates must not rewrite acquisition cost or FIFO lots.
7. Explain that current value uses the latest explicitly supplied price and falls back to cost basis when no price exists. Existing stale or missing constituent warnings remain visible.

## Scope and implementation notes

- Holding prices currently come from Yahoo chart data and AMFI NAV data in `PerformanceService.refresh_workspace_prices`; the NSE bhavcopy job writes `HoldingPrice` directly.
- `jobs_finance`, the web holdings UI, scheduler registration, and CLI job dispatch all expose refresh paths; remove them all.
- The web has single-price edit and bulk price write paths. MCP `set_instrument_price` already performs confirmed, audited writes.
- Constituent snapshots can be written through the settings UI/API and MCP `write_investment_constituent_snapshot`. There is no external constituent fetch job in the application; supplied snapshots should remain, with MCP as the sole write path.
- Yahoo is also used for on-demand instrument identity lookup, separate from the bundled security master. This proposal removes that network fallback.
- Holding-price and constituent history remain required by valuation and analytics. Remove provider/write paths, not the data models or stored user data.

## Acceptance criteria

- No scheduled job, CLI job, or web action fetches investment prices from Yahoo, AMFI, or NSE.
- No on-demand Yahoo identity lookup remains in the investing instrument flow.
- No browser-facing API route accepts holding-price or constituent writes.
- MCP is the only write path for holding prices and constituent snapshots.
- MCP price writes retain preview and confirmation, audit records, and same-day snapshot invalidation.
- Current valuations and existing historical price and constituent records remain readable.
- Bundled reference securities, manual identity fields, analytics reads, and constituent coverage warnings continue to work.
- Cost basis, trades, FIFO lots, and FX conversion behavior are unchanged.
- Tests and documentation cover the removed provider and browser write paths and MCP-only write contract.

## Open decision

This scope supersedes the original price-only draft. Approve it, including removal of Yahoo identity lookup and browser constituent writes, before implementing those additional changes.
