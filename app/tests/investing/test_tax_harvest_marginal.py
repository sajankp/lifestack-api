"""spec-114 T3: harvest candidates are valued by the engine diff, not by loss x flat rate.

``tax_saved = tax(current position) - tax(current position + this lot's loss)``. A loss with no gain
to absorb saves nothing this year but is banked as a carry-forward loss. Each lot is valued on its
own against the position so far (not cumulatively).
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from app.investing.tax.regime import FOREIGN_REGIME, INDIAN_REGIME, RegimeType
from app.investing.tax.set_off import CarryForwardRow, tax_from_buckets
from app.investing.tax.simulation import harvest_candidates
from app.investing.tax.tax_profile import TaxProfile
from app.tests.investing.test_tax_simulation import holding, lot

D = Decimal
AS_OF = datetime(2026, 10, 16, tzinfo=UTC)
FOR_ST = (RegimeType.foreign, "short_term")
FOR_LT = (RegimeType.foreign, "long_term")
IND_ST = (RegimeType.indian, "short_term")
IND_LT = (RegimeType.indian, "long_term")
USD90 = {"USD": D("90")}
PROFILE = TaxProfile(
    other_income=D("3000000"), slab_override_pct=D("0.30"), surcharge_override_pct=D("0")
)

# 10 AAPL bought 100 in Jan 2026 (short-term in Oct 2026), now 50: a 500 USD loss = 45,000 INR.
ST_LOSS_LOT = (lot(1, "10", "100", "2026-01-15T00:00:00+00:00"),)
# 10 AAPL bought 200 in 2022 (long-term), now 100: a 1,000 USD loss = 90,000 INR.
LT_LOSS_LOT = (lot(2, "10", "200", "2022-01-15T00:00:00+00:00"),)


def run(holdings, prices, *, gains=None, rows=(), fx=USD90, profile=PROFILE, **kwargs):
    return harvest_candidates(
        holdings,
        prices,
        as_of=AS_OF,
        fx_rates=fx,
        realised_buckets=gains or {},
        profile=profile,
        carry_forward_rows=rows,
        **kwargs,
    )


def engine_saving(gains, loss_inr, key, rows=(), profile=PROFILE) -> Decimal:
    before = tax_from_buckets(gains, profile, rows).total_tax_inr
    after = tax_from_buckets({**gains, key: gains.get(key, D("0")) - loss_inr}, profile, rows)
    return before - after.total_tax_inr


def test_no_realised_gains_means_a_short_term_loss_saves_nothing_now():
    h = holding(lots=ST_LOSS_LOT)
    [c] = run([h], {1: D("50")})
    assert c.unrealised_loss_native == D("500.00")
    assert c.saves_now_inr == D("0.00")
    assert c.tax_saved_inr == D("0.00")
    assert c.adds_to_carry_forward_inr == D("45000.00")
    assert "carry" in c.reason.lower()


def test_a_foreign_short_term_gain_makes_the_saving_the_engine_diff():
    gains = {FOR_ST: D("100000")}
    h = holding(lots=ST_LOSS_LOT)
    [c] = run([h], {1: D("50")}, gains=gains)
    expected = engine_saving(gains, D("45000"), FOR_ST)
    assert expected == D("14040.00")  # 45,000 x 0.30 x 1.04
    assert c.saves_now_inr == expected
    assert c.tax_saved_inr == expected
    assert c.tax_saved_native == D("156.00")  # 14,040 / 90
    assert c.adds_to_carry_forward_inr == D("0.00")
    assert c.rate_pct == D("0.312")  # the effective rate the engine produced


def test_no_stcg_rate_is_needed_because_the_engine_knows_the_slab():
    h = holding(lots=ST_LOSS_LOT)
    [c] = run([h], {1: D("50")}, gains={FOR_ST: D("100000")})
    assert c.rate_pct is not None and c.saves_now_inr > 0


def test_stcg_rate_still_overrides_the_slab_for_foreign_short_term():
    h = holding(lots=ST_LOSS_LOT)
    [c] = run([h], {1: D("50")}, gains={FOR_ST: D("100000")}, stcg_rate_pct=D("0.10"))
    assert c.saves_now_inr == D("4680.00")  # 45,000 x 0.10 x 1.04


def test_a_long_term_loss_cannot_absorb_short_term_gains():
    h = holding(lots=LT_LOSS_LOT)
    [c] = run([h], {1: D("100")}, gains={FOR_ST: D("500000")})
    assert c.is_long_term is True
    assert c.saves_now_inr == D("0.00")
    assert c.adds_to_carry_forward_inr == D("90000.00")


def test_a_long_term_loss_against_long_term_gains():
    h = holding(
        holding_id=2,
        symbol="NIFTYBEES",
        currency="INR",
        regime=INDIAN_REGIME.key,
        lots=(lot(3, "100", "250", "2022-01-15T00:00:00+00:00"),),  # loss 5,000 INR at price 200
    )
    # Foreign LT gain 50,000 absorbs it at 12.5%: 5,000 x 0.125 x 1.04 = 650.
    [c] = run([h], {2: D("200")}, gains={FOR_LT: D("50000")})
    assert c.saves_now_inr == D("650.00")
    assert c.tax_saved_native == D("650.00")  # INR holding: native == INR


def test_a_partly_absorbed_loss_splits_between_saved_and_carried():
    h = holding(lots=ST_LOSS_LOT)  # 45,000 INR loss
    [c] = run([h], {1: D("50")}, gains={FOR_ST: D("30000")})
    assert c.saves_now_inr == D("9360.00")  # 30,000 x 0.30 x 1.04
    assert c.adds_to_carry_forward_inr == D("15000.00")


def test_brought_forward_losses_use_the_gains_first():
    rows = [
        CarryForwardRow(
            applies_to_fy="2026-27",
            arising_fy="2025-26",
            term="short_term",
            amount_inr=D("100000"),
        )
    ]
    h = holding(lots=ST_LOSS_LOT)
    [c] = run([h], {1: D("50")}, gains={FOR_ST: D("100000")}, rows=rows)
    assert c.saves_now_inr == D("0.00")  # nothing left to absorb this year
    assert c.adds_to_carry_forward_inr == D("45000.00")


def test_each_lot_is_valued_on_its_own_not_cumulatively():
    h = holding(lots=(lot(1, "10", "100", "2026-01-15T00:00:00+00:00"),) * 1)
    h2 = holding(
        holding_id=2,
        symbol="MSFT",
        lots=(lot(2, "10", "100", "2026-01-15T00:00:00+00:00"),),
    )
    gains = {FOR_ST: D("60000")}
    # Each lot's loss is 45,000 INR; together 90,000 would exceed the 60,000 gain.
    cs = run([h, h2], {1: D("50"), 2: D("50")}, gains=gains)
    assert [c.saves_now_inr for c in cs] == [D("14040.00"), D("14040.00")]


def test_savers_rank_before_zero_savers_which_rank_by_carry_forward():
    saver = holding(holding_id=1, symbol="AAPL", lots=ST_LOSS_LOT)  # saves 14,040
    small = holding(
        holding_id=2,
        symbol="SMALL",
        currency="INR",
        regime=INDIAN_REGIME.key,
        lots=(
            lot(5, "10", "100", "2022-01-15T00:00:00+00:00"),
        ),  # LT loss 500, nothing LT to absorb
    )
    big = holding(
        holding_id=3,
        symbol="BIG",
        currency="INR",
        regime=INDIAN_REGIME.key,
        lots=(lot(6, "100", "100", "2022-01-15T00:00:00+00:00"),),  # LT loss 5,000
    )
    cs = run(
        [small, big, saver],
        {1: D("50"), 2: D("50"), 3: D("50")},
        gains={FOR_ST: D("100000")},
    )
    assert [c.symbol for c in cs] == ["AAPL", "BIG", "SMALL"]
    assert [c.saves_now_inr for c in cs] == [D("14040.00"), D("0.00"), D("0.00")]
    assert cs[1].adds_to_carry_forward_inr == D("5000.00")


def test_currency_without_a_rate_is_not_valued_and_ranks_last():
    gbp = holding(holding_id=1, symbol="VOD", currency="GBP", lots=LT_LOSS_LOT)
    inr = holding(
        holding_id=2,
        symbol="NIFTYBEES",
        currency="INR",
        regime=INDIAN_REGIME.key,
        lots=(lot(3, "100", "250", "2022-01-15T00:00:00+00:00"),),
    )
    cs = run([gbp, inr], {1: D("100"), 2: D("200")}, gains={FOR_LT: D("50000")}, fx=USD90)
    assert [c.symbol for c in cs] == ["NIFTYBEES", "VOD"]
    assert cs[1].saves_now_inr is None and cs[1].adds_to_carry_forward_inr is None
    assert cs[1].tax_saved_native is None and cs[1].tax_saved_inr is None
    assert cs[1].unrealised_loss_native == D("1000.00")  # the loss itself is still reported


def test_an_uncomputable_baseline_values_nothing_and_ranks_by_loss():
    big = holding(holding_id=1, symbol="AAPL", lots=LT_LOSS_LOT)  # 1,000 USD
    small = holding(holding_id=2, symbol="MSFT", lots=ST_LOSS_LOT)  # 500 USD
    cs = run([small, big], {1: D("100"), 2: D("50")}, baseline_available=False)
    assert [c.symbol for c in cs] == ["AAPL", "MSFT"]
    assert all(c.saves_now_inr is None and c.tax_saved_inr is None for c in cs)


def test_profitable_lots_and_unpriced_holdings_are_still_excluded():
    h = holding(lots=(lot(1, "10", "100", "2024-01-15T00:00:00+00:00"),))
    assert run([h], {1: D("150")}) == []
    assert run([h], {}) == []


def test_the_regime_helpers_the_tests_rely_on_exist():
    assert FOREIGN_REGIME.key == RegimeType.foreign
