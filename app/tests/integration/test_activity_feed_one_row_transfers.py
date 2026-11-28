"""spec-113 §2.1: "All accounts" shows ONE row per transfer, with both sides' amounts.

With an account filter the feed is unchanged: that account's side only, under the same ids as before
(``transfer:<public_id>:outflow`` / ``:inflow``), so nothing keyed on those ids breaks.
"""

from __future__ import annotations

import uuid

import pytest
from httpx import AsyncClient

from app.tests.integration.test_finance import _register_and_login

FEED = "/v1/finance/activity-feed"


async def _account(client: AsyncClient, name: str, account_type: str, currency: str) -> dict:
    res = await client.post(
        "/v1/finance/accounts",
        json={"name": name, "account_type": account_type, "default_currency_code": currency},
    )
    assert res.status_code == 201, res.text
    return res.json()


async def _transfer(
    client: AsyncClient,
    source: dict,
    target: dict,
    *,
    gross: str,
    net: str,
    from_ccy: str = "INR",
    to_ccy: str = "INR",
    fx_rate: str | None = None,
    platform_fee: str = "0",
    occurred_at: str = "2026-07-02T10:00:00Z",
) -> dict:
    body = {
        "from_account_id": source["public_id"],
        "to_account_id": target["public_id"],
        "from_currency_code": from_ccy,
        "to_currency_code": to_ccy,
        "gross_amount": gross,
        "net_amount_received": net,
        "platform_fee_amount": platform_fee,
        "occurred_at": occurred_at,
    }
    if fx_rate is not None:
        body["fx_rate_used"] = fx_rate
    res = await client.post("/v1/finance/transfers", json=body)
    assert res.status_code == 201, res.text
    return res.json()


async def _feed(client: AsyncClient, **params) -> dict:
    res = await client.get(FEED, params=params)
    assert res.status_code == 200, res.text
    return res.json()


@pytest.fixture
async def accounts(client: AsyncClient) -> dict:
    await _register_and_login(
        client,
        email="one-row-transfer@example.com",
        username="one-row-transfer",
        password="TestPass123!",
    )
    return {
        "wallet": await _account(client, "Wallet", "wallet", "INR"),
        "brokerage": await _account(client, "Brokerage", "brokerage", "INR"),
        "usd": await _account(client, "US Broker", "brokerage", "USD"),
        "other": await _account(client, "Savings", "bank", "INR"),
    }


@pytest.mark.asyncio
async def test_all_accounts_feed_has_one_row_per_transfer_with_both_amounts(
    client: AsyncClient, accounts: dict
):
    transfer = await _transfer(
        client, accounts["wallet"], accounts["brokerage"], gross="5000.00", net="5000.00"
    )

    data = await _feed(client, event_types="transfer")

    assert data["total"] == 1
    [item] = data["items"]
    assert item["id"] == str(uuid.uuid5(uuid.NAMESPACE_OID, f"transfer:{transfer['public_id']}"))
    assert item["event_type"] == "transfer"
    assert item["description"] == "Wallet → Brokerage"
    assert item["amount"] == "-5000.00"  # the outgoing side, negative, in the from-currency
    assert item["currency"] == "INR"
    assert item["amount_in"] == "+5000.00"
    assert item["currency_in"] == "INR"
    assert item["account_id"] == accounts["wallet"]["public_id"]
    assert item["account_name"] == "Wallet"
    assert item["counterpart_account_id"] == accounts["brokerage"]["public_id"]
    assert item["counterpart_account_name"] == "Brokerage"
    assert item["source_ref"] == transfer["public_id"]


@pytest.mark.asyncio
async def test_each_transfer_is_one_row_in_the_total_and_in_pages(
    client: AsyncClient, accounts: dict
):
    await _transfer(
        client,
        accounts["wallet"],
        accounts["brokerage"],
        gross="100.00",
        net="100.00",
        occurred_at="2026-07-01T10:00:00Z",
    )
    await _transfer(
        client,
        accounts["brokerage"],
        accounts["wallet"],
        gross="40.00",
        net="40.00",
        occurred_at="2026-07-02T10:00:00Z",
    )
    await _transfer(
        client,
        accounts["wallet"],
        accounts["other"],
        gross="60.00",
        net="60.00",
        occurred_at="2026-07-03T10:00:00Z",
    )

    everything = await _feed(client)
    assert everything["total"] == 3
    assert [i["description"] for i in everything["items"]] == [
        "Wallet → Savings",
        "Brokerage → Wallet",
        "Wallet → Brokerage",
    ]

    page = await _feed(client, limit=2, offset=2)
    assert page["total"] == 3
    assert [i["description"] for i in page["items"]] == ["Wallet → Brokerage"]


@pytest.mark.asyncio
async def test_a_fee_makes_the_received_amount_differ_in_the_same_currency(
    client: AsyncClient, accounts: dict
):
    await _transfer(
        client,
        accounts["wallet"],
        accounts["brokerage"],
        gross="5000.00",
        net="4990.00",
        platform_fee="10.00",
    )

    [item] = (await _feed(client, event_types="transfer"))["items"]

    assert item["amount"] == "-5000.00"
    assert item["amount_in"] == "+4990.00"
    assert item["currency_in"] == "INR"


@pytest.mark.asyncio
async def test_fx_transfer_sets_amount_in_and_currency_in(client: AsyncClient, accounts: dict):
    # 100 USD leave the US account and 9,500 INR arrive in the wallet (95 INR per USD).
    await _transfer(
        client,
        accounts["usd"],
        accounts["wallet"],
        gross="100.00",
        net="9500.00",
        from_ccy="USD",
        to_ccy="INR",
        fx_rate="95.0000000000",
    )

    [item] = (await _feed(client, event_types="transfer"))["items"]

    assert item["description"] == "US Broker → Wallet"
    assert item["amount"] == "-100.00"
    assert item["currency"] == "USD"
    assert item["amount_in"] == "+9500.00"
    assert item["currency_in"] == "INR"
    assert item["fx_rate"] is not None
    assert item["fx_display"] == "95.0000 INR/USD"


@pytest.mark.asyncio
async def test_account_filter_is_unchanged_one_side_with_the_legacy_ids(
    client: AsyncClient, accounts: dict
):
    transfer = await _transfer(
        client,
        accounts["wallet"],
        accounts["brokerage"],
        gross="5000.00",
        net="4990.00",
        platform_fee="10.00",
    )
    pid = transfer["public_id"]

    [out] = (await _feed(client, account_id=accounts["wallet"]["public_id"]))["items"]
    assert out["id"] == str(uuid.uuid5(uuid.NAMESPACE_OID, f"transfer:{pid}:outflow"))
    assert out["description"] == "Transfer to Brokerage"
    assert out["amount"] == "-5000.00"
    assert out["account_name"] == "Wallet"
    assert out["counterpart_account_name"] == "Brokerage"
    assert out["amount_in"] is None and out["currency_in"] is None

    [inn] = (await _feed(client, account_id=accounts["brokerage"]["public_id"]))["items"]
    assert inn["id"] == str(uuid.uuid5(uuid.NAMESPACE_OID, f"transfer:{pid}:inflow"))
    assert inn["description"] == "Transfer from Wallet"
    assert inn["amount"] == "+4990.00"
    assert inn["account_name"] == "Brokerage"
    assert inn["amount_in"] is None and inn["currency_in"] is None

    assert (await _feed(client, account_id=accounts["other"]["public_id"]))["total"] == 0


@pytest.mark.asyncio
async def test_non_transfer_rows_carry_no_amount_in(client: AsyncClient, accounts: dict):
    categories = (await client.get("/v1/spending/categories")).json()["items"]
    res = await client.post(
        "/v1/spending/transactions",
        json={
            "category_id": categories[0]["public_id"],
            "account_id": accounts["wallet"]["public_id"],
            "amount": "250.00",
            "type": "expense",
            "occurred_at": "2026-07-01T12:00:00Z",
            "description": "Lunch",
        },
    )
    assert res.status_code == 201, res.text

    [item] = (await _feed(client, event_types="spend"))["items"]

    assert item["amount_in"] is None
    assert item["currency_in"] is None
