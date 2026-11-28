"""spec-113 §5.5: ELSS lock-in through the instrument API and the what-if endpoints.

The lock-in is set on the instrument by the owner (never silently), runs per purchase,
and keeps locked lots out of the lot list's "sellable" set, the harvest list and the
sale simulation.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from httpx import AsyncClient

from app.tests.integration.test_tax_whatif_tools import (
    NOW,
    _account,
    _holding_ids,
    _order,
    _register,
    _set_price,
)

LOTS = "/v1/investing/tax/lots"
SIMULATE = "/v1/investing/tax/simulate-sale"
HARVEST = "/v1/investing/tax/harvest-candidates"
INSTRUMENTS = "/v1/investing/instruments"


async def _seed_elss(client: AsyncClient, suffix: str) -> dict:
    """An Indian fund bought twice: ~43 months ago (out of a 36-month lock) and 100 days ago."""
    ctx = await _register(client, suffix)
    account = await _account(client, "in-broker", "INR", market_scope="india")
    await _order(client, account, "buy", "ELSSFND", "100", "100", NOW - timedelta(days=1300), "INR")
    await _order(client, account, "buy", "ELSSFND", "50", "100", NOW - timedelta(days=100), "INR")
    await _set_price(ctx["workspace_id"], "ELSSFND", "80")  # below cost: both lots are losses
    ctx["holding_id"] = (await _holding_ids(ctx["workspace_id"]))[("ELSSFND", "in-broker")]
    ctx["account"] = account
    return ctx


async def _instrument(client: AsyncClient, symbol: str) -> dict:
    res = await client.get(INSTRUMENTS)
    assert res.status_code == 200, res.text
    body = res.json()
    items = body["items"] if isinstance(body, dict) else body
    return next(i for i in items if i["symbol"] == symbol)


async def _set_lock_in(client: AsyncClient, symbol: str, months: int | None) -> dict:
    instrument = await _instrument(client, symbol)
    res = await client.patch(
        f"{INSTRUMENTS}/{instrument['public_id']}", json={"lock_in_months": months}
    )
    assert res.status_code == 200, res.text
    return res.json()


# ------------------------------------------------------------- the setting


@pytest.mark.asyncio
async def test_lock_in_is_off_until_the_owner_sets_it(client: AsyncClient):
    await _seed_elss(client, "elss-default")
    assert (await _instrument(client, "ELSSFND"))["lock_in_months"] is None


@pytest.mark.asyncio
async def test_lock_in_can_be_set_and_cleared(client: AsyncClient):
    await _seed_elss(client, "elss-set")
    assert (await _set_lock_in(client, "ELSSFND", 36))["lock_in_months"] == 36
    assert (await _instrument(client, "ELSSFND"))["lock_in_months"] == 36
    assert (await _set_lock_in(client, "ELSSFND", None))["lock_in_months"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [0, -1, 121, 1000])
async def test_lock_in_rejects_out_of_range_values(client: AsyncClient, bad: int):
    await _seed_elss(client, f"elss-bad{bad}".replace("-", "x"))
    instrument = await _instrument(client, "ELSSFND")
    res = await client.patch(
        f"{INSTRUMENTS}/{instrument['public_id']}", json={"lock_in_months": bad}
    )
    assert res.status_code == 422


@pytest.mark.asyncio
async def test_setting_lock_in_on_a_global_reference_forks_a_workspace_copy(client: AsyncClient):
    """The security master is global and read-only; the lock-in is a workspace fact."""
    await _seed_elss(client, "elss-fork")
    res = await client.patch(
        f"{INSTRUMENTS}/{(await _instrument(client, 'ELSSFND'))['public_id']}",
        json={"lock_in_months": 36},
    )
    assert res.status_code == 200, res.text  # not 403 "Cannot modify a global instrument"


@pytest.mark.asyncio
async def test_an_elss_name_gets_a_suggestion_but_is_never_set_silently(client: AsyncClient):
    await _seed_elss(client, "elss-suggest")
    instrument = await _instrument(client, "ELSSFND")
    renamed = await client.patch(
        f"{INSTRUMENTS}/{instrument['public_id']}", json={"name": "Quant ELSS Tax Saver Fund"}
    )
    assert renamed.status_code == 200, renamed.text
    after = await _instrument(client, "ELSSFND")
    assert after["lock_in_suggestion"] == 36
    assert after["lock_in_months"] is None  # suggested, not applied

    await _set_lock_in(client, "ELSSFND", 36)
    confirmed = await _instrument(client, "ELSSFND")
    assert confirmed["lock_in_months"] == 36
    assert confirmed["lock_in_suggestion"] is None  # nothing left to confirm


@pytest.mark.asyncio
async def test_a_plain_fund_gets_no_suggestion(client: AsyncClient):
    await _seed_elss(client, "elss-plain")
    assert (await _instrument(client, "ELSSFND"))["lock_in_suggestion"] is None


# ------------------------------------------------------------ the what-ifs


@pytest.mark.asyncio
async def test_lots_show_each_purchases_own_lock(client: AsyncClient):
    ctx = await _seed_elss(client, "elss-lots")
    await _set_lock_in(client, "ELSSFND", 36)

    res = await client.get(LOTS, params={"holding_id": ctx["holding_id"]})

    assert res.status_code == 200, res.text
    body = res.json()
    assert body["holding"]["lock_in_months"] == 36
    old, new = body["lots"]
    assert old["is_locked"] is False  # ~43 months old
    assert new["is_locked"] is True  # 100 days old
    assert new["locked_until"] is not None and old["locked_until"] < new["locked_until"]


@pytest.mark.asyncio
async def test_lots_without_a_lock_in_show_no_lock(client: AsyncClient):
    ctx = await _seed_elss(client, "elss-nolock")
    body = (await client.get(LOTS, params={"holding_id": ctx["holding_id"]})).json()
    assert all(lot["is_locked"] is False and lot["locked_until"] is None for lot in body["lots"])


@pytest.mark.asyncio
async def test_harvest_leaves_out_the_locked_lot(client: AsyncClient):
    ctx = await _seed_elss(client, "elss-harvest")
    before = (await client.get(HARVEST)).json()
    assert len(before["candidates"]) == 2  # both lots are at a loss

    await _set_lock_in(client, "ELSSFND", 36)
    after = (await client.get(HARVEST)).json()

    assert len(after["candidates"]) == 1
    assert ctx["holding_id"]
    assert Decimal(after["candidates"][0]["quantity"]) == 100  # the unlocked, older lot


@pytest.mark.asyncio
async def test_simulation_states_the_units_that_are_locked(client: AsyncClient):
    ctx = await _seed_elss(client, "elss-sim")
    await _set_lock_in(client, "ELSSFND", 36)

    res = await client.post(SIMULATE, json={"holding_id": ctx["holding_id"], "quantity": "120"})

    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "insufficient_quantity"
    assert Decimal(body["sale"]["quantity_consumed"]) == 100
    assert Decimal(body["sale"]["quantity_locked"]) == 50
    assert body["sale"]["locked_until"] is not None
    assert any("50 units locked until" in line for line in body["assumptions"])
