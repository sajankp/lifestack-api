# Spec 121: Audit follow-up — ledger and research evidence

## Scope

Use the existing LifeStack feature worktrees and preserve all records, mutation contracts, and workspace boundaries. The owner approved the product audit implementation; this spec describes the smallest version of its remaining ledger-evidence work.

- Holdings return the date and source of the price row actually used, or null if unavailable. The UI must distinguish book-cost fallback from an observed market price. Exposure reports its analysis date separately from the oldest price used and from the FX date. Coverage is scoped to valued positions; eligible and valued counts explain exclusions.
- The existing holding history dialog shows average cost, price provenance and the stored compliance verdict alongside trades. Never infer a missing assessment. Keep market-data writes MCP-only.
- Existing saved reports are the source for “Since last review”. Compare comparable numeric observations and common theme weights (percentage points); reject nonnumeric, blank or unknown observations without discarding the note. Do not attribute changes to market, FX, or trades without supporting data.
- Accounts may request their existing workspace-scoped reconciliation summary on demand. Show projected ledger balance, dated cash snapshot, and the signed difference. Missing or failed data is not a match; note that timing differences do not establish missing records.
- Export defaults include accounts/transfers alongside spending and investing. Health and tasks remain opt-in. Document the exact omissions in the current export scope; no full-backup or restore claim. The export artifact and its schema are unchanged.

## Verification

Use synthetic fixtures only. Exercise priced/unpriced holdings, multiple price dates, incomplete look-through, nested report payloads, missing snapshots, and explicit export scope. Verify with the API suite, web tests and build, and the disposable E2E stack. No deployment or production migration is part of this spec.
