"""spec-113 §5.4: "Ways to pay less" — wait for long-term, and use the Sec 112A exemption.

Pure tests (no database). Every expected figure is derived by hand from the spec's arithmetic with
a pinned profile (30% slab, no surcharge, 4% cess):

* Indian short-term gain: 20% x 1.04 = 20.8%       Indian long-term gain: 12.5% x 1.04 = 13.0%
* Indian long-term gains are tax-free up to 125,000 a year (Sec 112A)
* foreign short-term follows the slab: 30% x 1.04 = 31.2%   foreign long-term: 13.0%, no exemption
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

from app.investing.tax.opportunities import exemption_headroom, wait_for_long_term
from app.investing.tax.regime import FOREIGN_REGIME, INDIAN_REGIME, RegimeType
from app.investing.tax.simulation import HoldingSnapshot, LotSnapshot
from app.investing.tax.tax_profile import TaxProfile

PROFILE = TaxProfile(
    other_income=Decimal("3000000"),
    slab_override_pct=Decimal("0.30"),
    surcharge_override_pct=Decimal("0"),
)
AS_OF = datetime(2026, 10, 16, tzinfo=UTC)  # FY 2026-27
IN_LT = (RegimeType.indian, "long_term")
IN_ST = (RegimeType.indian, "short_term")


def _lot(lot_id: int, qty: str, cost: str, acquired: str) -> LotSnapshot:
    return LotSnapshot(
        lot_id=lot_id,
        quantity=Decimal(qty),
        cost_per_unit=Decimal(cost),
        acquired_at=datetime.fromisoformat(acquired),
    )


def _holding(
    *lots: LotSnapshot,
    holding_id: int = 1,
    symbol: str = "INFY",
    regime: RegimeType = INDIAN_REGIME.key,
    currency: str = "INR",
    lock_in_months: int | None = None,
) -> HoldingSnapshot:
    return HoldingSnapshot(
        holding_id=holding_id,
        symbol=symbol,
        account_id="a",
        account_name="Broker",
        currency=currency,
        regime=regime,
        regime_source="security_master",
        lots=lots,
        lock_in_months=lock_in_months,
    )


def _wait(holdings, prices, *, buckets=None, as_of=AS_OF, fx=None, **kw):
    return wait_for_long_term(
        holdings,
        prices,
        as_of=as_of,
        fx_rates=fx or {},
        realised_buckets=buckets or {},
        profile=PROFILE,
        **kw,
    )


# ------------------------------------------------------------ wait for long-term


class TestWaitForLongTerm:
    # Indian lot bought 15 Nov 2025: long-term from 16 Nov 2026, 31 days after AS_OF.
    LOT = _lot(1, "100", "100", "2025-11-15T00:00:00+00:00")

    def test_selling_after_the_mark_inside_the_exemption_saves_the_short_term_tax(self):
        # Gain 100 x (200 - 100) = 10,000. Today: 10,000 x 20.8% = 2,080. Later: inside 125,000 -> 0.
        [c] = _wait([_holding(self.LOT)], {1: Decimal("200")})
        assert c.gain_inr == Decimal("10000.00")
        assert c.days_to_long_term == 31
        assert c.long_term_from == date(2026, 11, 16)
        assert c.tax_if_sold_today_inr == Decimal("2080.00")
        assert c.tax_if_sold_on_date_inr == Decimal("0.00")
        assert c.saves_inr == Decimal("2080.00")
        assert c.crosses_fy is False

    def test_exemption_already_used_up_leaves_the_long_term_rate(self):
        # 125,000 of Indian long-term already booked: the 10,000 is taxed at 13.0% = 1,300 later.
        [c] = _wait([_holding(self.LOT)], {1: Decimal("200")}, buckets={IN_LT: Decimal("125000")})
        assert c.tax_if_sold_today_inr == Decimal("2080.00")
        assert c.tax_if_sold_on_date_inr == Decimal("1300.00")
        assert c.saves_inr == Decimal("780.00")

    def test_31_march_is_still_this_years_sale(self):
        lot = _lot(1, "100", "100", "2026-03-30T00:00:00+00:00")  # long-term from 31 Mar 2027
        [c] = _wait([_holding(lot)], {1: Decimal("200")}, as_of=datetime(2027, 3, 10, tzinfo=UTC))
        assert c.long_term_from == date(2027, 3, 31)
        assert c.crosses_fy is False

    def test_a_long_term_date_in_the_next_year_is_priced_in_a_fresh_year(self):
        lot = _lot(1, "100", "100", "2026-04-02T00:00:00+00:00")  # long-term from 3 Apr 2027
        [c] = _wait([_holding(lot)], {1: Decimal("200")}, as_of=datetime(2027, 3, 10, tzinfo=UTC))
        assert c.long_term_from == date(2027, 4, 3)
        assert c.crosses_fy is True
        assert c.tax_if_sold_on_date_inr == Decimal("0.00")  # a new year has its own exemption
        assert c.saves_inr == Decimal("2080.00")

    def test_foreign_lot_converts_with_the_rate_and_has_no_exemption(self):
        # 10 units, cost 100, price 200 USD: gain 1,000 x 80 = 80,000.
        # Today (short-term, slab 31.2%): 24,960. Later (13.0%, no exemption): 10,400.
        lot = _lot(1, "10", "100", "2024-10-20T00:00:00+00:00")  # 24 months on 20 Oct 2026
        [c] = _wait(
            [_holding(lot, symbol="AAPL", regime=FOREIGN_REGIME.key, currency="USD")],
            {1: Decimal("200")},
            fx={"USD": Decimal("80")},
        )
        assert c.gain_inr == Decimal("80000.00")
        assert c.days_to_long_term == 5
        assert c.tax_if_sold_today_inr == Decimal("24960.00")
        assert c.tax_if_sold_on_date_inr == Decimal("10400.00")
        assert c.saves_inr == Decimal("14560.00")

    def test_only_lots_within_the_window(self):
        far = _lot(1, "100", "100", "2026-03-01T00:00:00+00:00")  # long-term from Mar 2027
        assert _wait([_holding(far)], {1: Decimal("200")}) == []
        assert _wait([_holding(far)], {1: Decimal("200")}, window_days=200) != []

    def test_an_already_long_term_lot_has_nothing_to_wait_for(self):
        old = _lot(1, "100", "100", "2024-01-01T00:00:00+00:00")
        assert _wait([_holding(old)], {1: Decimal("200")}) == []

    def test_a_lot_at_a_loss_is_not_listed(self):
        assert _wait([_holding(self.LOT)], {1: Decimal("90")}) == []

    def test_a_locked_lot_cannot_be_sold_today_so_is_not_listed(self):
        # ELSS bought 15 Nov 2025 is locked until Nov 2028; "wait for long-term" cannot apply.
        assert _wait([_holding(self.LOT, lock_in_months=36)], {1: Decimal("200")}) == []

    def test_no_rate_for_the_currency_means_no_figure(self):
        lot = _lot(1, "10", "100", "2024-10-20T00:00:00+00:00")
        h = _holding(lot, symbol="AAPL", regime=FOREIGN_REGIME.key, currency="USD")
        assert _wait([h], {1: Decimal("200")}, fx={}) == []

    def test_unavailable_baseline_values_nothing(self):
        assert _wait([_holding(self.LOT)], {1: Decimal("200")}, baseline_available=False) == []

    def test_ranked_by_what_waiting_saves(self):
        small = _lot(1, "10", "100", "2025-11-15T00:00:00+00:00")  # gain 1,000
        big = _lot(2, "100", "100", "2025-11-15T00:00:00+00:00")  # gain 10,000
        found = _wait(
            [_holding(small, holding_id=1, symbol="A"), _holding(big, holding_id=2, symbol="B")],
            {1: Decimal("200"), 2: Decimal("200")},
        )
        assert [c.symbol for c in found] == ["B", "A"]
        assert [c.saves_inr for c in found] == [Decimal("2080.00"), Decimal("208.00")]


# -------------------------------------------------------------- use the exemption


def _headroom(holdings, prices, *, buckets=None, **kw):
    return exemption_headroom(
        holdings,
        prices,
        as_of=AS_OF,
        fx_rates={},
        realised_buckets=buckets or {},
        profile=PROFILE,
        **kw,
    )


LT_OLD = "2024-01-01T00:00:00+00:00"


class TestUseTheExemption:
    def test_a_gain_that_fits_is_listed_with_the_tax_it_avoids_later(self):
        # 100 x (1,300 - 100) = 120,000, inside the 125,000. Booked now it is tax-free; the same
        # gain taxed later is 120,000 x 13.0% = 15,600.
        plan = _headroom([_holding(_lot(1, "100", "100", LT_OLD))], {1: Decimal("1300")})
        assert plan is not None
        assert plan.exemption_inr == Decimal("125000")
        assert plan.used_inr == Decimal("0.00")
        assert plan.unused_inr == Decimal("125000.00")
        [lot] = plan.lots
        assert lot.gain_inr == Decimal("120000.00")
        assert lot.quantity == Decimal("100")
        assert lot.tax_avoided_later_inr == Decimal("15600.00")
        assert plan.tax_avoided_later_inr == Decimal("15600.00")
        assert plan.deadline == date(2027, 3, 31)

    def test_headroom_is_what_is_left_after_gains_already_booked(self):
        plan = _headroom(
            [_holding(_lot(1, "100", "100", LT_OLD))],
            {1: Decimal("1300")},
            buckets={IN_LT: Decimal("100000")},
        )
        assert plan is not None
        assert plan.used_inr == Decimal("100000.00")
        assert plan.unused_inr == Decimal("25000.00")
        # Only 25,000 of the 120,000 fits: 20.833 units at 1,200 a unit, rounded down.
        [lot] = plan.lots
        assert lot.quantity == Decimal("20.833")
        assert lot.gain_inr <= Decimal("25000.00")

    def test_headroom_is_net_of_loss_set_off(self):
        # Set-off within the year is mandatory: the 30,000 short-term loss reduces the long-term
        # gain to 70,000, so the unused exemption is 125,000 - 70,000 = 55,000 (spec-113 §5.4).
        plan = _headroom(
            [_holding(_lot(1, "100", "100", LT_OLD))],
            {1: Decimal("1300")},
            buckets={IN_LT: Decimal("100000"), IN_ST: Decimal("-30000")},
        )
        assert plan is not None
        assert plan.used_inr == Decimal("70000.00")
        assert plan.unused_inr == Decimal("55000.00")

    def test_two_holdings_split_the_headroom(self):
        a = _holding(_lot(1, "1000", "100", LT_OLD), holding_id=1, symbol="A")  # gain 100,000
        b = _holding(_lot(2, "100", "100", LT_OLD), holding_id=2, symbol="B")  # 400 a unit
        plan = _headroom([a, b], {1: Decimal("200"), 2: Decimal("500")})
        assert plan is not None
        assert [x.symbol for x in plan.lots] == ["A", "B"]
        assert plan.lots[0].gain_inr == Decimal("100000.00")
        # 25,000 left at 400 a unit -> 62.5 units, exactly filling the exemption.
        assert plan.lots[1].quantity == Decimal("62.500")
        assert plan.lots[1].gain_inr == Decimal("25000.00")
        assert sum((x.gain_inr for x in plan.lots), Decimal("0")) == Decimal("125000.00")

    def test_nothing_when_the_exemption_is_already_used(self):
        h = _holding(_lot(1, "100", "100", LT_OLD))
        assert _headroom([h], {1: Decimal("1300")}, buckets={IN_LT: Decimal("200000")}) is None

    def test_short_term_lots_are_not_eligible(self):
        young = _lot(1, "100", "100", "2026-06-01T00:00:00+00:00")
        assert _headroom([_holding(young)], {1: Decimal("1300")}) is None

    def test_foreign_lots_have_no_exemption_to_use(self):
        lot = _lot(1, "10", "100", "2024-01-01T00:00:00+00:00")
        h = _holding(lot, symbol="AAPL", regime=FOREIGN_REGIME.key, currency="USD")
        assert _headroom([h], {1: Decimal("200")}) is None

    def test_lots_at_a_loss_are_not_eligible(self):
        assert _headroom([_holding(_lot(1, "100", "100", LT_OLD))], {1: Decimal("90")}) is None

    def test_a_locked_lot_is_not_eligible(self):
        h = _holding(_lot(1, "100", "100", LT_OLD), lock_in_months=120)
        assert _headroom([h], {1: Decimal("1300")}) is None

    def test_no_headroom_figure_when_the_baseline_is_unavailable(self):
        h = _holding(_lot(1, "100", "100", LT_OLD))
        assert _headroom([h], {1: Decimal("1300")}, baseline_available=False) is None
