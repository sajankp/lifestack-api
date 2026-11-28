"""Loss set-off across the four capital-gains buckets (spec-114).

``tax_from_buckets`` is pure: no I/O, no DB. It takes each bucket's net INR gain (already net of the
gains and losses *inside* that bucket) and returns the tax after setting losses off the way Indian
law allows:

* a short-term loss (STCL) can be set off against **any** capital gain;
* a long-term loss (LTCL) only against **long-term** gains;
* the owner's rule (spec-114 §2.2): losses go against the **highest-taxed** gain first, LTCL before
  STCL, and the ₹1.25L 112A exemption is the last (0%) tranche, so it is eaten last.

Gains are split into *tranches*, each with a marginal rate. Surcharge and cess multiply every tranche
by the same factor, so ordering by base rate is enough. Brought-forward losses (spec-114 §2.3) are
applied afterwards, oldest first, only when the profile says so.

The slab, surcharge and 87A rebate are resolved on ``other_income + the gains that remain after
set-off``. That total does not depend on the order losses are applied in (an LTCL can only ever
absorb long-term gains, an STCL anything), so there is no circularity with the foreign short-term
rate, which *is* the slab. A capital loss never reduces other income.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal

from app.investing.tax.fy import parse_fy_label
from app.investing.tax.regime import FOREIGN_REGIME, INDIAN_REGIME, RegimeSpec, RegimeType
from app.investing.tax.slab import (
    SlabResolution,
    capital_gains_tax,
    compute_rebate,
    derive_slab,
)
from app.investing.tax.tax_profile import TaxProfile

ZERO = Decimal("0")
MONEY = Decimal("0.01")
SHORT_TERM = "short_term"
LONG_TERM = "long_term"
CARRY_FORWARD_YEARS = 8

_SPECS: dict[RegimeType, RegimeSpec] = {
    RegimeType.indian: INDIAN_REGIME,
    RegimeType.foreign: FOREIGN_REGIME,
}

BucketKey = tuple[RegimeType, str]


@dataclass(frozen=True)
class CarryForwardRow:
    """A capital loss brought into ``applies_to_fy`` from ``arising_fy`` (ITR Schedule CFL)."""

    applies_to_fy: str
    arising_fy: str
    term: str
    amount_inr: Decimal
    public_id: str | None = None
    note: str | None = None


@dataclass
class CarryForwardUse:
    """What happened to one brought-forward row."""

    row: CarryForwardRow
    used_inr: Decimal = ZERO

    @property
    def remaining_inr(self) -> Decimal:
        return self.row.amount_inr - self.used_inr

    def as_dict(self) -> dict[str, str | None]:
        return {
            "public_id": self.row.public_id,
            "applies_to_fy": self.row.applies_to_fy,
            "arising_fy": self.row.arising_fy,
            "term": self.row.term,
            "amount_inr": str(self.row.amount_inr),
            "used_inr": str(self.used_inr),
            "remaining_inr": str(self.remaining_inr),
            "note": self.row.note,
        }


@dataclass(frozen=True)
class SetOffStep:
    """``amount_inr`` of ``loss_from`` set off against ``applied_to`` at ``rate_pct`` (a fraction)."""

    loss_from: str
    applied_to: str
    amount_inr: Decimal
    rate_pct: Decimal

    def as_dict(self) -> dict[str, str]:
        return {
            "loss_from": self.loss_from,
            "applied_to": self.applied_to,
            "amount_inr": str(self.amount_inr),
            "rate_pct": str(self.rate_pct),
        }


@dataclass
class BucketTax:
    """One bucket after set-off."""

    gain_inr: Decimal
    set_off_inr: Decimal = ZERO
    carry_forward_set_off_inr: Decimal = ZERO
    taxable_inr: Decimal = ZERO
    exemption_applied: Decimal = ZERO
    tax: Decimal = ZERO


@dataclass
class TaxComputation:
    buckets: dict[str, BucketTax]
    unabsorbed_loss: dict[str, Decimal]
    set_off_steps: list[SetOffStep]
    slab: SlabResolution
    gross_tax: Decimal
    rebate_amount: Decimal
    total_tax_inr: Decimal
    carry_forward_used: list[CarryForwardUse] = field(default_factory=list)
    carry_forward_remaining: list[CarryForwardUse] = field(default_factory=list)
    expired_carry_forward: list[CarryForwardUse] = field(default_factory=list)
    carry_forward_applied: bool = False


@dataclass
class _Tranche:
    key: BucketKey
    term: str
    rate: Decimal
    amount: Decimal
    exempt: bool = False  # the 112A exemption slice (0%)


def bucket_label(key: BucketKey) -> str:
    return f"{key[0]}:{key[1]}"


def describe_bucket(label: str) -> str:
    """``indian:short_term`` -> ``Indian short-term``."""
    regime, _, term = label.partition(":")
    return f"{regime.capitalize()} {term.replace('_', '-')}"


def _start_year(fy_label: str) -> int:
    return parse_fy_label(fy_label)[0].year


def _is_expired(row: CarryForwardRow) -> bool:
    return _start_year(row.applies_to_fy) - _start_year(row.arising_fy) > CARRY_FORWARD_YEARS


def _tranches(gains: Mapping[BucketKey, Decimal], foreign_st_rate: Decimal) -> list[_Tranche]:
    """Positive buckets as tranches, highest rate first; ties foreign before Indian."""
    tranches: list[_Tranche] = []
    for key, gain in gains.items():
        if gain <= 0:
            continue
        regime, term = key
        spec = _SPECS[regime]
        if term == LONG_TERM:
            exemption = min(spec.ltcg_exemption_inr, gain)
            above = gain - exemption
            if above > 0:
                tranches.append(_Tranche(key, term, spec.ltcg_rate_pct, above))
            if exemption > 0:
                tranches.append(_Tranche(key, term, ZERO, exemption, exempt=True))
        else:
            rate = spec.stcg_flat_rate_pct if spec.stcg_is_flat else foreign_st_rate
            tranches.append(_Tranche(key, term, rate or ZERO, gain))
    tranches.sort(key=lambda t: (-t.rate, 0 if t.key[0] == RegimeType.foreign else 1, t.exempt))
    return tranches


def _absorb(
    tranches: list[_Tranche],
    loss_from: str,
    term: str,
    amount: Decimal,
    steps: list[SetOffStep],
    absorbed: dict[BucketKey, Decimal],
) -> Decimal:
    """Set ``amount`` of a ``term`` loss off against ``tranches`` in order; return what is left."""
    left = amount
    for tranche in tranches:
        if left <= 0:
            break
        if term == LONG_TERM and tranche.term != LONG_TERM:
            continue
        take = min(left, tranche.amount)
        if take <= 0:
            continue
        tranche.amount -= take
        left -= take
        absorbed[tranche.key] = absorbed.get(tranche.key, ZERO) + take
        applied_to = bucket_label(tranche.key)
        if steps and (
            steps[-1].loss_from == loss_from
            and steps[-1].applied_to == applied_to
            and steps[-1].rate_pct == tranche.rate
        ):
            last = steps[-1]
            steps[-1] = SetOffStep(loss_from, applied_to, last.amount_inr + take, tranche.rate)
        else:
            steps.append(SetOffStep(loss_from, applied_to, take, tranche.rate))
    return left


@dataclass
class _Pass:
    tranches: list[_Tranche]
    steps: list[SetOffStep]
    current_absorbed: dict[BucketKey, Decimal]
    cf_absorbed: dict[BucketKey, Decimal]
    unabsorbed: dict[str, Decimal]
    cf_uses: list[CarryForwardUse]
    remaining_gains: Decimal


def _run_pass(
    gains: Mapping[BucketKey, Decimal],
    foreign_st_rate: Decimal,
    cf_rows: Sequence[CarryForwardRow],
    apply_carry_forward: bool,
) -> _Pass:
    tranches = _tranches(gains, foreign_st_rate)
    steps: list[SetOffStep] = []
    current_absorbed: dict[BucketKey, Decimal] = {}
    cf_absorbed: dict[BucketKey, Decimal] = {}
    unabsorbed = {SHORT_TERM: ZERO, LONG_TERM: ZERO}

    # Current-year losses: long-term first (they can only go against long-term gains), then
    # short-term, which can go anywhere that is left.
    loss_pools = sorted(
        ((key, -gain) for key, gain in gains.items() if gain < 0),
        key=lambda item: (0 if item[0][1] == LONG_TERM else 1, bucket_label(item[0])),
    )
    for key, loss in loss_pools:
        left = _absorb(tranches, bucket_label(key), key[1], loss, steps, current_absorbed)
        unabsorbed[key[1]] += left

    uses = [CarryForwardUse(row) for row in cf_rows]
    if apply_carry_forward:
        live = [u for u in uses if not _is_expired(u.row)]
        # Oldest first; within a year the long-term row first, since it has fewer places to go.
        live.sort(
            key=lambda u: (_start_year(u.row.arising_fy), 0 if u.row.term == LONG_TERM else 1)
        )
        for use in live:
            left = _absorb(
                tranches,
                f"carry_forward:{use.row.arising_fy}:{use.row.term}",
                use.row.term,
                use.row.amount_inr,
                steps,
                cf_absorbed,
            )
            use.used_inr = use.row.amount_inr - left

    return _Pass(
        tranches=tranches,
        steps=steps,
        current_absorbed=current_absorbed,
        cf_absorbed=cf_absorbed,
        unabsorbed=unabsorbed,
        cf_uses=uses,
        remaining_gains=sum((t.amount for t in tranches), ZERO),
    )


def tax_from_buckets(
    buckets: Mapping[BucketKey, Decimal],
    profile: TaxProfile,
    carry_forward_rows: Sequence[CarryForwardRow] = (),
) -> TaxComputation:
    """Tax for the given bucket gains after set-off. Pure: no I/O.

    ``buckets`` maps ``(regime, term)`` to the bucket's net INR gain (negative for a loss bucket).
    """
    gains = dict(buckets)

    # The remaining gains (and so the slab) are the same whichever way the tranches are ordered,
    # so a first pass with a placeholder foreign short-term rate yields the slab; the second pass
    # orders the tranches with the real rate.
    probe = _run_pass(gains, ZERO, carry_forward_rows, profile.apply_carry_forward)
    slab = derive_slab(
        other_income=profile.other_income,
        capital_gains_income=probe.remaining_gains,
        tax_regime=profile.tax_regime,
        slab_override_pct=profile.slab_override_pct,
        surcharge_override_pct=profile.surcharge_override_pct,
        cess_pct=profile.cess_pct,
    )
    final = _run_pass(gains, slab.rate_pct, carry_forward_rows, profile.apply_carry_forward)

    remaining_by_bucket: dict[BucketKey, Decimal] = {}
    exempt_by_bucket: dict[BucketKey, Decimal] = {}
    for tranche in final.tranches:
        remaining_by_bucket[tranche.key] = remaining_by_bucket.get(tranche.key, ZERO) + (
            ZERO if tranche.exempt else tranche.amount
        )
        if tranche.exempt:
            exempt_by_bucket[tranche.key] = tranche.amount

    result_buckets: dict[str, BucketTax] = {}
    for key, gain in gains.items():
        regime, term = key
        spec = _SPECS[regime]
        bucket = BucketTax(
            gain_inr=gain,
            set_off_inr=final.current_absorbed.get(key, ZERO),
            carry_forward_set_off_inr=final.cf_absorbed.get(key, ZERO),
        )
        taxable = remaining_by_bucket.get(key, ZERO)
        bucket.taxable_inr = taxable
        if term == LONG_TERM:
            bucket.exemption_applied = exempt_by_bucket.get(key, ZERO)
            rate = spec.ltcg_rate_pct
        elif spec.stcg_is_flat and spec.stcg_flat_rate_pct is not None:
            rate = spec.stcg_flat_rate_pct
        else:
            rate = slab.rate_pct
        bucket.tax = capital_gains_tax(taxable, rate=rate, regime_cess=spec.cess_pct, slab=slab)
        result_buckets[bucket_label(key)] = bucket

    gross_tax = sum((b.tax for b in result_buckets.values()), ZERO).quantize(MONEY)
    rebate = compute_rebate(gross_tax, slab.total_income_considered, tax_regime=profile.tax_regime)
    slab.rebate_amount = rebate

    expired = [u for u in final.cf_uses if _is_expired(u.row)]
    live_uses = [u for u in final.cf_uses if not _is_expired(u.row)]
    return TaxComputation(
        buckets=result_buckets,
        unabsorbed_loss=final.unabsorbed,
        set_off_steps=final.steps,
        slab=slab,
        gross_tax=gross_tax,
        rebate_amount=rebate,
        total_tax_inr=(gross_tax - rebate).quantize(MONEY),
        carry_forward_used=[u for u in live_uses if u.used_inr > 0],
        carry_forward_remaining=[u for u in live_uses if u.remaining_inr > 0],
        expired_carry_forward=expired,
        carry_forward_applied=profile.apply_carry_forward,
    )


def _pct(rate: Decimal) -> str:
    return f"{(rate * 100).normalize():f}%"


def _inr(amount: Decimal) -> str:
    return f"₹{amount:,.0f}"


def describe_set_off(computation: TaxComputation) -> list[str]:
    """Plain-language assumption lines for the set-off and the brought-forward losses."""
    lines: list[str] = []
    by_source: dict[str, list[SetOffStep]] = {}
    for step in computation.set_off_steps:
        by_source.setdefault(step.loss_from, []).append(step)
    current = {k: v for k, v in by_source.items() if not k.startswith("carry_forward:")}
    carried = {k: v for k, v in by_source.items() if k.startswith("carry_forward:")}

    def _sentence(source: str, source_steps: list[SetOffStep]) -> str:
        total = sum((s.amount_inr for s in source_steps), ZERO)
        parts = [
            f"{describe_bucket(s.applied_to)} gains ({_pct(s.rate_pct)}) {_inr(s.amount_inr)}"
            for s in source_steps
        ]
        if source.startswith("carry_forward:"):
            _, fy, term = source.split(":")
            origin = f"Brought-forward {term.replace('_', '-')} loss from FY {fy}"
        else:
            origin = f"{describe_bucket(source)} loss of {_inr(total)}"
        return f"{origin} ({_inr(total)}) set off against " + ", then ".join(parts) + "."

    if current:
        lines.append(
            "Losses are set off against the highest-taxed gain first (long-term losses only "
            "against long-term gains). " + " ".join(_sentence(k, v) for k, v in current.items())
        )
    else:
        lines.append("No capital losses were set off this year.")
    unabsorbed = computation.unabsorbed_loss
    if unabsorbed[SHORT_TERM] > 0 or unabsorbed[LONG_TERM] > 0:
        lines.append(
            f"Unabsorbed loss this year: short-term {_inr(unabsorbed[SHORT_TERM])}, "
            f"long-term {_inr(unabsorbed[LONG_TERM])}. It never reduces other income, and carries "
            "forward only if the return is filed on time."
        )

    all_rows = (
        computation.carry_forward_used
        + computation.carry_forward_remaining
        + computation.expired_carry_forward
    )
    if not all_rows:
        lines.append("Brought-forward losses: none recorded.")
    else:
        if not computation.carry_forward_applied:
            lines.append(
                "Brought-forward losses are recorded but not applied "
                "(carry-forward is switched off in the tax profile)."
            )
        elif carried:
            lines.append(" ".join(_sentence(k, v) for k, v in carried.items()))
        else:
            lines.append(
                "Brought-forward losses were recorded but there were no gains left to use."
            )
        if computation.expired_carry_forward:
            lines.append(
                "Not used, older than 8 years: "
                + ", ".join(
                    f"FY {u.row.arising_fy} {u.row.term.replace('_', '-')} {_inr(u.row.amount_inr)}"
                    for u in computation.expired_carry_forward
                )
                + "."
            )
    return lines
