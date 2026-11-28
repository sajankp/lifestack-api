"""ELSS lock-in (spec-113 §5.5): per-purchase lock dates and the name suggestion.

A lock-in is a property of the instrument (``Instrument.lock_in_months``) but it
runs from each *purchase*: every SIP instalment unlocks on its own date. The
tax treatment of a locked lot is unchanged (equity mutual fund, Indian regime);
the lock only decides whether a lot may be offered as a sale.
"""

from __future__ import annotations

import re
from datetime import date, datetime

from app.investing.tax.fy import add_months
from app.investing.tax.holding_period import as_day

DEFAULT_ELSS_LOCK_IN_MONTHS = 36

# "ELSS" or "Tax Saver" as whole words, any case. "Elsster" and "Taxsaver" do not match.
_ELSS_NAME = re.compile(r"\b(ELSS|Tax\s+Saver)\b", re.IGNORECASE)


def suggested_lock_in_months(name: str | None) -> int | None:
    """Lock-in to offer for a fund name, or ``None``.

    A suggestion only: the owner confirms it, and it is never stored silently.
    """
    if name and _ELSS_NAME.search(name):
        return DEFAULT_ELSS_LOCK_IN_MONTHS
    return None


def locked_until(acquired_at: datetime, lock_in_months: int | None) -> date | None:
    """The first day a lot bought at ``acquired_at`` may be sold, or ``None`` if never locked.

    Calendar months, clamped to month length (a 29 Feb purchase unlocks on 28 Feb).
    """
    if not lock_in_months or lock_in_months <= 0:
        return None
    return add_months(as_day(acquired_at), lock_in_months).date()


def is_locked_on(acquired_at: datetime, lock_in_months: int | None, on: datetime) -> bool:
    """True while ``on`` is before the unlock date (the anniversary itself is sellable)."""
    unlock = locked_until(acquired_at, lock_in_months)
    return unlock is not None and as_day(on).date() < unlock
