"""spec-113 §5.4: GET /investing/tax/dates — every upcoming tax date in one list.

Wiring tests: the pure date arithmetic is covered in ``test_tax_dates.py``. Order dates are relative
to now, and the service reads each order's day in the user's zone (Asia/Kolkata by default), so
expected dates are worked out in that zone too.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from httpx import AsyncClient

from app.investing.tax import engine as tax_engine
from app.investing.tax.dates import advance_tax_dates
from app.investing.tax.fy import fy_label_for_date
from app.tests.integration.test_tax_whatif_tools import (
    NOW,
    _account,
    _fy_start_utc,
    _order,
    _register,
    _seed_fx,
    _set_price,
)

DATES = "/v1/investing/tax/dates"
INSTRUMENTS = "/v1/investing/instruments"
IST = ZoneInfo("Asia/Kolkata")
TODAY_IST = NOW.astimezone(IST).date()


async def _setup(client: AsyncClient, suffix: str) -> dict:
    ctx = await _register(client, suffix)
    res = await client.patch(
        "/v1/investing/tax/profile",
        json={"other_income": "3000000", "tax_regime": "new", "surcharge_override_pct": "0"},
    )
    assert res.status_code == 200, res.text
    ctx["account"] = await _account(client, "in-broker", "INR", market_scope="india")
    return ctx


async def _get(client: AsyncClient, **params) -> dict:
    res = await client.get(DATES, params=params)
    assert res.status_code == 200, res.text
    return res.json()


def _of(body: dict, kind: str) -> list[dict]:
    return [d for d in body["dates"] if d["kind"] == kind]


@pytest.mark.asyncio
async def test_requires_auth(client: AsyncClient):
    assert (await client.get(DATES)).status_code == 401


@pytest.mark.asyncio
async def test_horizon_is_validated(client: AsyncClient):
    await _setup(client, "dates-horizon")
    for bad in (0, 366):
        res = await client.get(DATES, params={"horizon_days": bad})
        assert res.status_code == 422 and res.json()["code"] == "invalid_number", bad


@pytest.mark.asyncio
async def test_an_empty_workspace_has_no_dates(client: AsyncClient):
    await _setup(client, "dates-empty")
    body = await _get(client)
    assert body["dates"] == [] and body["status"] == "success"


@pytest.mark.asyncio
async def test_lots_turning_long_term_are_listed_with_the_date(client: AsyncClient):
    ctx = await _setup(client, "dates-lt")
    await _order(
        client, ctx["account"], "buy", "INFY", "10", "100", NOW - timedelta(days=335), "INR"
    )
    await _order(
        client, ctx["account"], "buy", "OLD", "10", "100", NOW - timedelta(days=800), "INR"
    )

    body = await _get(client)

    [item] = _of(body, "long_term")  # OLD is already long-term; only INFY is coming up
    assert item["symbol"] == "INFY" and Decimal(item["quantity"]) == 10
    assert 1 <= item["days_until"] <= 90
    assert item["estimate"] is False
    assert "short-term" in item["detail"]


@pytest.mark.asyncio
async def test_a_lock_in_ending_soon_is_listed(client: AsyncClient):
    ctx = await _setup(client, "dates-elss")
    # 36 months is about 1,096 days: bought 1,080 days ago it unlocks in about two weeks.
    await _order(
        client, ctx["account"], "buy", "ELSSFND", "10", "100", NOW - timedelta(days=1080), "INR"
    )
    listing = (await client.get(INSTRUMENTS)).json()
    items = listing["items"] if isinstance(listing, dict) else listing
    instrument = next(i for i in items if i["symbol"] == "ELSSFND")
    res = await client.patch(
        f"{INSTRUMENTS}/{instrument['public_id']}", json={"lock_in_months": 36}
    )
    assert res.status_code == 200, res.text

    body = await _get(client)

    [item] = _of(body, "lock_in_end")
    assert item["symbol"] == "ELSSFND"
    assert 0 <= item["days_until"] <= 30
    # It is long-term since 12 months, so it is not also announced as "turning long-term".
    assert _of(body, "long_term") == []


@pytest.mark.asyncio
async def test_foreign_sale_proceeds_not_reinvested_get_a_180_day_mark(client: AsyncClient):
    await _register(client, "dates-lrs")
    await _seed_fx()
    us = await _account(client, "us-broker", "USD", market_scope="foreign")
    sold_at = NOW - timedelta(days=20)
    await _order(client, us, "buy", "AAPL", "10", "100", sold_at - timedelta(days=100), "USD")
    await _order(client, us, "sell", "AAPL", "10", "130", sold_at, "USD")  # proceeds 1,300 USD

    body = await _get(client)

    [item] = _of(body, "lrs_repatriation")
    sold_on = sold_at.astimezone(IST).date()
    assert item["sold_on"] == sold_on.isoformat()
    assert item["date"] == (sold_on + timedelta(days=180)).isoformat()
    assert Decimal(item["unreinvested_native"]) == Decimal("1300.00")
    assert item["currency"] == "USD" and item["account_name"] == "us-broker"
    assert item["estimate"] is True
    assert "1,300.00" in item["detail"]


@pytest.mark.asyncio
async def test_reinvesting_the_proceeds_clears_the_mark(client: AsyncClient):
    await _register(client, "dates-lrs-cleared")
    await _seed_fx()
    us = await _account(client, "us-broker", "USD", market_scope="foreign")
    sold_at = NOW - timedelta(days=20)
    await _order(client, us, "buy", "AAPL", "10", "100", sold_at - timedelta(days=100), "USD")
    await _order(client, us, "sell", "AAPL", "10", "130", sold_at, "USD")
    await _order(client, us, "buy", "MSFT", "10", "130", sold_at + timedelta(days=5), "USD")

    assert _of(await _get(client), "lrs_repatriation") == []


@pytest.mark.asyncio
@pytest.mark.skipif(
    TODAY_IST.month == 3 and TODAY_IST.day > 15,
    reason="every advance-tax instalment of the year has passed after 15 March",
)
async def test_advance_tax_comes_from_the_years_tax_estimate(client: AsyncClient):
    ctx = await _setup(client, "dates-adv")
    sold_at = max(NOW - timedelta(days=10), _fy_start_utc(NOW))
    await _order(
        client, ctx["account"], "buy", "INFY", "100", "100", sold_at - timedelta(days=200), "INR"
    )
    await _order(client, ctx["account"], "sell", "INFY", "100", "1100", sold_at, "INR")
    # Short-term gain of 100,000 at 20% x 1.04 = 20,800 of tax for the year.

    body = await _get(client)

    advance = _of(body, "advance_tax")
    assert advance, "an upcoming instalment is expected before 16 March"
    assert Decimal(body["estimated_tax_inr"]) == Decimal("20800.00")
    final = advance[-1]
    assert final["date"].endswith("-03-15")
    assert Decimal(final["cumulative_inr"]) == Decimal("20800.00")
    assert Decimal(final["outstanding_inr"]) == Decimal("20800.00")  # nothing is recorded as paid
    assert final["estimate"] is True and "No advance tax payments are recorded" in final["detail"]
    for earlier, later in zip(advance, advance[1:], strict=False):
        assert Decimal(earlier["cumulative_inr"]) < Decimal(later["cumulative_inr"])


@pytest.mark.asyncio
async def test_dates_are_sorted_nearest_first(client: AsyncClient):
    ctx = await _setup(client, "dates-sorted")
    await _order(
        client, ctx["account"], "buy", "INFY", "10", "100", NOW - timedelta(days=335), "INR"
    )
    await _order(
        client, ctx["account"], "buy", "TCS", "10", "100", NOW - timedelta(days=345), "INR"
    )
    await _set_price(ctx["workspace_id"], "INFY", "120")

    dates = [d["date"] for d in (await _get(client))["dates"]]
    assert dates == sorted(dates) and len(dates) >= 2


# ------------------------------------------------------------- the briefing

BRIEFING = "/v1/dashboard/briefing"
_INSTALMENT_NEAR = any(
    (d - TODAY_IST).days <= 7
    for d in advance_tax_dates(fy_label_for_date(TODAY_IST), as_of=TODAY_IST)
)


@pytest.mark.asyncio
async def test_a_date_due_within_a_week_reaches_the_briefing(client: AsyncClient):
    ctx = await _setup(client, "dates-brief")
    # Bought 362 days ago: an Indian lot turns long-term in about four days.
    await _order(
        client, ctx["account"], "buy", "INFY", "10", "100", NOW - timedelta(days=362), "INR"
    )

    res = await client.get(BRIEFING)

    assert res.status_code == 200, res.text
    lines = [ln for ln in res.json()["lines"] if ln["source"]["route"] == "/portfolio/tax"]
    [line] = lines
    assert "INFY turns long-term in" in line["text"]
    assert line["actionable"] is True
    assert res.json()["all_clear"] is False


@pytest.mark.asyncio
@pytest.mark.skipif(_INSTALMENT_NEAR, reason="an advance-tax instalment is within 7 days today")
async def test_the_briefing_does_no_fifo_replay_when_no_instalment_is_near(client: AsyncClient):
    """Today loads the briefing; the year's estimate (the replay) is only for an instalment."""
    ctx = await _setup(client, "dates-brief-cheap")
    sold_at = max(NOW - timedelta(days=10), _fy_start_utc(NOW))
    await _order(
        client, ctx["account"], "buy", "INFY", "100", "100", sold_at - timedelta(days=200), "INR"
    )
    await _order(client, ctx["account"], "sell", "INFY", "100", "1100", sold_at, "INR")

    calls = 0
    real = tax_engine.replay_fifo_lots

    def counting(*args, **kwargs):
        nonlocal calls
        calls += 1
        return real(*args, **kwargs)

    with patch.object(tax_engine, "replay_fifo_lots", counting):
        assert (await client.get(BRIEFING)).status_code == 200

    assert calls == 0
