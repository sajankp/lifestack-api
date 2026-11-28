"""spec-115 §4 acceptance: pacing, the weekly summary, the dashboard and the briefing give one
answer to "am I on budget?" for the same data."""

from datetime import UTC, datetime

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.auth.models import User
from app.core.database import postgres
from app.notifications.repository import NotificationRepository
from app.notifications.service import NotificationService
from app.platform.repository import WorkspaceRepository
from app.summaries.repository import WeeklySummaryRepository
from app.summaries.service import WeeklySummaryService


@pytest.mark.asyncio
async def test_one_budget_answer_across_pacing_summary_dashboard_and_briefing(
    client: AsyncClient,
):
    reg = await client.post(
        "/v1/auth/register",
        json={"email": "oneanswer@example.com", "username": "oneanswer", "password": "Passw0rd!x"},
    )
    assert reg.status_code == 200, reg.text
    login = await client.post(
        "/v1/auth/login", data={"username": "oneanswer", "password": "Passw0rd!x"}
    )
    assert login.status_code == 200, login.text
    cookies = dict(login.cookies)

    account = await client.post(
        "/v1/finance/accounts",
        json={"name": "Wallet", "account_type": "wallet", "default_currency_code": "USD"},
        cookies=cookies,
    )
    assert account.status_code == 201, account.text
    account_id = account.json()["public_id"]
    categories = (await client.get("/v1/spending/categories", cookies=cookies)).json()["items"]
    budgeted, unbudgeted = categories[0], categories[1]

    now = datetime.now(UTC)
    month_start = now.replace(day=1).date()
    budget = await client.post(
        "/v1/spending/budgets",
        json={
            "amount": 120.00,
            "category_id": budgeted["public_id"],
            "start_month": month_start.isoformat(),
        },
        cookies=cookies,
    )
    assert budget.status_code in (200, 201), budget.text
    # $108 of the $120 budget (90%), plus $692.05 in a category with no budget at all.
    for category, amount in ((budgeted, 108.00), (unbudgeted, 692.05)):
        tx = await client.post(
            "/v1/spending/transactions",
            json={
                "amount": amount,
                "category_id": category["public_id"],
                "account_id": account_id,
                "type": "expense",
                "occurred_at": now.isoformat(),
            },
            cookies=cookies,
        )
        assert tx.status_code in (200, 201), tx.text

    # 1. Pacing
    pacing = (await client.get("/v1/spending/analytics/pacing", cookies=cookies)).json()
    assert pacing["budget_consumed_pct"] == pytest.approx(90.0)
    assert pacing["total_budget"] == "120.00"
    assert pacing["covered_spend"] == "108.00"
    assert pacing["uncovered_spend"] == "692.05"
    assert pacing["breached_count"] == 0

    # 2. Weekly summary (month to date as of the range end; the range stays inside this month)
    async with postgres.async_session_maker() as session:
        user = (
            await session.execute(select(User).where(User.username == "oneanswer"))
        ).scalar_one()
        workspace_id = (await WorkspaceRepository(session).list_user_workspaces(user.id))[0].id
        service = WeeklySummaryService(
            WeeklySummaryRepository(session),
            session,
            NotificationService(NotificationRepository(session)),
        )
        sections = await service._compose_range(workspace_id, month_start, now.date())
    spending = sections["spending_summary"]
    assert spending["budget_utilization_pct"] == "90.0"
    assert spending["budgets_breached"] == 0
    assert spending["uncovered_expense"] == "692.05"

    # 3. Dashboard
    dashboard = (await client.get("/v1/dashboard/summary", cookies=cookies)).json()["spending"]
    assert dashboard["budgets_tracked"] == 1
    assert dashboard["uncovered_spend"] == "692.05"
    (spot,) = dashboard["budget_spotlight"]
    assert spot["category_name"] == budgeted["name"]
    assert spot["utilization_pct"] == pytest.approx(90.0)
    # ... and Today reads the same answer whole from the one dashboard call (spec-113 §3).
    month_budget = (await client.get("/v1/dashboard/summary", cookies=cookies)).json()[
        "month_budget"
    ]
    assert month_budget["used_pct"] == pytest.approx(90.0)
    assert month_budget["covered_limit"] == "120.00"
    assert month_budget["covered_spend"] == "108.00"
    assert month_budget["uncovered_spend"] == "692.05"
    assert month_budget["breached_count"] == 0

    # 4. Briefing: the same 90% crosses the 85% guardrail, as an actionable line
    briefing = (await client.get("/v1/dashboard/briefing", cookies=cookies)).json()
    (line,) = [item for item in briefing["lines"] if "budget at" in item["text"]]
    assert line["text"].startswith(f"{budgeted['name']} budget at 90%")
    assert line["actionable"] is True
    assert briefing["all_clear"] is False
