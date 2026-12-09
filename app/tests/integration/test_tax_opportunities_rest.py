"""spec-113 §5.4: GET /investing/tax/opportunities, the "Ways to pay less" list.

Three kinds, one list, each valued by the tax engine (never ``loss x flat rate``):
harvest a loss, wait for long-term, use the unused Sec 112A exemption. Profile pinned to a 30% slab
with no surcharge and 4% cess: Indian short-term 20.8%, long-term 13.0% above the 125,000 exemption.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from httpx import AsyncClient

from app.investing.tax import engine as tax_engine
from app.tests.integration.test_tax_whatif_tools import (
    NOW,
    _account,
    _order,
    _register,
    _set_price,
)

OPPORTUNITIES = "/v1/investing/tax/opportunities"
HARVEST = "/v1/investing/tax/harvest-candidates"
INSTRUMENTS = "/v1/investing/instruments"


async def _profile(client: AsyncClient) -> None:
    res = await client.patch(
        "/v1/investing/tax/profile",
        json={"other_income": "3000000", "tax_regime": "new", "surcharge_override_pct": "0"},
    )
    assert res.status_code == 200, res.text


async def _setup(client: AsyncClient, suffix: str) -> dict:
    ctx = await _register(client, suffix)
    await _profile(client)
    ctx["account"] = await _account(client, "in-broker", "INR", market_scope="india")
    return ctx


async def _buy(ctx: dict, client: AsyncClient, symbol: str, qty: str, cost: str, days_ago: int):
    await _order(
        client, ctx["account"], "buy", symbol, qty, cost, NOW - timedelta(days=days_ago), "INR"
    )


async def _get(client: AsyncClient, **params) -> dict:
    res = await client.get(OPPORTUNITIES, params=params)
    assert res.status_code == 200, res.text
    return res.json()


def _kinds(body: dict) -> list[str]:
    return [o["kind"] for o in body["opportunities"]]


# ------------------------------------------------------------------- basics


@pytest.mark.asyncio
async def test_requires_auth(client: AsyncClient):
    assert (await client.get(OPPORTUNITIES)).status_code == 401


@pytest.mark.asyncio
async def test_an_empty_workspace_has_nothing_to_suggest(client: AsyncClient):
    await _setup(client, "opp-empty")
    body = await _get(client)
    assert body["status"] == "success"
    assert body["opportunities"] == []
    assert Decimal(body["total_saves_this_fy_inr"]) == 0


@pytest.mark.asyncio
async def test_limit_is_validated(client: AsyncClient):
    await _setup(client, "opp-limit")
    for bad in (0, 51):
        res = await client.get(OPPORTUNITIES, params={"limit": bad})
        assert res.status_code == 422 and res.json()["code"] == "invalid_page", bad


# --------------------------------------------------------- wait for long-term


@pytest.mark.asyncio
async def test_wait_for_long_term_shows_the_date_and_what_waiting_saves(client: AsyncClient):
    ctx = await _setup(client, "opp-wait")
    await _buy(ctx, client, "INFY", "100", "100", days_ago=335)  # long-term in about 30 days
    await _set_price(ctx["workspace_id"], "INFY", "200")  # gain 10,000

    body = await _get(client)

    [item] = body["opportunities"]
    assert item["kind"] == "wait_for_long_term"
    assert item["timing"] == "this_fy"
    assert item["symbol"] == "INFY"
    # Today: 10,000 x 20.8% = 2,080. After the date it is long-term and inside the 125,000 exemption.
    assert Decimal(item["tax_if_sold_today_inr"]) == Decimal("2080.00")
    assert Decimal(item["tax_if_sold_on_date_inr"]) == 0
    assert Decimal(item["saves_inr"]) == Decimal("2080.00")
    assert 1 <= item["days_to_long_term"] <= 60
    assert item["wait_until"]
    assert "INFY" in item["headline"] and item["detail"]
    assert Decimal(body["total_saves_this_fy_inr"]) == Decimal("2080.00")


@pytest.mark.asyncio
async def test_a_locked_elss_lot_is_not_offered_for_waiting(client: AsyncClient):
    ctx = await _setup(client, "opp-elss")
    await _buy(ctx, client, "INFY", "100", "100", days_ago=335)
    await _set_price(ctx["workspace_id"], "INFY", "200")
    listing = (await client.get(INSTRUMENTS)).json()
    items = listing["items"] if isinstance(listing, dict) else listing
    instrument = next(i for i in items if i["symbol"] == "INFY")
    res = await client.patch(
        f"{INSTRUMENTS}/{instrument['public_id']}", json={"lock_in_months": 36}
    )
    assert res.status_code == 200, res.text

    assert (await _get(client))["opportunities"] == []


# --------------------------------------------------------- use the exemption


@pytest.mark.asyncio
async def test_use_the_exemption_lists_the_headroom_and_the_lots_that_fit(client: AsyncClient):
    ctx = await _setup(client, "opp-exempt")
    await _buy(ctx, client, "LTFUND", "100", "100", days_ago=800)  # long-term
    await _set_price(ctx["workspace_id"], "LTFUND", "1300")  # gain 120,000

    body = await _get(client)

    [item] = body["opportunities"]
    assert item["kind"] == "use_exemption"
    assert item["timing"] == "later_years"
    assert Decimal(item["exemption_inr"]) == 125000
    assert Decimal(item["used_inr"]) == 0
    assert Decimal(item["unused_inr"]) == Decimal("125000.00")
    assert Decimal(item["fills_inr"]) == Decimal("120000.00")
    # The same 120,000 taxed in a later year: 120,000 x 12.5% x 1.04.
    assert Decimal(item["saves_inr"]) == Decimal("15600.00")
    [lot] = item["lots"]
    assert lot["symbol"] == "LTFUND" and Decimal(lot["gain_inr"]) == Decimal("120000.00")
    assert item["act_by"].endswith("-03-31")
    # It saves nothing THIS year, so it is not part of that total.
    assert Decimal(body["total_saves_this_fy_inr"]) == 0


# ------------------------------------------------------------------- harvest


@pytest.mark.asyncio
async def test_only_losses_that_save_tax_this_year_are_listed(client: AsyncClient):
    ctx = await _setup(client, "opp-harvest")
    # Realised Indian short-term gain of 1,000 (bought 200 days ago, sold 10 days ago).
    await _buy(ctx, client, "SOLD", "10", "100", days_ago=200)
    await _order(
        client, ctx["account"], "sell", "SOLD", "10", "200", NOW - timedelta(days=10), "INR"
    )
    # An open short-term lot 2,000 under water: it can absorb the 1,000 gain.
    await _buy(ctx, client, "LOSER", "100", "100", days_ago=100)
    await _set_price(ctx["workspace_id"], "LOSER", "80")

    body = await _get(client)

    [item] = body["opportunities"]
    assert item["kind"] == "harvest_loss" and item["timing"] == "this_fy"
    assert item["symbol"] == "LOSER"
    assert Decimal(item["saves_inr"]) == Decimal("208.00")  # 1,000 x 20.8%


@pytest.mark.asyncio
async def test_a_loss_no_gain_can_absorb_is_not_an_opportunity(client: AsyncClient):
    ctx = await _setup(client, "opp-harvest-none")
    await _buy(ctx, client, "LOSER", "100", "100", days_ago=100)
    await _set_price(ctx["workspace_id"], "LOSER", "80")  # nothing realised to offset
    assert (await _get(client))["opportunities"] == []


@pytest.mark.asyncio
async def test_fifo_later_loss_behind_gains_excluded_when_overall_is_a_gain(client: AsyncClient):
    ctx = await _setup(client, "opp-fifo-gain")
    await _buy(ctx, client, "SOLD", "10", "100", days_ago=200)
    await _order(
        client, ctx["account"], "sell", "SOLD", "10", "200", NOW - timedelta(days=10), "INR"
    )
    # 3 lots: +500, +300, -500 at current price 100 -> overall +300 gain under FIFO.
    await _buy(ctx, client, "MIXED", "10", "50", days_ago=120)
    await _buy(ctx, client, "MIXED", "10", "70", days_ago=90)
    await _buy(ctx, client, "MIXED", "10", "150", days_ago=60)
    await _set_price(ctx["workspace_id"], "MIXED", "100")

    harvest = (await client.get(HARVEST)).json()
    assert harvest["candidates"] == []
    assert (await _get(client))["opportunities"] == []


@pytest.mark.asyncio
async def test_fifo_later_loss_behind_gains_suggests_all_lots_when_overall_is_a_loss(
    client: AsyncClient,
):
    ctx = await _setup(client, "opp-fifo-loss")
    await _buy(ctx, client, "SOLD", "10", "100", days_ago=200)
    await _order(
        client, ctx["account"], "sell", "SOLD", "10", "200", NOW - timedelta(days=10), "INR"
    )
    # 3 lots: +100, +100, -500 at current price 100 -> overall -300 loss across 30 units.
    await _buy(ctx, client, "MIXED", "10", "90", days_ago=120)
    await _buy(ctx, client, "MIXED", "10", "90", days_ago=90)
    await _buy(ctx, client, "MIXED", "10", "150", days_ago=60)
    await _set_price(ctx["workspace_id"], "MIXED", "100")

    [item] = (await _get(client))["opportunities"]
    assert item["kind"] == "harvest_loss"
    assert item["symbol"] == "MIXED"
    assert Decimal(item["quantity"]) == 30
    assert Decimal(item["saves_inr"]) == Decimal("62.40")  # 300 x 20.8%


@pytest.mark.asyncio
async def test_opportunities_picks_one_best_fifo_slice_per_holding(client: AsyncClient):
    ctx = await _setup(client, "opp-fifo-dedup")
    await _buy(ctx, client, "SOLD", "10", "100", days_ago=200)
    await _order(
        client, ctx["account"], "sell", "SOLD", "10", "115", NOW - timedelta(days=10), "INR"
    )  # +150 gain
    # 2 losing lots: -200 each. Lot 1 alone (10 units) saturates the +150 gain -> saves 31.20.
    await _buy(ctx, client, "LOSER", "10", "120", days_ago=120)
    await _buy(ctx, client, "LOSER", "10", "120", days_ago=60)
    await _set_price(ctx["workspace_id"], "LOSER", "100")

    body = await _get(client)
    [item] = body["opportunities"]
    assert item["symbol"] == "LOSER"
    assert Decimal(item["quantity"]) == 10
    assert Decimal(item["saves_inr"]) == Decimal("31.20")
    assert Decimal(body["total_saves_this_fy_inr"]) == Decimal("31.20")


# ------------------------------------------------------------------- ranking


@pytest.mark.asyncio
async def test_ranked_by_what_is_saved_this_year_with_later_savings_last(client: AsyncClient):
    ctx = await _setup(client, "opp-rank")
    await _buy(ctx, client, "SOLD", "10", "100", days_ago=200)
    await _order(
        client, ctx["account"], "sell", "SOLD", "10", "200", NOW - timedelta(days=10), "INR"
    )
    await _buy(ctx, client, "LOSER", "100", "100", days_ago=100)
    await _set_price(ctx["workspace_id"], "LOSER", "80")  # harvest saves 208
    await _buy(ctx, client, "INFY", "100", "100", days_ago=335)
    await _set_price(ctx["workspace_id"], "INFY", "200")  # wait saves 2,080
    await _buy(ctx, client, "LTFUND", "100", "100", days_ago=800)
    await _set_price(ctx["workspace_id"], "LTFUND", "1300")  # exemption, later

    body = await _get(client)

    assert _kinds(body) == ["wait_for_long_term", "harvest_loss", "use_exemption"]
    assert Decimal(body["total_saves_this_fy_inr"]) == Decimal("2288.00")  # 2,080 + 208


@pytest.mark.asyncio
async def test_limit_caps_each_kind(client: AsyncClient):
    ctx = await _setup(client, "opp-cap")
    for symbol in ("AAA", "BBB", "CCC"):
        await _buy(ctx, client, symbol, "100", "100", days_ago=335)
        await _set_price(ctx["workspace_id"], symbol, "200")
    assert len((await _get(client))["opportunities"]) == 3
    assert len((await _get(client, limit=2))["opportunities"]) == 2


# --------------------------------------------------------------- one replay


@pytest.mark.asyncio
async def test_opportunities_replay_no_more_than_harvest_does(client: AsyncClient):
    """spec-114 §8 / 1 GB VM: the year's position is computed once, not once per kind."""
    ctx = await _setup(client, "opp-replay")
    await _buy(ctx, client, "SOLD", "10", "100", days_ago=200)
    await _order(
        client, ctx["account"], "sell", "SOLD", "10", "200", NOW - timedelta(days=10), "INR"
    )
    await _buy(ctx, client, "LOSER", "100", "100", days_ago=100)
    await _set_price(ctx["workspace_id"], "LOSER", "80")
    await _buy(ctx, client, "INFY", "100", "100", days_ago=335)
    await _set_price(ctx["workspace_id"], "INFY", "200")

    counts: dict[str, int] = {}
    real = tax_engine.replay_fifo_lots

    for name, url in (("harvest", HARVEST), ("opportunities", OPPORTUNITIES)):
        calls = 0

        def counting(*args, _real=real, **kwargs):
            nonlocal calls
            calls += 1
            return _real(*args, **kwargs)

        with patch.object(tax_engine, "replay_fifo_lots", counting):
            assert (await client.get(url)).status_code == 200
        counts[name] = calls

    assert counts["harvest"] > 0
    assert counts["opportunities"] == counts["harvest"]
