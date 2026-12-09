"""spec-114 T3: REST for the what-if tools (lots, simulate-sale, harvest-candidates).

They are thin routers over ``TaxWhatIfService``, so every response must equal the MCP tool's, and
every validation failure must carry the same machine code and message.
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
    _as,
    _counts,
    _fy_start_utc,
    _holding_ids,
    _local_today,
    _order,
    _register,
    _seed_fx,
    _set_price,
    tools,  # noqa: F401  (pytest fixture)
)

LOTS = "/v1/investing/tax/lots"
SIMULATE = "/v1/investing/tax/simulate-sale"
HARVEST = "/v1/investing/tax/harvest-candidates"


async def _seed_holding(client: AsyncClient, suffix: str) -> dict:
    """INFY in an Indian broker: 100 long-term units and 50 short-term, priced at 900."""
    ctx = await _register(client, suffix)
    account = await _account(client, "in-broker", "INR", market_scope="india")
    await _order(client, account, "buy", "INFY", "100", "1000", NOW - timedelta(days=800), "INR")
    await _order(client, account, "buy", "INFY", "50", "1000", NOW - timedelta(days=100), "INR")
    await _set_price(ctx["workspace_id"], "INFY", "900")
    ctx["holding_id"] = (await _holding_ids(ctx["workspace_id"]))[("INFY", "in-broker")]
    ctx["account"] = account
    return ctx


# ----------------------------------------------------------------------- auth


@pytest.mark.asyncio
async def test_all_three_endpoints_require_auth(client: AsyncClient):
    assert (await client.get(LOTS, params={"holding_id": "x"})).status_code == 401
    assert (
        await client.post(SIMULATE, json={"holding_id": "x", "quantity": "1"})
    ).status_code == 401
    assert (await client.get(HARVEST)).status_code == 401


# ----------------------------------------------------------------------- lots


@pytest.mark.asyncio
async def test_lots_equals_the_mcp_listing(client: AsyncClient, tools, monkeypatch):  # noqa: F811
    ctx = await _seed_holding(client, "rest-lots")
    _as(monkeypatch, ctx["user_id"])

    rest = await client.get(LOTS, params={"holding_id": ctx["holding_id"]})
    mcp = await tools["list_tax_lots"](workspace_id=ctx["workspace_id"], holding=ctx["holding_id"])

    assert rest.status_code == 200, rest.text
    assert rest.json() == mcp
    assert rest.json()["lot_count"] == 2
    paged = await client.get(
        LOTS, params={"holding_id": ctx["holding_id"], "limit": 1, "offset": 1}
    )
    assert len(paged.json()["lots"]) == 1 and paged.json()["has_more"] is False


@pytest.mark.asyncio
async def test_lots_accepts_a_symbol_and_an_account(client: AsyncClient):
    ctx = await _seed_holding(client, "rest-lots-symbol")
    res = await client.get(LOTS, params={"holding_id": "infy", "account_id": ctx["account"]})
    assert res.status_code == 200, res.text
    assert res.json()["lot_count"] == 2


@pytest.mark.asyncio
async def test_lots_errors_mirror_the_mcp_codes(client: AsyncClient):
    ctx = await _seed_holding(client, "rest-lots-err")

    missing = await client.get(LOTS, params={"holding_id": "00000000-0000-0000-0000-000000000000"})
    assert missing.status_code == 404
    assert missing.json()["code"] == "holding_not_found"

    unknown = await client.get(LOTS, params={"holding_id": "NOSUCH"})
    assert unknown.status_code == 404 and unknown.json()["code"] == "holding_not_found"

    bad_account = await client.get(
        LOTS, params={"holding_id": ctx["holding_id"], "account_id": "nope"}
    )
    assert bad_account.status_code == 422 and bad_account.json()["code"] == "invalid_account"

    for params in ({"limit": 0}, {"limit": 501}, {"offset": -1}):
        bad = await client.get(LOTS, params={"holding_id": ctx["holding_id"], **params})
        assert bad.status_code == 422 and bad.json()["code"] == "invalid_page", params

    assert (await client.get(LOTS)).status_code == 422  # holding_id is required


@pytest.mark.asyncio
async def test_another_workspaces_holding_is_not_found(client: AsyncClient):
    ctx = await _seed_holding(client, "rest-iso-a")
    client.cookies.clear()
    await _register(client, "rest-iso-b")

    for call in (
        client.get(LOTS, params={"holding_id": ctx["holding_id"]}),
        client.post(SIMULATE, json={"holding_id": ctx["holding_id"], "quantity": "1"}),
    ):
        res = await call
        assert res.status_code == 404 and res.json()["code"] == "holding_not_found"


@pytest.mark.asyncio
async def test_a_symbol_in_two_accounts_is_ambiguous_with_candidates(client: AsyncClient):
    ctx = await _seed_holding(client, "rest-ambig")
    second = await _account(client, "in-broker-2", "INR", market_scope="india")
    await _order(client, second, "buy", "INFY", "10", "1000", NOW - timedelta(days=800), "INR")

    res = await client.get(LOTS, params={"holding_id": "INFY"})

    assert res.status_code == 409
    body = res.json()
    assert body["code"] == "ambiguous_holding"
    assert {c["account_name"] for c in body["candidates"]} == {"in-broker", "in-broker-2"}
    assert ctx["holding_id"] in {c["holding_id"] for c in body["candidates"]}


# ------------------------------------------------------------------ simulate


@pytest.mark.asyncio
async def test_simulate_sale_equals_the_mcp_tool(client: AsyncClient, tools, monkeypatch):  # noqa: F811
    ctx = await _seed_holding(client, "rest-sim")
    _as(monkeypatch, ctx["user_id"])
    when = _local_today().isoformat()
    before = await _counts()

    rest = await client.post(
        SIMULATE,
        json={
            "holding_id": ctx["holding_id"],
            "quantity": "120",
            "sale_date": when,
            "price": "950",
            "sell_fees": "10",
        },
    )
    mcp = await tools["simulate_sale"](
        workspace_id=ctx["workspace_id"],
        holding=ctx["holding_id"],
        qty="120",
        date=when,
        price="950",
        sell_fees="10",
    )

    assert rest.status_code == 200, rest.text
    assert rest.json() == mcp
    assert rest.json()["status"] == "success"
    assert await _counts() == before  # read-only


@pytest.mark.asyncio
async def test_simulate_sale_defaults_to_today_and_the_latest_stored_price(client: AsyncClient):
    ctx = await _seed_holding(client, "rest-sim-default")

    res = await client.post(SIMULATE, json={"holding_id": ctx["holding_id"], "quantity": "10"})

    assert res.status_code == 200, res.text
    sale = res.json()["sale"]
    assert sale["date"] == _local_today().isoformat()
    assert Decimal(sale["price_per_unit"]) == Decimal("900")


@pytest.mark.asyncio
async def test_simulate_sale_without_a_price_when_none_is_stored(client: AsyncClient):
    ctx = await _register(client, "rest-sim-noprice")
    account = await _account(client, "in-broker", "INR", market_scope="india")
    await _order(client, account, "buy", "TCS", "10", "100", NOW - timedelta(days=800), "INR")
    holding_id = (await _holding_ids(ctx["workspace_id"]))[("TCS", "in-broker")]

    res = await client.post(SIMULATE, json={"holding_id": holding_id, "quantity": "5"})

    assert res.status_code == 422
    assert res.json()["code"] == "price_required"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"quantity": "abc"}, "invalid_number"),
        ({"quantity": "0"}, "invalid_number"),
        ({"price": "-1"}, "invalid_number"),
        ({"sell_fees": "NaN"}, "invalid_number"),
        ({"sale_date": "tomorrow"}, "invalid_date"),
        ({"sale_date": "1999-01-01"}, "invalid_date"),
    ],
)
async def test_simulate_sale_validation_mirrors_the_mcp_errors(
    client: AsyncClient,
    tools,  # noqa: F811
    monkeypatch,
    overrides,
    code,
):
    ctx = await _seed_holding(client, f"rest-sim-bad-{code}-{abs(hash(str(overrides))) % 9999}")
    _as(monkeypatch, ctx["user_id"])
    body = {
        "holding_id": ctx["holding_id"],
        "quantity": "10",
        "sale_date": _local_today().isoformat(),
        "price": "950",
        "sell_fees": "0",
        **overrides,
    }

    rest = await client.post(SIMULATE, json=body)
    mcp = await tools["simulate_sale"](
        workspace_id=ctx["workspace_id"],
        holding=body["holding_id"],
        qty=body["quantity"],
        date=body["sale_date"],
        price=body["price"],
        sell_fees=body["sell_fees"],
    )

    assert mcp["status"] == "error" and mcp["code"] == code
    assert rest.status_code == 422, rest.text
    assert rest.json()["code"] == code
    assert rest.json()["detail"] == mcp["message"]


# ------------------------------------------------------------------- harvest


@pytest.mark.asyncio
async def test_harvest_equals_the_mcp_tool_and_validates_its_inputs(
    client: AsyncClient,
    tools,  # noqa: F811
    monkeypatch,
):
    ctx = await _seed_holding(client, "rest-harvest")
    _as(monkeypatch, ctx["user_id"])
    before = await _counts()

    rest = await client.get(HARVEST, params={"limit": 10})
    mcp = await tools["harvest_candidates"](workspace_id=ctx["workspace_id"], limit=10)

    assert rest.status_code == 200, rest.text
    assert rest.json() == mcp
    assert rest.json()["candidate_count"] == 2
    assert (await client.get(HARVEST)).json()["returned"] == 2  # default limit
    assert (await client.get(HARVEST, params={"limit": 1})).json()["returned"] == 1
    assert await _counts() == before

    for params in ({"limit": 0}, {"limit": 201}):
        bad = await client.get(HARVEST, params=params)
        assert bad.status_code == 422 and bad.json()["code"] == "invalid_page", params
    for value in ("abc", "150", "-1"):
        bad = await client.get(HARVEST, params={"stcg_rate_percent": value})
        assert bad.status_code == 422 and bad.json()["code"] == "invalid_number", value


@pytest.mark.asyncio
async def test_harvest_is_valued_by_the_engine_not_a_flat_rate(client: AsyncClient):
    """A realised foreign short-term gain makes each foreign short-term loss lot worth something."""
    ctx = await _register(client, "rest-harvest-engine")
    patch_profile = await client.patch(
        "/v1/investing/tax/profile",
        json={"other_income": "3000000", "tax_regime": "new", "surcharge_override_pct": "0"},
    )
    assert patch_profile.status_code == 200, patch_profile.text
    await _seed_fx()
    us = await _account(client, "us-broker", "USD", market_scope="foreign")
    sold_at = max(NOW - timedelta(days=10), _fy_start_utc(NOW))
    bought_at = sold_at - timedelta(days=100)
    # Realised: +$300 short-term gain (28,500 INR at 95).
    await _order(client, us, "buy", "AAPL", "10", "100", bought_at, "USD")
    await _order(client, us, "sell", "AAPL", "10", "130", sold_at, "USD")
    # Open short-term loss lots, each $100 down (9,500 INR): three MSFT lots and one NVDA lot.
    for symbol, lots in (("MSFT", 3), ("NVDA", 1)):
        for lot_index in range(lots):
            await _order(
                client, us, "buy", symbol, "10", "100", bought_at + timedelta(days=lot_index), "USD"
            )
        await _set_price(ctx["workspace_id"], symbol, "90")

    calls = 0
    real_replay = tax_engine.replay_fifo_lots

    def counting(*args, **kwargs):
        nonlocal calls
        calls += 1
        return real_replay(*args, **kwargs)

    with patch.object(tax_engine, "replay_fifo_lots", counting):
        res = await client.get(HARVEST)

    assert res.status_code == 200, res.text
    body = res.json()
    assert body["candidate_count"] == 4
    expected_by_key = {
        ("MSFT", Decimal("30")): (Decimal("8892.00"), Decimal("93.60")),
        ("MSFT", Decimal("20")): (Decimal("5928.00"), Decimal("62.40")),
        ("MSFT", Decimal("10")): (Decimal("2964.00"), Decimal("31.20")),
        ("NVDA", Decimal("10")): (Decimal("2964.00"), Decimal("31.20")),
    }
    seen_keys = set()
    for candidate in body["candidates"]:
        key = (candidate["symbol"], Decimal(candidate["quantity"]))
        seen_keys.add(key)
        expected_inr, expected_native = expected_by_key[key]
        assert Decimal(candidate["saves_now_inr"]) == expected_inr
        assert Decimal(candidate["tax_saved_inr"]) == expected_inr
        assert Decimal(candidate["adds_to_carry_forward_inr"]) == 0
        assert Decimal(candidate["tax_saved_native"]) == expected_native
    assert seen_keys == set(expected_by_key)
    # One pass of the computation get_tax_summary uses: a replay per symbol (AAPL, MSFT, NVDA),
    # never one per candidate (4 here). The single-symbol case below pins "once per request".
    assert calls == 3 < body["candidate_count"]
    assert any(
        "engine" in line.lower() or "set off" in line.lower() for line in body["assumptions"]
    )


@pytest.mark.asyncio
async def test_harvest_replays_orders_once_per_request_however_many_lots(client: AsyncClient):
    """spec-114 §8: one symbol, many candidate lots, exactly one FIFO replay (1 GB prod VM)."""
    ctx = await _register(client, "rest-harvest-once")
    await _seed_fx()
    us = await _account(client, "us-broker", "USD", market_scope="foreign")
    sold_at = max(NOW - timedelta(days=10), _fy_start_utc(NOW))
    bought_at = sold_at - timedelta(days=100)
    # One symbol: the first lot is sold at a gain, the next five stay open below cost.
    await _order(client, us, "buy", "AAPL", "10", "100", bought_at, "USD")
    await _order(client, us, "sell", "AAPL", "10", "130", sold_at, "USD")
    for lot_index in range(5):
        await _order(
            client, us, "buy", "AAPL", "10", "100", bought_at + timedelta(days=lot_index), "USD"
        )
    await _set_price(ctx["workspace_id"], "AAPL", "90")

    calls = 0
    real_replay = tax_engine.replay_fifo_lots

    def counting(*args, **kwargs):
        nonlocal calls
        calls += 1
        return real_replay(*args, **kwargs)

    with patch.object(tax_engine, "replay_fifo_lots", counting):
        res = await client.get(HARVEST)

    assert res.status_code == 200, res.text
    assert res.json()["candidate_count"] == 5
    assert calls == 1
