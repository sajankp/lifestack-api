"""spec-113 §5.5: ELSS lock-in, per purchase, excluded from every what-if.

Pure tests (no database): lock dates per lot, the suggestion regex, and the
exclusion of locked lots from the lot list, harvest candidates and the sale
simulation. The tax treatment of a locked lot is unchanged (Indian equity MF).
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from app.investing.tax.lock_in import (
    DEFAULT_ELSS_LOCK_IN_MONTHS,
    locked_until,
    suggested_lock_in_months,
)
from app.investing.tax.regime import INDIAN_REGIME
from app.investing.tax.simulation import (
    HoldingSnapshot,
    LotSnapshot,
    harvest_candidates,
    list_tax_lots,
    simulate_sale,
)
from app.investing.tax.tax_profile import TaxProfile

# Two SIP instalments of one ELSS fund: the first is out of lock-in, the second is not.
_OLD = datetime(2024, 1, 10, tzinfo=UTC)  # unlocks 2027-01-10
_NEW = datetime(2026, 6, 10, tzinfo=UTC)  # unlocks 2029-06-10
_AS_OF = datetime(2027, 2, 1, tzinfo=UTC)


def _lot(lot_id: int, qty: str, cost: str, acquired: datetime) -> LotSnapshot:
    return LotSnapshot(
        lot_id=lot_id,
        quantity=Decimal(qty),
        cost_per_unit=Decimal(cost),
        acquired_at=acquired,
    )


def _elss(lock_in_months: int | None = 36) -> HoldingSnapshot:
    return HoldingSnapshot(
        holding_id=1,
        symbol="ELSSFUND",
        account_id="acct-1",
        account_name="Groww",
        currency="INR",
        regime=INDIAN_REGIME.key,
        regime_source="security_master",
        lots=(_lot(1, "100", "50", _OLD), _lot(2, "100", "50", _NEW)),
        lock_in_months=lock_in_months,
    )


class TestLockDates:
    def test_lock_runs_from_each_purchase(self):
        assert locked_until(_OLD, 36) == date(2027, 1, 10)
        assert locked_until(_NEW, 36) == date(2029, 6, 10)

    def test_no_lock_in_means_never_locked(self):
        assert locked_until(_OLD, None) is None
        assert locked_until(_OLD, 0) is None

    def test_month_end_clamps(self):
        # 29 Feb 2024 + 36 months is 2027, which has no 29 Feb: clamp to the 28th.
        assert locked_until(datetime(2024, 2, 29, tzinfo=UTC), 36) == date(2027, 2, 28)

    def test_default_is_three_years(self):
        assert DEFAULT_ELSS_LOCK_IN_MONTHS == 36


class TestSuggestion:
    @pytest.mark.parametrize(
        "name",
        [
            "Quant ELSS Tax Saver Fund - Direct Growth",
            "Axis Long Term Equity Fund (ELSS)",
            "Mirae Asset Tax Saver Fund",
            "parag parikh tax saver fund",
            "SBI Long Term Equity Fund - ELSS - Regular",
        ],
    )
    def test_suggests_for_elss_names(self, name):
        assert suggested_lock_in_months(name) == 36

    @pytest.mark.parametrize(
        "name",
        [
            "Nifty 50 Index Fund",
            "Parag Parikh Flexi Cap",
            "Elsster Industries",  # contains the letters, not the word
            "Taxsaver Corp",  # not "Tax Saver" as words
            "",
            None,
        ],
    )
    def test_no_suggestion_otherwise(self, name):
        assert suggested_lock_in_months(name) is None


class TestLotList:
    def test_each_lot_carries_its_own_lock(self):
        views = list_tax_lots(_elss(), as_of=_AS_OF)
        assert [v.lot_id for v in views] == [1, 2]
        assert views[0].locked_until == date(2027, 1, 10)
        assert views[0].is_locked is False  # 1 Feb 2027 is past it
        assert views[1].locked_until == date(2029, 6, 10)
        assert views[1].is_locked is True

    def test_unconfigured_holding_has_no_lock_fields_set(self):
        views = list_tax_lots(_elss(lock_in_months=None), as_of=_AS_OF)
        assert all(v.locked_until is None and v.is_locked is False for v in views)

    def test_lock_ends_on_the_anniversary_itself(self):
        before = list_tax_lots(_elss(), as_of=datetime(2027, 1, 9, tzinfo=UTC))
        on_day = list_tax_lots(_elss(), as_of=datetime(2027, 1, 10, tzinfo=UTC))
        assert before[0].is_locked is True
        assert on_day[0].is_locked is False


class TestHarvestExcludesLocked:
    def test_locked_lot_is_not_a_candidate(self):
        # Price 40 < cost 50, so both lots are at a loss; only the unlocked one may be offered.
        candidates = harvest_candidates([_elss()], {1: Decimal("40")}, as_of=_AS_OF)
        assert [c.lot_id for c in candidates] == [1]

    def test_all_locked_gives_nothing(self):
        h = _elss(lock_in_months=120)
        assert harvest_candidates([h], {1: Decimal("40")}, as_of=_AS_OF) == []

    def test_without_lock_in_both_lots_are_candidates(self):
        h = _elss(lock_in_months=None)
        candidates = harvest_candidates([h], {1: Decimal("40")}, as_of=_AS_OF)
        assert sorted(c.lot_id for c in candidates) == [1, 2]


class TestSimulationExcludesLocked:
    def _run(self, qty: str, holding: HoldingSnapshot | None = None):
        return simulate_sale(
            holding or _elss(),
            qty=Decimal(qty),
            sale_date=_AS_OF,
            sale_price=Decimal("80"),
            profile=TaxProfile(),
        )

    def test_only_the_unlocked_lot_is_consumed(self):
        result = self._run("60")
        assert result.status == "success"
        assert [c.lot_id for c in result.consumed_lots] == [1]
        assert result.units_locked == Decimal("100")
        assert result.locked_until == date(2029, 6, 10)

    def test_states_how_many_units_are_locked_and_until_when(self):
        result = self._run("60")
        assert any("100 units locked until 2029-06-10" in a for a in result.assumptions)

    def test_asking_for_more_than_unlocked_is_insufficient(self):
        result = self._run("150")
        assert result.status == "insufficient_quantity"
        assert result.quantity_consumed == Decimal("100")
        assert result.units_locked == Decimal("100")

    def test_no_lock_in_consumes_across_lots_and_reports_nothing_locked(self):
        result = self._run("150", _elss(lock_in_months=None))
        assert result.status == "success"
        assert [c.lot_id for c in result.consumed_lots] == [1, 2]
        assert result.units_locked == Decimal("0")
        assert result.locked_until is None
        assert not any("locked until" in a for a in result.assumptions)

    def test_tax_treatment_of_unlocked_lot_is_unchanged(self):
        locked = self._run("100")
        plain = self._run("100", _elss(lock_in_months=None))
        assert locked.gain_inr == plain.gain_inr
        assert locked.tax_inr == plain.tax_inr
