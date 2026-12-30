import uuid
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.core.database import postgres
from app.investing.models import Holding
from app.investing.repository import HoldingPriceRepository


async def _register_and_login(client: AsyncClient, suffix: str) -> dict:
    username = f"phase1_{suffix}"
    email = f"{username}@example.com"
    password = "Password123!"
    reg = await client.post(
        "/v1/auth/register", json={"email": email, "username": username, "password": password}
    )
    assert reg.status_code == 200
    login = await client.post("/v1/auth/login", data={"username": username, "password": password})
    assert login.status_code == 200
    return {"cookies": dict(login.cookies)}


@pytest.mark.asyncio
async def test_notifications_capture_summaries_and_analytics(client: AsyncClient):
    creds = await _register_and_login(client, uuid.uuid4().hex[:8])

    cats = (await client.get("/v1/spending/categories", cookies=creds["cookies"])).json()["items"]
    other = next(c for c in cats if c["name"] == "Other")

    account_res = await client.post(
        "/v1/finance/accounts",
        json={"name": "Wallet", "account_type": "wallet", "default_currency_code": "USD"},
        cookies=creds["cookies"],
    )
    assert account_res.status_code == 201, account_res.text
    account_id = account_res.json()["public_id"]

    rec = await client.post(
        "/v1/spending/recurring",
        json={
            "category_id": other["public_id"],
            "account_id": account_id,
            "amount": "20.00",
            "type": "expense",
            "description": "Subscription",
            "frequency": "monthly",
            "interval": 1,
            "anchor_date": datetime.now(UTC).date().isoformat(),
        },
        cookies=creds["cookies"],
    )
    assert rec.status_code == 201
    cap = await client.post(
        "/v1/todo/",
        json={
            "title": "buy milk tomorrow",
            "due_date": (datetime.now(UTC).date() + timedelta(days=1)).isoformat(),
        },
        cookies=creds["cookies"],
    )
    assert cap.status_code == 201

    notify = await client.get("/v1/notifications/unread-count", cookies=creds["cookies"])
    assert notify.status_code == 200

    weekly_list = await client.get("/v1/summaries/weekly", cookies=creds["cookies"])
    assert weekly_list.status_code == 200

    trend = await client.get(
        "/v1/spending/analytics/trends",
        params={
            "from": datetime.now(UTC).date().replace(day=1).isoformat(),
            "to": datetime.now(UTC).date().replace(day=1).isoformat(),
        },
        cookies=creds["cookies"],
    )
    assert trend.status_code == 200
    assert "months" in trend.json()


@pytest.mark.asyncio
async def test_investing_performance_summary_endpoint(client: AsyncClient):
    creds = await _register_and_login(client, uuid.uuid4().hex[:8])

    create_account = await client.post(
        "/v1/finance/accounts",
        json={"name": "brokerage", "account_type": "brokerage", "default_currency_code": "USD"},
        cookies=creds["cookies"],
    )
    assert create_account.status_code in (201, 409)
    account_id = create_account.json()["public_id"]

    await client.post(
        "/v1/investing/cash-balances",
        json={
            "account_id": account_id,
            "balance": "1200.00",
            "currency": "USD",
            "as_of": datetime.now(UTC).isoformat(),
        },
        cookies=creds["cookies"],
    )
    hold = await client.post(
        "/v1/investing/orders",
        json={
            "account_id": account_id,
            "order_type": "buy",
            "symbol": "AAPL",
            "quantity": "2.00000000",
            "price_per_unit": "100.00",
            "currency": "USD",
            "occurred_at": datetime.now(UTC).isoformat(),
        },
        cookies=creds["cookies"],
    )
    assert hold.status_code == 201
    holdings_list = await client.get("/v1/investing/holdings", cookies=creds["cookies"])
    hid = next(h["public_id"] for h in holdings_list.json()["items"] if h["symbol"] == "AAPL")

    async with postgres.async_session_maker() as session:
        holding = (
            await session.execute(select(Holding).where(Holding.public_id == uuid.UUID(hid)))
        ).scalar_one()
        await HoldingPriceRepository(session).upsert_price(
            workspace_id=holding.workspace_id,
            holding_id=holding.id,
            price_date=datetime.now(UTC).date(),
            unit_price="120.00",
            source="manual",
        )
        await session.commit()

    perf = await client.get("/v1/investing/performance/summary", cookies=creds["cookies"])
    assert perf.status_code == 200
    body = perf.json()
    assert "total_value" in body
    assert "total_gain_loss" in body
