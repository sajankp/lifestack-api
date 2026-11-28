"""spec-113 §5.4: tax dates — advance tax, LRS 180-day marks, long-term dates, ELSS unlocks.

Pure tests (no database). Dates and figures are derived by hand from the spec:

* advance tax instalments: 15 Jun 15%, 15 Sep 45%, 15 Dec 75%, 15 Mar 100% of the year's tax
  (cumulative), outstanding = cumulative share - advance tax recorded
* LRS: foreign sale proceeds not reinvested must come back within 180 days of the sale
* a lot is long-term on the day after the anniversary; an ELSS lot unlocks on the anniversary
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from app.investing.tax.dates import (
    ForeignTrade,
    advance_tax_due,
    lock_in_end_dates,
    long_term_dates,
    lrs_repatriation_marks,
)
from app.investing.tax.regime import INDIAN_REGIME
from app.investing.tax.simulation import HoldingSnapshot, LotSnapshot

TODAY = date(2026, 11, 28)  # FY 2026-27


# ------------------------------------------------------------------ advance tax


class TestAdvanceTax:
    def test_upcoming_instalments_with_cumulative_and_incremental_amounts(self):
        due = advance_tax_due(Decimal("100000"), "2026-27", as_of=TODAY)
        assert [d.due_on for d in due] == [date(2026, 12, 15), date(2027, 3, 15)]
        dec, mar = due
        assert dec.cumulative_pct == Decimal("75")
        assert dec.cumulative_inr == Decimal("75000.00")
        assert dec.instalment_inr == Decimal("30000.00")  # 75% less the 45% due in September
        assert dec.outstanding_inr == Decimal("75000.00")
        assert mar.cumulative_inr == Decimal("100000.00")
        assert mar.instalment_inr == Decimal("25000.00")

    def test_an_instalment_due_today_is_still_upcoming(self):
        due = advance_tax_due(Decimal("100000"), "2026-27", as_of=date(2026, 12, 15))
        assert due[0].due_on == date(2026, 12, 15)

    def test_recorded_advance_tax_reduces_what_is_outstanding(self):
        due = advance_tax_due(
            Decimal("100000"), "2026-27", as_of=TODAY, recorded_inr=Decimal("50000")
        )
        assert [d.outstanding_inr for d in due] == [Decimal("25000.00"), Decimal("50000.00")]

    def test_outstanding_is_never_negative(self):
        due = advance_tax_due(
            Decimal("100000"), "2026-27", as_of=TODAY, recorded_inr=Decimal("200000")
        )
        assert [d.outstanding_inr for d in due] == [Decimal("0.00"), Decimal("0.00")]

    def test_no_tax_means_no_instalments(self):
        assert advance_tax_due(Decimal("0"), "2026-27", as_of=TODAY) == []

    def test_after_the_last_instalment_nothing_is_upcoming(self):
        assert advance_tax_due(Decimal("100000"), "2026-27", as_of=date(2027, 3, 16)) == []

    def test_start_of_year_lists_all_four(self):
        due = advance_tax_due(Decimal("100000"), "2026-27", as_of=date(2026, 4, 1))
        assert [d.due_on for d in due] == [
            date(2026, 6, 15),
            date(2026, 9, 15),
            date(2026, 12, 15),
            date(2027, 3, 15),
        ]
        assert [d.instalment_inr for d in due] == [
            Decimal("15000.00"),
            Decimal("30000.00"),
            Decimal("30000.00"),
            Decimal("25000.00"),
        ]


# -------------------------------------------------------------------- LRS 180 days


def _sale(on: date, amount: str, *, account: int = 1, currency: str = "USD") -> ForeignTrade:
    return ForeignTrade(
        account_id=account, currency=currency, on=on, amount=Decimal(amount), is_sale=True
    )


def _buy(on: date, amount: str, *, account: int = 1, currency: str = "USD") -> ForeignTrade:
    return ForeignTrade(
        account_id=account, currency=currency, on=on, amount=Decimal(amount), is_sale=False
    )


class TestLrsMarks:
    SOLD = date(2026, 9, 1)  # +180 days = 28 Feb 2027

    def test_unreinvested_proceeds_get_a_180_day_mark(self):
        [m] = lrs_repatriation_marks([_sale(self.SOLD, "1000")], as_of=TODAY)
        assert m.repatriate_by == self.SOLD + timedelta(days=180) == date(2027, 2, 28)
        assert m.proceeds_native == Decimal("1000.00")
        assert m.unreinvested_native == Decimal("1000.00")
        assert m.currency == "USD"

    def test_a_later_purchase_reinvests_part_of_it(self):
        [m] = lrs_repatriation_marks(
            [_sale(self.SOLD, "1000"), _buy(date(2026, 9, 11), "400")], as_of=TODAY
        )
        assert m.unreinvested_native == Decimal("600.00")

    def test_fully_reinvested_proceeds_have_no_mark(self):
        trades = [_sale(self.SOLD, "1000"), _buy(date(2026, 9, 11), "1500")]
        assert lrs_repatriation_marks(trades, as_of=TODAY) == []

    def test_a_purchase_before_the_sale_does_not_count(self):
        trades = [_buy(date(2026, 8, 20), "1000"), _sale(self.SOLD, "1000")]
        [m] = lrs_repatriation_marks(trades, as_of=TODAY)
        assert m.unreinvested_native == Decimal("1000.00")

    def test_a_purchase_after_the_180_days_does_not_count(self):
        trades = [_sale(self.SOLD, "1000"), _buy(date(2027, 3, 1), "1000")]
        [m] = lrs_repatriation_marks(trades, as_of=TODAY)
        assert m.unreinvested_native == Decimal("1000.00")

    def test_one_purchase_reinvests_the_oldest_sale_first(self):
        # Sale A 1,000 (1 Sep), sale B 500 (10 Sep), purchase 1,200 (20 Sep): A is covered in full,
        # B gets the other 200 and 300 of it is left.
        trades = [
            _sale(self.SOLD, "1000"),
            _sale(date(2026, 9, 10), "500"),
            _buy(date(2026, 9, 20), "1200"),
        ]
        [m] = lrs_repatriation_marks(trades, as_of=TODAY)
        assert m.sold_on == date(2026, 9, 10)
        assert m.unreinvested_native == Decimal("300.00")

    def test_other_accounts_and_currencies_do_not_reinvest_each_other(self):
        trades = [
            _sale(self.SOLD, "1000"),
            _buy(date(2026, 9, 11), "1000", account=2),
            _buy(date(2026, 9, 11), "1000", currency="EUR"),
        ]
        [m] = lrs_repatriation_marks(trades, as_of=TODAY)
        assert m.unreinvested_native == Decimal("1000.00")

    def test_a_mark_that_has_passed_is_not_listed(self):
        assert lrs_repatriation_marks([_sale(date(2026, 3, 1), "1000")], as_of=TODAY) == []

    def test_sorted_by_the_nearest_mark(self):
        trades = [_sale(date(2026, 10, 20), "10"), _sale(date(2026, 8, 1), "10", account=2)]
        marks = lrs_repatriation_marks(trades, as_of=TODAY)
        assert [m.sold_on for m in marks] == [date(2026, 8, 1), date(2026, 10, 20)]


# --------------------------------------------------- long-term dates and ELSS unlocks


def _lot(lot_id: int, qty: str, acquired: str) -> LotSnapshot:
    return LotSnapshot(
        lot_id=lot_id,
        quantity=Decimal(qty),
        cost_per_unit=Decimal("100"),
        acquired_at=datetime.fromisoformat(acquired).replace(tzinfo=UTC),
    )


def _holding(*lots: LotSnapshot, lock_in_months: int | None = None, symbol: str = "INFY"):
    return HoldingSnapshot(
        holding_id=1,
        symbol=symbol,
        account_id="a",
        account_name="Broker",
        currency="INR",
        regime=INDIAN_REGIME.key,
        regime_source="security_master",
        lots=lots,
        lock_in_months=lock_in_months,
    )


class TestLongTermDates:
    def test_a_lot_turning_long_term_inside_the_horizon(self):
        # Bought 20 Dec 2025: long-term from 21 Dec 2026, 23 days after TODAY.
        [d] = long_term_dates([_holding(_lot(1, "10", "2025-12-20"))], as_of=TODAY, horizon_days=90)
        assert d.long_term_from == date(2026, 12, 21)
        assert d.days_until == 23
        assert d.quantity == Decimal("10")
        assert d.symbol == "INFY"

    def test_lots_with_the_same_date_are_grouped(self):
        h = _holding(_lot(1, "10", "2025-12-20"), _lot(2, "5", "2025-12-20"))
        [d] = long_term_dates([h], as_of=TODAY, horizon_days=90)
        assert d.quantity == Decimal("15")

    def test_beyond_the_horizon_or_already_long_term_is_left_out(self):
        h = _holding(_lot(1, "10", "2026-06-01"), _lot(2, "10", "2024-01-01"))
        assert long_term_dates([h], as_of=TODAY, horizon_days=90) == []

    def test_a_lot_still_locked_on_that_date_is_left_out(self):
        h = _holding(_lot(1, "10", "2025-12-20"), lock_in_months=36)
        assert long_term_dates([h], as_of=TODAY, horizon_days=90) == []


class TestLockInEnds:
    def test_each_purchase_unlocks_on_its_own_date(self):
        h = _holding(_lot(1, "10", "2023-12-10"), _lot(2, "5", "2023-12-20"), lock_in_months=36)
        found = lock_in_end_dates([h], as_of=TODAY, horizon_days=90)
        assert [(d.unlocks_on, d.quantity) for d in found] == [
            (date(2026, 12, 10), Decimal("10")),
            (date(2026, 12, 20), Decimal("5")),
        ]
        assert found[0].days_until == 12

    def test_already_unlocked_and_far_off_lots_are_left_out(self):
        h = _holding(_lot(1, "10", "2022-01-01"), _lot(2, "10", "2026-01-01"), lock_in_months=36)
        assert lock_in_end_dates([h], as_of=TODAY, horizon_days=90) == []

    def test_a_holding_without_a_lock_in_has_no_unlocks(self):
        assert (
            lock_in_end_dates([_holding(_lot(1, "10", "2023-12-10"))], as_of=TODAY, horizon_days=90)
            == []
        )
