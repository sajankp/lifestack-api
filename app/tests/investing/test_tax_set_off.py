"""spec-114 T1: current-year loss set-off across the four buckets, highest tax first.

``tax_from_buckets`` is pure, so these tests need no database. Every expected number is a hand
calculation: tax = taxable x rate x (1 + surcharge) x (1 + cess), with surcharge forced to 0 and
cess 4%, and other income high enough that the 87A rebate never applies.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.investing.tax.regime import FOREIGN_REGIME, INDIAN_REGIME, RegimeType
from app.investing.tax.set_off import tax_from_buckets
from app.investing.tax.slab import capital_gains_tax, compute_rebate, derive_slab
from app.investing.tax.tax_profile import TaxProfile

D = Decimal
IND_ST = (RegimeType.indian, "short_term")
IND_LT = (RegimeType.indian, "long_term")
FOR_ST = (RegimeType.foreign, "short_term")
FOR_LT = (RegimeType.foreign, "long_term")


def profile(slab: str | None = "0.30", other_income: str = "3000000") -> TaxProfile:
    return TaxProfile(
        other_income=D(other_income),
        slab_override_pct=D(slab) if slab is not None else None,
        surcharge_override_pct=D("0"),
    )


def steps(result):
    return [(s.loss_from, s.applied_to, s.amount_inr, s.rate_pct) for s in result.set_off_steps]


# ---------------------------------------------------------------- ordering


def test_stcl_foreign_offsets_indian_stcg_when_slab_below_20():
    """Slab 10%: Indian short-term (20%) out-ranks foreign long-term (12.5%), so it absorbs first."""
    result = tax_from_buckets(
        {FOR_ST: D("-30000"), IND_ST: D("100000"), FOR_LT: D("50000")}, profile(slab="0.10")
    )
    assert steps(result) == [("foreign:short_term", "indian:short_term", D("30000"), D("0.20"))]
    assert result.buckets["indian:short_term"].set_off_inr == D("30000")
    assert result.buckets["indian:short_term"].taxable_inr == D("70000")
    assert result.buckets["indian:short_term"].tax == D("14560.00")  # 70,000 x 0.20 x 1.04
    assert result.buckets["foreign:long_term"].tax == D("6500.00")  # 50,000 x 0.125 x 1.04
    assert result.buckets["foreign:short_term"].tax == D("0")
    assert result.total_tax_inr == D("21060.00")  # was 27,300 with no set-off


def test_stcl_prefers_foreign_lt_over_a_low_slab_foreign_stcg():
    """Slab 10% is below the 12.5% long-term rate, so the loss goes to foreign long-term first."""
    result = tax_from_buckets(
        {IND_ST: D("-30000"), FOR_ST: D("100000"), FOR_LT: D("50000")}, profile(slab="0.10")
    )
    assert steps(result) == [("indian:short_term", "foreign:long_term", D("30000"), D("0.125"))]
    assert result.buckets["foreign:long_term"].tax == D("2600.00")  # 20,000 x 0.125 x 1.04
    assert result.buckets["foreign:short_term"].tax == D("10400.00")  # 100,000 x 0.10 x 1.04


def test_stcl_goes_to_foreign_stcg_first_when_slab_30():
    result = tax_from_buckets(
        {IND_ST: D("-30000"), FOR_ST: D("100000"), FOR_LT: D("50000"), IND_LT: D("200000")},
        profile(slab="0.30"),
    )
    assert steps(result) == [("indian:short_term", "foreign:short_term", D("30000"), D("0.30"))]
    assert result.buckets["foreign:short_term"].taxable_inr == D("70000")
    assert result.buckets["foreign:short_term"].tax == D("21840.00")  # 70,000 x 0.30 x 1.04
    assert result.buckets["foreign:long_term"].tax == D("6500.00")
    # Indian LT: 200,000 - 125,000 exemption = 75,000 x 0.125 x 1.04
    assert result.buckets["indian:long_term"].tax == D("9750.00")
    assert result.total_tax_inr == D("38090.00")


def test_foreign_lt_ties_ahead_of_indian_lt_above_exemption():
    """Both 12.5%: the foreign tranche absorbs first."""
    result = tax_from_buckets(
        {FOR_ST: D("-10000"), FOR_LT: D("40000"), IND_LT: D("225000")}, profile(slab="0.05")
    )
    assert steps(result) == [("foreign:short_term", "foreign:long_term", D("10000"), D("0.125"))]


# ------------------------------------------------------------ long vs short


def test_ltcl_only_against_long_term():
    """An LTCL with only short-term gains: all unabsorbed, short-term tax unchanged."""
    result = tax_from_buckets({FOR_LT: D("-50000"), IND_ST: D("100000")}, profile(slab="0.30"))
    assert result.set_off_steps == []
    assert result.unabsorbed_loss == {"short_term": D("0"), "long_term": D("50000")}
    assert result.buckets["indian:short_term"].tax == D("20800.00")  # 100,000 x 0.20 x 1.04
    assert result.total_tax_inr == D("20800.00")


def test_ltcl_applied_before_stcl():
    """LTCL takes the long-term gains it alone can use; the STCL then absorbs the rest.

    Applying the short-term loss first would eat long-term gains the LTCL needs and leave a
    long-term loss unabsorbed instead of a (more flexible) short-term one.
    """
    result = tax_from_buckets(
        {IND_LT: D("-20000"), FOR_ST: D("-20000"), FOR_LT: D("30000"), IND_ST: D("5000")},
        profile(slab="0.30"),
    )
    assert steps(result) == [
        ("indian:long_term", "foreign:long_term", D("20000"), D("0.125")),
        ("foreign:short_term", "indian:short_term", D("5000"), D("0.20")),
        ("foreign:short_term", "foreign:long_term", D("10000"), D("0.125")),
    ]
    assert result.unabsorbed_loss == {"short_term": D("5000"), "long_term": D("0")}
    assert result.total_tax_inr == D("0")


def test_losses_reach_exempt_tranche_last():
    """Indian LT 1.5L, STCL 40k: 25k eats the taxed slice, 15k reaches the exempt one."""
    result = tax_from_buckets({IND_LT: D("150000"), FOR_ST: D("-40000")}, profile())
    bucket = result.buckets["indian:long_term"]
    assert bucket.set_off_inr == D("40000")
    assert bucket.taxable_inr == D("0")  # 1.5L - 40k - 1.25L, floored at 0
    assert bucket.tax == D("0")
    assert bucket.exemption_applied == D("110000")  # min(125000, 150000 - 40000)
    assert steps(result) == [
        ("foreign:short_term", "indian:long_term", D("25000"), D("0.125")),
        ("foreign:short_term", "indian:long_term", D("15000"), D("0")),
    ]


def test_exemption_applied_is_min_of_exemption_and_gain_after_set_off():
    for gain, loss, expected in [
        ("300000", "40000", "125000"),
        ("150000", "40000", "110000"),
        ("100000", "40000", "60000"),
        ("100000", "100000", "0"),
    ]:
        result = tax_from_buckets({IND_LT: D(gain), FOR_ST: D("-" + loss)}, profile())
        assert result.buckets["indian:long_term"].exemption_applied == D(expected)


# ----------------------------------------------------- unabsorbed and floors


def test_unabsorbed_reported_never_negative_tax():
    result = tax_from_buckets({FOR_ST: D("-100000"), IND_ST: D("30000")}, profile())
    assert result.unabsorbed_loss == {"short_term": D("70000"), "long_term": D("0")}
    assert result.buckets["indian:short_term"].tax == D("0")
    assert result.buckets["foreign:short_term"].tax == D("0")
    assert result.total_tax_inr == D("0")
    assert all(b.tax >= 0 for b in result.buckets.values())


def test_slab_income_floors_at_zero():
    """A net capital loss never reduces other income, so the slab sees other income alone."""
    result = tax_from_buckets({FOR_ST: D("-200000")}, profile(slab=None, other_income="500000"))
    assert result.slab.total_income_considered == D("500000")
    assert result.unabsorbed_loss == {"short_term": D("200000"), "long_term": D("0")}
    assert result.total_tax_inr == D("0")


def test_slab_income_is_gains_remaining_after_set_off():
    """Net of a fully absorbed loss: other 3,000,000 + (100,000 - 30,000)."""
    result = tax_from_buckets({IND_ST: D("-30000"), FOR_ST: D("100000")}, profile(slab=None))
    assert result.slab.total_income_considered == D("3070000")


# ---------------------------------------------------------------- regression


def _legacy_total(buckets: dict, prof: TaxProfile):
    """The pre-spec-114 engine, verbatim, as the reference for the no-loss case."""
    all_gains = sum(buckets.values(), D("0"))
    slab = derive_slab(
        other_income=prof.other_income,
        capital_gains_income=all_gains,
        tax_regime=prof.tax_regime,
        slab_override_pct=prof.slab_override_pct,
        surcharge_override_pct=prof.surcharge_override_pct,
        cess_pct=prof.cess_pct,
    )
    taxes: dict[str, Decimal] = {}
    for (regime, term), gain in buckets.items():
        spec = INDIAN_REGIME if regime == RegimeType.indian else FOREIGN_REGIME
        if term == "long_term":
            taxable = max(D("0"), gain - spec.ltcg_exemption_inr)
            tax = capital_gains_tax(
                taxable, rate=spec.ltcg_rate_pct, regime_cess=spec.cess_pct, slab=slab
            )
        elif spec.stcg_is_flat:
            tax = capital_gains_tax(
                gain, rate=spec.stcg_flat_rate_pct, regime_cess=spec.cess_pct, slab=slab
            )
        else:
            tax = capital_gains_tax(gain, rate=slab.rate_pct, regime_cess=spec.cess_pct, slab=slab)
        taxes[f"{regime}:{term}"] = tax
    gross = sum(taxes.values(), D("0")).quantize(D("0.01"))
    rebate = compute_rebate(gross, slab.total_income_considered, tax_regime=prof.tax_regime)
    return taxes, (gross - rebate).quantize(D("0.01")), slab


@pytest.mark.parametrize(
    ("buckets", "prof"),
    [
        (
            {IND_ST: D("100000"), IND_LT: D("300000"), FOR_ST: D("50000"), FOR_LT: D("80000")},
            profile(slab=None),
        ),
        ({IND_LT: D("90000"), FOR_LT: D("1000")}, profile(slab="0.20")),
        ({IND_ST: D("40000")}, profile(slab=None, other_income="0")),  # 87A rebate applies
        ({FOR_ST: D("5000000")}, TaxProfile(other_income=D("9000000"))),  # derived surcharge
        ({IND_ST: D("0"), FOR_LT: D("0")}, profile()),
    ],
)
def test_no_losses_matches_old_engine(buckets, prof):
    legacy_taxes, legacy_total, legacy_slab = _legacy_total(buckets, prof)
    result = tax_from_buckets(buckets, prof)
    assert result.total_tax_inr == legacy_total
    assert {k: b.tax for k, b in result.buckets.items()} == legacy_taxes
    assert result.slab.total_income_considered == legacy_slab.total_income_considered
    assert result.slab.rate_pct == legacy_slab.rate_pct
    assert result.set_off_steps == []
    assert result.unabsorbed_loss == {"short_term": D("0"), "long_term": D("0")}
    assert all(b.set_off_inr == 0 for b in result.buckets.values())


# ----------------------------------------------- the owner's real FY 2026-27


def test_real_fy_2026_27_buckets_from_card_t_7ae94ff5():
    """The four buckets `get_tax_summary` returned on 2026-11-28 (card t_7ae94ff5).

    Today's engine reports 81,604.99: the Indian short-term loss of 34,315.91 reduced nothing.
    Set against the highest-taxed gain (foreign short-term, 30% slab + 4% cess = 31.2%) it saves
    34,315.91 x 0.312 = 10,706.57 (81,604.99 -> 70,898.42).
    """
    buckets = {
        IND_LT: D("7069.31"),
        IND_ST: D("-34315.91"),
        FOR_LT: D("295946.08"),
        FOR_ST: D("138243.58"),
    }
    result = tax_from_buckets(buckets, TaxProfile(other_income=D("3000000")))

    assert result.slab.rate_pct == D("0.30")
    assert result.slab.total_income_considered == D("3406943.06")  # unchanged: loss fully absorbed
    assert result.buckets["foreign:short_term"].set_off_inr == D("34315.91")
    assert result.buckets["foreign:short_term"].taxable_inr == D("103927.67")
    assert result.buckets["foreign:short_term"].tax == D("32425.43")  # 103,927.67 x 0.30 x 1.04
    assert result.buckets["foreign:long_term"].tax == D("38472.99")  # as before
    assert result.buckets["indian:long_term"].exemption_applied == D("7069.31")
    assert result.buckets["indian:long_term"].tax == D("0")
    assert result.total_tax_inr == D("70898.42")
    assert D("81604.99") - result.total_tax_inr == D("10706.57")
    assert result.unabsorbed_loss == {"short_term": D("0"), "long_term": D("0")}
    assert steps(result) == [("indian:short_term", "foreign:short_term", D("34315.91"), D("0.30"))]
