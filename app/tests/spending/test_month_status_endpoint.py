"""spec-113 step 5: GET /v1/spending/budgets/month-status (thin endpoint for Budget tab)."""

from datetime import date

import pytest


async def _register_and_login(client, email, username, password):
    register_res = await client.post(
        "/v1/auth/register", json={"email": email, "username": username, "password": password}
    )
    assert register_res.status_code == 200
    login_res = await client.post(
        "/v1/auth/login", data={"username": username, "password": password}
    )
    assert login_res.status_code == 200


async def _create_account(client):
    r = await client.post(
        "/v1/finance/accounts",
        json={"name": "Test bank", "account_type": "bank", "default_currency_code": "INR"},
    )
    assert r.status_code == 201, r.text
    return r.json()["public_id"]


async def _create_category(client, name: str, group_id: str | None = None):
    body = {"name": name}
    if group_id:
        body["category_group_id"] = group_id
    r = await client.post("/v1/spending/categories", json=body)
    assert r.status_code == 201, r.text
    return r.json()["public_id"]


async def _create_budget(
    client,
    amount: str,
    start_month: str,
    category_id: str | None = None,
    group_id: str | None = None,
):
    body = {"amount": amount, "start_month": start_month}
    if category_id:
        body["category_id"] = category_id
    if group_id:
        body["category_group_id"] = group_id
    r = await client.post("/v1/spending/budgets", json=body)
    assert r.status_code == 201, r.text
    return r.json()


async def _create_transaction(
    client, amount: str, category_id: str, account_id: str, type_: str = "expense", day: int = 5
):
    body = {
        "amount": amount,
        "category_id": category_id,
        "account_id": account_id,
        "type": type_,
        "occurred_at": f"2026-06-{day:02d}T12:00:00+00:00",
        "description": "Test",
    }
    r = await client.post("/v1/spending/transactions", json=body)
    assert r.status_code == 201, r.text


@pytest.mark.asyncio
async def test_month_status_endpoint_returns_status_without_overall(client, override_database_url):
    await _register_and_login(client, "mbs1@example.com", "mbs1", "TestPass123!")
    account_id = await _create_account(client)
    cat_id = await _create_category(client, "Groceries")
    await _create_budget(client, "120.00", "2026-06-01", category_id=cat_id)
    await _create_transaction(client, "50.00", cat_id, account_id)
    other_id = await _create_category(client, "Everything else")
    await _create_transaction(client, "80.00", other_id, account_id)

    r = await client.get("/v1/spending/budgets/month-status", params={"month": "2026-06"})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["month"] == "2026-06"
    assert data["overall"] is None
    assert data["covered_limit"] == "120.00"
    assert data["covered_spend"] == "50.00"
    assert data["uncovered_spend"] == "80.00"
    assert len(data["lines"]) == 1
    assert data["lines"][0]["category_name"] == "Groceries"


@pytest.mark.asyncio
async def test_month_status_endpoint_returns_overall_line_when_set(client, override_database_url):
    await _register_and_login(client, "mbs2@example.com", "mbs2", "TestPass123!")
    account_id = await _create_account(client)
    cat_id = await _create_category(client, "Groceries")
    await _create_budget(client, "100.00", "2026-06-01", category_id=cat_id)
    await _create_budget(client, "500.00", "2026-06-01")  # overall
    await _create_transaction(client, "40.00", cat_id, account_id)
    other_id = await _create_category(client, "Everything else")
    await _create_transaction(client, "200.00", other_id, account_id)

    r = await client.get("/v1/spending/budgets/month-status", params={"month": "2026-06"})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["overall"] is not None
    assert data["overall"]["kind"] == "overall"
    assert data["overall"]["limit"] == "500.00"
    assert data["overall"]["spent"] == "240.00"
    assert data["overall"]["status"] == "on_track"
    assert data["covered_limit"] == "100.00"


@pytest.mark.asyncio
async def test_month_status_endpoint_defaults_to_current_month(client, override_database_url):
    await _register_and_login(client, "mbs3@example.com", "mbs3", "TestPass123!")
    r = await client.get("/v1/spending/budgets/month-status")
    assert r.status_code == 200
    data = r.json()
    expected = date.today().replace(day=1).strftime("%Y-%m")
    assert data["month"] == expected
