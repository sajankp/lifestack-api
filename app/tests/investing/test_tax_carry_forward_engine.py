"""spec-114 T2: brought-forward capital losses in the pure engine.

Rows are applied after the current year's set-off, oldest first, only when the profile says so;
rows older than 8 financial years are listed, never used. Numbers are hand calculations
(cess 4%, surcharge 0, slab fixed by override, other income high enough to skip the 87A rebate).
"""

from __future__ import annotations

from decimal import Decimal

from app.investing.tax.regime import RegimeType
from app.investing.tax.set_off import CarryForwardRow, describe_set_off, tax_from_buckets
from app.investing.tax.tax_profile import TaxProfile

D = Decimal
IND_ST = (RegimeType.indian, "short_term")
IND_LT = (RegimeType.indian, "long_term")
FOR_ST = (RegimeType.foreign, "short_term")
FOR_LT = (RegimeType.foreign, "long_term")
FY = "2026-27"


def profile(*, apply_carry_forward: bool = True, slab: str = "0.30") -> TaxProfile:
    return TaxProfile(
        other_income=D("3000000"),
        slab_override_pct=D(slab),
        surcharge_override_pct=D("0"),
        apply_carry_forward=apply_carry_forward,
    )


def row(arising: str, term: str, amount: str, applies: str = FY) -> CarryForwardRow:
    return CarryForwardRow(
        applies_to_fy=applies,
        arising_fy=arising,
        term=term,
        amount_inr=D(amount),
        public_id=f"{arising}-{term}",
    )


def test_bf_stcl_after_current_year():
    """Current-year loss first (20k against foreign ST), then the brought-forward 30k."""
    result = tax_from_buckets(
        {IND_ST: D("-20000"), FOR_ST: D("100000"), FOR_LT: D("50000")},
        profile(),
        [row("2024-25", "short_term", "30000")],
    )
    foreign_st = result.buckets["foreign:short_term"]
    assert foreign_st.set_off_inr == D("20000")
    assert foreign_st.carry_forward_set_off_inr == D("30000")
    assert foreign_st.taxable_inr == D("50000")
    assert foreign_st.tax == D("15600.00")  # 50,000 x 0.30 x 1.04
    assert result.buckets["foreign:long_term"].tax == D("6500.00")  # untouched
    assert [(s.loss_from, s.amount_inr) for s in result.set_off_steps] == [
        ("indian:short_term", D("20000")),
        ("carry_forward:2024-25:short_term", D("30000")),
    ]
    (used,) = result.carry_forward_used
    assert (used.row.arising_fy, used.used_inr, used.remaining_inr) == (
        "2024-25",
        D("30000"),
        D("0"),
    )
    assert result.carry_forward_remaining == []
    assert result.expired_carry_forward == []


def test_bf_ltcl_long_term_only():
    """A brought-forward long-term loss never touches short-term gains."""
    result = tax_from_buckets(
        {IND_ST: D("100000"), FOR_LT: D("40000")},
        profile(),
        [row("2023-24", "long_term", "60000")],
    )
    assert result.buckets["foreign:long_term"].carry_forward_set_off_inr == D("40000")
    assert result.buckets["foreign:long_term"].tax == D("0")
    assert result.buckets["indian:short_term"].tax == D("20800.00")  # 100,000 x 0.20 x 1.04
    (used,) = result.carry_forward_used
    assert used.used_inr == D("40000")
    (left,) = result.carry_forward_remaining
    assert left.remaining_inr == D("20000")


def test_bf_oldest_first():
    """A 40k gain takes the older 30k row whole, then 10k of the newer one."""
    rows = [row("2025-26", "short_term", "30000"), row("2022-23", "short_term", "30000")]
    result = tax_from_buckets({FOR_ST: D("40000")}, profile(), rows)
    assert result.buckets["foreign:short_term"].taxable_inr == D("0")
    used = {u.row.arising_fy: u.used_inr for u in result.carry_forward_used}
    assert used == {"2022-23": D("30000"), "2025-26": D("10000")}
    (left,) = result.carry_forward_remaining
    assert (left.row.arising_fy, left.remaining_inr) == ("2025-26", D("20000"))
    assert [s.loss_from for s in result.set_off_steps] == [
        "carry_forward:2022-23:short_term",
        "carry_forward:2025-26:short_term",
    ]


def test_bf_expired_after_8_fys_listed_not_used():
    """Applying to FY 2026-27: FY 2018-19 is 8 years back (usable); FY 2017-18 is 9 (expired)."""
    rows = [row("2017-18", "short_term", "50000"), row("2018-19", "short_term", "20000")]
    result = tax_from_buckets({FOR_ST: D("100000")}, profile(), rows)
    assert result.buckets["foreign:short_term"].taxable_inr == D("80000")
    assert [u.row.arising_fy for u in result.carry_forward_used] == ["2018-19"]
    assert [u.row.arising_fy for u in result.expired_carry_forward] == ["2017-18"]
    assert result.expired_carry_forward[0].used_inr == D("0")
    assert result.carry_forward_remaining == []  # an expired row is not "remaining"


def test_apply_carry_forward_false_ignores_rows():
    rows = [row("2024-25", "short_term", "30000")]
    without = tax_from_buckets({FOR_ST: D("100000")}, profile(apply_carry_forward=False), rows)
    baseline = tax_from_buckets({FOR_ST: D("100000")}, profile(apply_carry_forward=False))
    assert without.total_tax_inr == baseline.total_tax_inr == D("31200.00")
    assert without.carry_forward_used == []
    assert without.buckets["foreign:short_term"].carry_forward_set_off_inr == D("0")
    # Not consumed: still available if the owner switches carry-forward back on.
    (left,) = without.carry_forward_remaining
    assert left.remaining_inr == D("30000")
    assert without.carry_forward_applied is False


def test_bf_long_term_row_goes_first_within_a_year():
    """Same arising year: the long-term row takes the long-term gain it alone can use."""
    rows = [row("2024-25", "short_term", "50000"), row("2024-25", "long_term", "30000")]
    result = tax_from_buckets({FOR_LT: D("30000"), IND_ST: D("20000")}, profile(), rows)
    assert result.buckets["foreign:long_term"].taxable_inr == D("0")
    assert result.buckets["indian:short_term"].taxable_inr == D("0")
    assert {u.row.term: u.used_inr for u in result.carry_forward_used} == {
        "long_term": D("30000"),
        "short_term": D("20000"),
    }


def test_bf_reaches_the_exempt_slice_last_and_lowers_the_exemption():
    result = tax_from_buckets(
        {IND_LT: D("150000")}, profile(), [row("2024-25", "short_term", "40000")]
    )
    bucket = result.buckets["indian:long_term"]
    assert bucket.carry_forward_set_off_inr == D("40000")
    assert bucket.exemption_applied == D("110000")
    assert bucket.tax == D("0")


def test_bf_lowers_the_income_the_slab_sees():
    """Brought-forward losses are part of the set-off, so the slab sees the gains that remain."""
    no_rows = tax_from_buckets({FOR_ST: D("100000")}, TaxProfile(other_income=D("3000000")))
    with_rows = tax_from_buckets(
        {FOR_ST: D("100000")},
        TaxProfile(other_income=D("3000000")),
        [row("2024-25", "short_term", "30000")],
    )
    assert no_rows.slab.total_income_considered == D("3100000")
    assert with_rows.slab.total_income_considered == D("3070000")


def test_assumption_lines_describe_the_set_off_and_the_rows():
    result = tax_from_buckets(
        {IND_ST: D("-20000"), FOR_ST: D("100000")},
        profile(),
        [row("2024-25", "short_term", "30000"), row("2016-17", "long_term", "5000")],
    )
    text = "\n".join(describe_set_off(result))
    assert "highest-taxed" in text
    assert "Indian short-term loss of ₹20,000" in text
    assert "Foreign short-term gains (30%) ₹20,000" in text
    assert "FY 2024-25" in text
    assert "Not used, older than 8 years: FY 2016-17 long-term ₹5,000" in text

    nothing = "\n".join(describe_set_off(tax_from_buckets({FOR_ST: D("100000")}, profile())))
    assert "No capital losses were set off this year." in nothing
    assert "Brought-forward losses: none recorded." in nothing

    off = "\n".join(
        describe_set_off(
            tax_from_buckets(
                {FOR_ST: D("100000")},
                profile(apply_carry_forward=False),
                [row("2024-25", "short_term", "30000")],
            )
        )
    )
    assert "recorded but not applied" in off
