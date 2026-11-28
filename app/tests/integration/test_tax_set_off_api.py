"""spec-114 T1: the tax summary exposes the set-off, on REST and MCP alike.

Scenario (profile other income 30 lakh, new regime, so the slab is 30%): a US holding sold for a
short-term gain of $300 (x 95 = 28,500 INR) and an Indian holding sold at a short-term loss of
3,000 INR. The loss goes against the highest-taxed gain, the foreign short-term one:
(28,500 - 3,000) x 0.30 x 1.04 = 7,956.00 (it was 28,500 x 0.312 = 8,892.00).
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from httpx import AsyncClient

from app.tests.integration.test_tax_whatif_tools import (
    NOW,
    _account,
    _as,
    _fy_start_utc,
    _order,
    _register,
    _seed_fx,
    tools,  # noqa: F401  (pytest fixture)
)


async def _seed_scenario(client: AsyncClient, suffix: str) -> dict:
    ctx = await _register(client, suffix)
    patch = await client.patch(
        "/v1/investing/tax/profile", json={"other_income": "3000000", "tax_regime": "new"}
    )
    assert patch.status_code == 200, patch.text
    await _seed_fx()
    us = await _account(client, "us-broker", "USD", market_scope="foreign")
    india = await _account(client, "in-broker", "INR", market_scope="india")
    sold_at = max(NOW - timedelta(days=10), _fy_start_utc(NOW))
    bought_at = sold_at - timedelta(days=100)
    await _order(client, us, "buy", "AAPL", "10", "100", bought_at, "USD")
    await _order(client, us, "sell", "AAPL", "10", "130", sold_at, "USD")
    await _order(client, india, "buy", "INFY", "10", "1000", bought_at, "INR")
    await _order(client, india, "sell", "INFY", "10", "700", sold_at, "INR")
    return ctx


@pytest.mark.asyncio
async def test_rest_summary_shows_the_set_off(client: AsyncClient):
    await _seed_scenario(client, "setoff-rest")

    res = await client.get("/v1/investing/tax/summary")

    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "success"
    foreign = body["buckets"]["foreign:short_term"]
    indian = body["buckets"]["indian:short_term"]
    assert Decimal(foreign["gain_inr"]) == Decimal("28500.00")
    assert Decimal(foreign["set_off_inr"]) == Decimal("3000.00")
    assert Decimal(foreign["taxable_inr"]) == Decimal("25500.00")
    assert Decimal(foreign["carry_forward_set_off_inr"]) == 0
    assert Decimal(foreign["tax"]) == Decimal("7956.00")
    assert Decimal(indian["gain_inr"]) == Decimal("-3000.00")
    assert Decimal(indian["taxable_inr"]) == 0
    assert Decimal(indian["tax"]) == 0
    assert Decimal(body["total_tax_inr"]) == Decimal("7956.00")
    # total_gain_inr keeps its meaning: net of all buckets.
    assert Decimal(body["total_gain_inr"]) == Decimal("25500.00")
    assert {k: Decimal(v) for k, v in body["unabsorbed_loss"].items()} == {
        "short_term": Decimal("0"),
        "long_term": Decimal("0"),
    }
    (step,) = body["set_off_steps"]
    assert step["loss_from"] == "indian:short_term"
    assert step["applied_to"] == "foreign:short_term"
    assert Decimal(step["amount_inr"]) == Decimal("3000.00")
    assert Decimal(step["rate_pct"]) == Decimal("0.30")
    assert body["carry_forward"] == {"used": [], "remaining": [], "expired": []}
    assert any("highest-taxed" in line for line in body["assumptions"])
    assert not any("No prior-year losses applied" in line for line in body["assumptions"])


@pytest.mark.asyncio
async def test_mcp_summary_matches_rest(client: AsyncClient, tools, monkeypatch):  # noqa: F811
    ctx = await _seed_scenario(client, "setoff-mcp")
    _as(monkeypatch, ctx["user_id"])

    rest = (await client.get("/v1/investing/tax/summary")).json()
    mcp = await tools["get_tax_summary"](workspace_id=ctx["workspace_id"])

    assert mcp["status"] == "success"
    assert mcp["total_tax_inr"] == rest["total_tax_inr"]
    for key in ("unabsorbed_loss", "set_off_steps", "carry_forward"):
        assert mcp[key] == rest[key], key
    for bucket, rest_bucket in rest["buckets"].items():
        for field in ("set_off_inr", "carry_forward_set_off_inr", "taxable_inr", "tax"):
            assert mcp["buckets"][bucket][field] == rest_bucket[field], (bucket, field)
