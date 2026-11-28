"""spec-114 T2: carry-forward over REST and MCP, and its effect on the tax summary.

Scenario from test_tax_set_off_api: a 28,500 INR foreign short-term gain and a 3,000 INR Indian
short-term loss, slab 30%. A brought-forward short-term loss of 10,000 then leaves
(28,500 - 3,000 - 10,000) x 0.30 x 1.04 = 4,836.00 of tax.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.core.database import postgres
from app.finance.models import TaxLossCarryForward
from app.investing.tax.fy import current_fy_label
from app.tests.integration.test_tax_set_off_api import _seed_scenario
from app.tests.integration.test_tax_whatif_tools import _as, _register, tools  # noqa: F401

URL = "/v1/investing/tax/carry-forward"
FY = "2026-27"


def _body(**overrides) -> dict:
    body = {
        "applies_to_fy": FY,
        "arising_fy": "2025-26",
        "term": "short_term",
        "amount_inr": "10000.00",
        "note": "ITR AY 2026-27 Schedule CFL",
    }
    body.update(overrides)
    return body


# --------------------------------------------------------------------------- REST


@pytest.mark.asyncio
async def test_rest_crud_round_trip(client: AsyncClient):
    await _register(client, "cf-crud")

    created = await client.post(URL, json=_body())
    assert created.status_code == 201, created.text
    row = created.json()
    assert row["applies_to_fy"] == FY and row["arising_fy"] == "2025-26"
    assert row["term"] == "short_term" and Decimal(row["amount_inr"]) == Decimal("10000")
    assert row["note"] == "ITR AY 2026-27 Schedule CFL"
    pid = row["public_id"]

    listed = (await client.get(URL, params={"fy": FY})).json()
    assert [r["public_id"] for r in listed] == [pid]
    assert (await client.get(URL, params={"fy": "2027-28"})).json() == []

    patched = await client.patch(f"{URL}/{pid}", json={"amount_inr": "12500.50", "note": "edited"})
    assert patched.status_code == 200, patched.text
    assert Decimal(patched.json()["amount_inr"]) == Decimal("12500.50")
    assert patched.json()["note"] == "edited"

    assert (await client.delete(f"{URL}/{pid}")).status_code == 204
    assert (await client.get(URL, params={"fy": FY})).json() == []
    assert (await client.delete(f"{URL}/{pid}")).status_code == 404


@pytest.mark.asyncio
async def test_rest_list_defaults_to_the_current_fy(client: AsyncClient):
    await _register(client, "cf-default")
    current = current_fy_label()
    start = int(current[:4])
    await client.post(
        URL, json=_body(applies_to_fy=current, arising_fy=f"{start - 1}-{str(start)[2:]}")
    )
    listed = (await client.get(URL)).json()
    assert [r["applies_to_fy"] for r in listed] == [current]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides",
    [
        {"arising_fy": FY},
        {"arising_fy": "2027-28"},
        {"arising_fy": "2025-27"},
        {"applies_to_fy": "next year"},
        {"term": "medium_term"},
        {"amount_inr": "0"},
        {"amount_inr": "-1"},
        {"amount_inr": "abc"},
        {"amount_inr": "NaN"},
        {"amount_inr": "99999999999999999"},
    ],
)
async def test_rest_rejects_invalid_rows(client: AsyncClient, overrides):
    await _register(client, "cf-bad")
    res = await client.post(URL, json=_body(**overrides))
    assert res.status_code == 422, res.text


@pytest.mark.asyncio
async def test_rest_duplicate_key_is_a_conflict_and_patch_cannot_collide(client: AsyncClient):
    await _register(client, "cf-dup")
    first = (await client.post(URL, json=_body())).json()
    assert (await client.post(URL, json=_body())).status_code == 409
    second = (await client.post(URL, json=_body(arising_fy="2024-25"))).json()
    collide = await client.patch(f"{URL}/{second['public_id']}", json={"arising_fy": "2025-26"})
    assert collide.status_code == 409
    assert first["public_id"] != second["public_id"]


@pytest.mark.asyncio
async def test_rest_patch_revalidates_the_whole_row(client: AsyncClient):
    await _register(client, "cf-patch")
    row = (await client.post(URL, json=_body())).json()
    bad = await client.patch(f"{URL}/{row['public_id']}", json={"arising_fy": "2026-27"})
    assert bad.status_code == 422
    assert (await client.patch(f"{URL}/{row['public_id']}", json={})).status_code == 422


@pytest.mark.asyncio
async def test_rest_is_workspace_scoped(client: AsyncClient):
    await _register(client, "cf-iso-a")
    mine = (await client.post(URL, json=_body())).json()
    client.cookies.clear()
    await _register(client, "cf-iso-b")

    assert (await client.get(URL, params={"fy": FY})).json() == []
    assert (await client.patch(f"{URL}/{mine['public_id']}", json={"note": "x"})).status_code == 404
    assert (await client.delete(f"{URL}/{mine['public_id']}")).status_code == 404


@pytest.mark.asyncio
async def test_rest_requires_auth(client: AsyncClient):
    assert (await client.get(URL)).status_code == 401
    assert (await client.post(URL, json=_body())).status_code == 401


# ------------------------------------------------------------------ the summary


@pytest.mark.asyncio
async def test_summary_applies_the_recorded_rows_for_that_fy_only(client: AsyncClient):
    await _seed_scenario(client, "cf-summary")
    base = (await client.get("/v1/investing/tax/summary")).json()
    assert Decimal(base["total_tax_inr"]) == Decimal("7956.00")

    await client.post(URL, json=_body(amount_inr="10000"))
    await client.post(URL, json=_body(applies_to_fy="2027-28", amount_inr="999999"))  # other FY

    body = (await client.get("/v1/investing/tax/summary", params={"fy": FY})).json()
    foreign = body["buckets"]["foreign:short_term"]
    assert Decimal(foreign["carry_forward_set_off_inr"]) == Decimal("10000")
    assert Decimal(foreign["taxable_inr"]) == Decimal("15500")
    assert Decimal(foreign["tax"]) == Decimal("4836.00")
    assert Decimal(body["total_tax_inr"]) == Decimal("4836.00")
    (used,) = body["carry_forward"]["used"]
    assert used["arising_fy"] == "2025-26" and Decimal(used["used_inr"]) == Decimal("10000")
    assert body["carry_forward"]["remaining"] == [] and body["carry_forward"]["expired"] == []
    assert any("Brought-forward" in line and "2025-26" in line for line in body["assumptions"])


@pytest.mark.asyncio
async def test_summary_ignores_rows_when_apply_carry_forward_is_off(client: AsyncClient):
    await _seed_scenario(client, "cf-switch")
    await client.post(URL, json=_body(amount_inr="10000"))
    off = await client.patch("/v1/investing/tax/profile", json={"apply_carry_forward": False})
    assert off.status_code == 200, off.text

    body = (await client.get("/v1/investing/tax/summary", params={"fy": FY})).json()
    assert Decimal(body["total_tax_inr"]) == Decimal("7956.00")
    assert body["carry_forward"]["used"] == []
    (left,) = body["carry_forward"]["remaining"]
    assert Decimal(left["remaining_inr"]) == Decimal("10000")


@pytest.mark.asyncio
async def test_summary_lists_expired_rows_without_using_them(client: AsyncClient):
    await _seed_scenario(client, "cf-expired")
    await client.post(URL, json=_body(arising_fy="2017-18", amount_inr="50000"))

    body = (await client.get("/v1/investing/tax/summary", params={"fy": FY})).json()
    assert Decimal(body["total_tax_inr"]) == Decimal("7956.00")
    assert [r["arising_fy"] for r in body["carry_forward"]["expired"]] == ["2017-18"]
    assert body["carry_forward"]["used"] == []


# ------------------------------------------------------------------------- MCP


@pytest.mark.asyncio
async def test_mcp_set_is_an_idempotent_upsert_that_persists(
    client: AsyncClient,
    tools,  # noqa: F811
    monkeypatch,
):
    ctx = await _register(client, "cf-mcp")
    _as(monkeypatch, ctx["user_id"])
    ws = ctx["workspace_id"]
    args = {
        "workspace_id": ws,
        "applies_to_fy": FY,
        "arising_fy": "2025-26",
        "term": "short_term",
        "amount_inr": "10000",
    }

    first = await tools["set_tax_loss_carry_forward"](**args)  # only required arguments
    assert first["status"] == "success" and first["outcome"] == "created"
    again = await tools["set_tax_loss_carry_forward"](**args)
    assert again["outcome"] == "unchanged"
    changed = await tools["set_tax_loss_carry_forward"](**{
        **args,
        "amount_inr": "12000",
        "note": "n",
    })
    assert changed["outcome"] == "updated"
    assert changed["item"]["public_id"] == first["item"]["public_id"]

    # Read back through a fresh session: the returned payload proves nothing about a commit.
    async with postgres.async_session_maker() as session:
        rows = (
            (
                await session.execute(
                    select(TaxLossCarryForward).where(TaxLossCarryForward.workspace_id == ws)
                )
            )
            .scalars()
            .all()
        )
    assert len(rows) == 1 and rows[0].amount_inr == Decimal("12000.00") and rows[0].note == "n"

    listed = await tools["list_tax_loss_carry_forward"](workspace_id=ws, fy=FY)
    assert listed["status"] == "success" and listed["fy"] == FY
    assert [i["amount_inr"] for i in listed["items"]] == ["12000.00"]
    default_fy = await tools["list_tax_loss_carry_forward"](workspace_id=ws)  # required args only
    assert default_fy["status"] == "success"


@pytest.mark.asyncio
async def test_mcp_dry_run_predicts_and_writes_nothing(client: AsyncClient, tools, monkeypatch):  # noqa: F811
    ctx = await _register(client, "cf-mcp-dry")
    _as(monkeypatch, ctx["user_id"])
    ws = ctx["workspace_id"]
    args = {
        "workspace_id": ws,
        "applies_to_fy": FY,
        "arising_fy": "2025-26",
        "term": "long_term",
        "amount_inr": "5000",
    }

    preview = await tools["set_tax_loss_carry_forward"](**args, dry_run=True)
    assert preview["status"] == "dry_run" and preview["outcome"] == "would_create"
    assert (await tools["list_tax_loss_carry_forward"](workspace_id=ws, fy=FY))["items"] == []

    real = await tools["set_tax_loss_carry_forward"](**args)  # the dry run predicted this
    assert real["status"] == "success" and real["outcome"] == "created"

    again = await tools["set_tax_loss_carry_forward"](**args, dry_run=True)
    assert again["outcome"] == "unchanged"
    update = await tools["set_tax_loss_carry_forward"](
        **{**args, "amount_inr": "6000"}, dry_run=True
    )
    assert update["outcome"] == "would_update"
    items = (await tools["list_tax_loss_carry_forward"](workspace_id=ws, fy=FY))["items"]
    assert [i["amount_inr"] for i in items] == ["5000.00"]  # still the original


@pytest.mark.asyncio
async def test_mcp_invalid_input_matches_between_dry_run_and_real_run(
    client: AsyncClient,
    tools,  # noqa: F811
    monkeypatch,
):
    ctx = await _register(client, "cf-mcp-bad")
    _as(monkeypatch, ctx["user_id"])
    bad = {
        "workspace_id": ctx["workspace_id"],
        "applies_to_fy": FY,
        "arising_fy": FY,  # not before applies_to
        "term": "short_term",
        "amount_inr": "10",
    }
    preview = await tools["set_tax_loss_carry_forward"](**bad, dry_run=True)
    real = await tools["set_tax_loss_carry_forward"](**bad)
    assert preview["status"] == "dry_run" and preview["outcome"] == "invalid"
    assert real["status"] == "error" and real["code"] == "invalid"
    assert preview["message"] == real["message"]
