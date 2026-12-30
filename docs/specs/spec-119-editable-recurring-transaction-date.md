# Spec-119: Editable Start Date on Recurring Transactions

**Created:** 2026-12-30
**Status:** Implemented
**Scope:** `lifestack-api` (`app/spending/schemas.py`, `app/spending/recurring_service.py`) and `lifestack-web` (`src/types/spending.ts`, `src/pages/spending/RecurringRuleModal.tsx`, `src/pages/SpendingPage.tsx`)

---

## 1. Problem

When a user creates a recurring spending rule in `lifestack-web`, the **Start Date** (`anchor_date`) defaults to today's date (`localDateInputValue()`). When the user later edits that rule:

1. **UI lock (`lifestack-web`):** `RecurringRuleModal.tsx` renders the field as `Start Date (fixed) *` with `disabled={!!editingRecurring}`, making the date non-editable in the UI.
2. **Frontend payload omission:** `RecurringTransactionUpdate` in `src/types/spending.ts` and `updateRecurringMutation` in `src/pages/SpendingPage.tsx` omit `anchor_date`.
3. **Backend contract omission:** `RecurringTransactionUpdate` in `app/spending/schemas.py` does not accept `anchor_date`, and `RecurringTransactionService.update_recurring` in `app/spending/recurring_service.py` neither updates `anchor_date` nor recomputes `next_due_date` when `anchor_date` changes.

Because `anchor_date` governs both the recurrence day-of-month (for `day_of_month` monthly schedules) and `next_due_date`, users who create a rule with the default date or later need to shift their billing date cannot fix it without deactivating and recreating the rule.

---

## 2. Solution

### 2.1 Backend (`lifestack-api`)

- **`app/spending/schemas.py` (`RecurringTransactionUpdate`):**
  - Add `anchor_date: date | None = None`.
- **`app/spending/recurring_service.py` (`RecurringTransactionService.update_recurring`):**
  - Reject explicit `null` (`"anchor_date" in update_data and update_data["anchor_date"] is None`) with `ValidationError(detail="anchor_date cannot be null")`.
  - Validate `end_date` against the resulting `anchor_date`:
    `new_anchor = update_data.get("anchor_date", recurring.anchor_date)`
    `new_end = update_data.get("end_date", recurring.end_date)`
    If `new_end and new_end < new_anchor`, raise `ValidationError(detail="end_date cannot be before anchor_date")`.
  - Detect actual schedule changes by comparing incoming values against the current rule before mutating:
    `schedule_changed = any(key in update_data and update_data[key] != getattr(recurring, key) for key in ("anchor_date", "frequency", "interval", "monthly_mode", "by_weekday", "by_ordinal"))`
    Comparing values rather than key presence prevents callers that send the full edit form (including an unchanged `anchor_date`) from resetting `next_due_date` back to `today` when a rule has already generated for the current cycle.
  - When `schedule_changed` is true, recompute `recurring.next_due_date` using `first_due_date(recurring.anchor_date, datetime.now(UTC).date(), recurring.frequency, recurring.interval, monthly_mode=recurring.monthly_mode, by_weekday=recurring.by_weekday, by_ordinal=recurring.by_ordinal)`, and set `recurring.is_active = False` if `recurring.end_date and recurring.next_due_date > recurring.end_date`.

### 2.2 Frontend (`lifestack-web`)

- **`src/types/spending.ts`:** Add `anchor_date?: string` to `RecurringTransactionUpdate`.
- **`src/pages/spending/RecurringRuleModal.tsx`:**
  - Use label `Start Date *` in both create and edit modes (remove `(fixed)`).
  - Remove `disabled={!!editingRecurring}` on the `DatePicker` (`testId="spending-recurring-anchor-date"`).
- **`src/pages/SpendingPage.tsx`:**
  - Include `anchor_date: values.anchor_date` in `updateRecurringMutation`'s `RecurringTransactionUpdate` payload.

---

## 3. Retroactivity & Data-Safety Statement

- **Non-retroactive:** Editing `anchor_date` applies strictly to future schedule evaluation (`next_due_date` and subsequent `advance_due_date` steps). Already-generated `spending_transactions`, ledger balances, and historical snapshots are untouched and never backfilled.
- Moving `anchor_date` to a past date uses `first_due_date(anchor_date, today, ...)` so `next_due_date` advances to the next occurrence `>= today` rather than triggering back-generation of past cycles.

---

## 4. Out of Scope

- `RecurringTodoRule` (`app/todo/` and `TodoPage.tsx`), which keeps its existing edit behavior unless requested separately.
- Editing `category_id` or `type` on an existing recurring transaction rule.
- Independent manual override of `next_due_date` outside `anchor_date` + recurrence schedule computation.
- Backfilling or mutating previously generated `spending_transactions`.

---

## 5. Verification Plan

1. **Backend (`lifestack-api`, Red → Green):**
   - `PATCH /v1/spending/recurring/{id}` with a new `anchor_date` updates `anchor_date` and recomputes `next_due_date`.
   - `PATCH /v1/spending/recurring/{id}` sending the existing `anchor_date` unchanged (e.g., while editing `amount`) preserves an already-advanced `next_due_date`.
   - `PATCH` with `anchor_date: null` returns `422`.
   - `PATCH` with `anchor_date > end_date` returns `422`.
   - Full check: `uv run pytest --cov=app --cov-report=term-missing -q` and `uv run ruff check . && uv run ruff format .`.
2. **Frontend (`lifestack-web`, Red → Green):**
   - `SpendingPage.test.tsx`: verify `spending-recurring-anchor-date` is enabled when editing a rule, updates the live schedule help text, and submits the new `anchor_date` in the `PATCH` payload.
   - Full check: `npm test -- --run`, `npm run build`, `npm run lint`.
