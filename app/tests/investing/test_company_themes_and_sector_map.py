"""Company-level themes and workspace sector->theme fallback rules (spec-117).

Tests cover:
1. ``set_company_theme`` and ``set_company_sector`` addressing by ``company_id`` /
   ``company_public_id`` (including constituent-only and NULL-ticker companies),
   plus read-only dry-run resolution validation and global-company forking.
2. ``get_sector_theme_map`` / ``set_sector_theme_map`` MCP tools + HTTP routes,
   including sector canonicalisation and workspace isolation.
3. Look-through exposure analytics: ``by_company[].theme``, direct-only company theme,
   look-through constituent company theme, holding ``theme_tags`` precedence over
   ``company.theme``, ``sector_theme_map`` fallback -> ``not_itemised`` (never rescaled),
   and default ``by_theme`` backward compatibility vs ``include_company_themes=True``.
4. Company theme persistence across constituent snapshot refreshes and merges.
5. Alembic migration ``0080_company_theme_and_sector_theme_map`` round-trip.
"""

from __future__ import annotations

import asyncio
import uuid
from unittest.mock import AsyncMock

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from httpx import AsyncClient
from sqlalchemy import inspect, select, text

from alembic import command
from app.config import settings
from app.core.database import postgres
from app.investing.company_merge_service import CompanyMergeService
from app.investing.models import Company
from app.investing.repository import (
    CompanyRepository,
    InstrumentConstituentRepository,
    InstrumentRepository,
)
from app.mcp.server import create_mcp_server
from app.platform.models import Workspace
from app.tests.integration.test_investing import (
    _register_and_login,
    _submit_holding_price,
)
from app.tests.investing.test_sector_allocation import (
    _buy,
    _constituent,
    _create_instrument,
    _write_snapshot,
)


async def _register(client: AsyncClient, name: str) -> str:
    accounts = await _register_and_login(
        client, email=f"{name}@example.com", username=name, password="TestPass123!"
    )
    return accounts["brokerage"]


REVISION = "0080_company_themes"
PREVIOUS = "0079_instrument_lock_in"


@pytest.fixture(autouse=True)
def _no_network_price_lookup(monkeypatch):
    """Keep instruments/companies workspace-scoped (no live price lookup)."""

    async def _none(*args, **kwargs):
        return None

    monkeypatch.setattr("app.investing.service._fetch_stock_price", _none)


@pytest.fixture
async def tools(monkeypatch):
    monkeypatch.setattr(settings, "MCP_BASE_URL", "https://api.lifestack.test")
    server = create_mcp_server()
    tool_map = {t.name: t.fn for t in await server.list_tools()}
    monkeypatch.setattr("app.mcp.security.authorize_workspace", AsyncMock(return_value=1))
    return tool_map


async def _workspace_ids() -> list[int]:
    async with postgres.async_session_maker() as session:
        rows = (await session.execute(select(Workspace.id).order_by(Workspace.id))).all()
        return [r[0] for r in rows]


def test_migration_0080_has_single_head():
    script = ScriptDirectory.from_config(Config("alembic.ini"))
    assert len(script.get_heads()) == 1
    assert script.get_revision(REVISION).down_revision == PREVIOUS


@pytest.mark.asyncio
async def test_migration_0080_upgrade_downgrade_round_trip(race_engine, monkeypatch):
    url = race_engine.url.render_as_string(hide_password=False)
    monkeypatch.setattr(settings, "DATABASE_URL", url)
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", settings.sync_database_url)

    async def schema_state() -> tuple[bool, bool]:
        async with race_engine.connect() as conn:
            company_cols = await conn.run_sync(
                lambda c: {col["name"] for col in inspect(c).get_columns("investing_companies")}
            )
            tables = await conn.run_sync(lambda c: set(inspect(c).get_table_names()))
        return "theme" in company_cols, "investing_sector_theme_mappings" in tables

    assert await schema_state() == (True, True)

    await asyncio.to_thread(command.downgrade, config, PREVIOUS)
    assert await schema_state() == (False, False)

    await asyncio.to_thread(command.upgrade, config, REVISION)
    assert await schema_state() == (True, True)
    async with race_engine.connect() as conn:
        version = (await conn.execute(text("select version_num from alembic_version"))).scalar()
    assert version == REVISION


@pytest.mark.asyncio
async def test_set_company_theme_and_sector_by_company_id_including_null_ticker_and_global_fork(
    client: AsyncClient, tools
):
    """company_id / company_public_id addressing works on NULL-ticker constituents and global forks."""
    await _register(client, "theme_by_id")
    ws = (await _workspace_ids())[-1]

    # 1) Constituent-only company with NULL ticker created cleanly in DB inside this workspace
    async with postgres.async_session_maker() as session:
        global_co = Company(
            workspace_id=None,
            name="Global Chips Ltd",
            ticker="GCHIP",
            isin="US9999900001",
            sector="Information Technology",
        )
        null_ticker_co = Company(
            workspace_id=ws,
            name="Kioxia Holdings Corp.",
            ticker=None,
            sector="Information Technology",
        )
        session.add_all([global_co, null_ticker_co])
        await session.flush()
        global_id = str(global_co.public_id)
        null_ticker_id = str(null_ticker_co.public_id)
        await session.commit()

    # Dry-run catches non-existent ticker+exchange immediately instead of succeeding cleanly
    bad_dry = await tools["set_company_sector"](
        workspace_id=ws,
        rows=[{"ticker": "INFY", "exchange": "NSE", "sector": "Information Technology"}],
        confirmed=False,
    )
    assert bad_dry["status"] == "error"
    assert "NSE" in bad_dry["message"]

    # Dry-run resolves both company_id and company_public_id alias without mutating
    preview = await tools["set_company_theme"](
        workspace_id=ws,
        rows=[
            {"company_id": null_ticker_id, "theme": "  semis_ai  "},
            {"company_public_id": global_id, "theme": "it_hardware"},
        ],
        confirmed=False,
    )
    assert preview["status"] == "needs_confirmation"
    assert preview["rows"][0]["company_name"] == "Kioxia Holdings Corp."
    assert preview["rows"][1]["would_fork_from_global"] is True

    # Confirm write
    res = await tools["set_company_theme"](
        workspace_id=ws,
        rows=[
            {"company_id": null_ticker_id, "theme": "semis_ai"},
            {"company_public_id": global_id, "theme": "it_hardware"},
        ],
        confirmed=True,
    )
    assert res["status"] == "success", res
    assert len(res["updated"]) == 2
    assert res["updated"][0]["after"] == {"theme": "semis_ai"}
    assert res["updated"][1]["forked_from_global"] is True
    assert res["updated"][1]["after"] == {"theme": "it_hardware"}

    # Global company row itself remained untouched; workspace got its own fork
    async with postgres.async_session_maker() as session:
        refreshed_global = (
            await session.execute(select(Company).where(Company.public_id == uuid.UUID(global_id)))
        ).scalar_one()
        assert refreshed_global.theme is None

    # set_company_sector also accepts company_id
    sector_res = await tools["set_company_sector"](
        workspace_id=ws,
        rows=[
            {
                "company_id": null_ticker_id,
                "sector": "information  technology",
                "country_code": "jp",
            }
        ],
        confirmed=True,
    )
    assert sector_res["status"] == "success", sector_res
    assert sector_res["updated"][0]["after"]["country_code"] == "JP"

    # Clearing theme via blank string sets it back to None
    cleared = await tools["set_company_theme"](
        workspace_id=ws,
        rows=[{"company_id": null_ticker_id, "theme": ""}],
        confirmed=True,
    )
    assert cleared["status"] == "success"
    assert cleared["updated"][0]["after"] == {"theme": None}


@pytest.mark.asyncio
async def test_lookthrough_theme_precedence_sector_fallback_and_snapshot_refresh(
    client: AsyncClient, tools
):
    """Verifies direct company theme, look-through constituent theme, precedence, fallback, and durability."""
    account = await _register(client, "theme_precedence")
    ws = (await _workspace_ids())[-1]

    # Direct holdings:
    # 1. AAPL ($200): has BOTH holding tag ("megacap_tech") AND company.theme ("us_equities") -> holding tag wins
    # 2. INFY ($100): NO holding tag, has company.theme ("it_services") -> company.theme applies
    # Fund:
    # 3. CHIPETF ($700):
    #    - 50% ($350) Kioxia Holdings Corp. (NULL ticker, company.theme = "semis_ai")
    #    - 25% ($175) Dell Tech (no company.theme, sector = "Information Technology" -> sector_map "tech_other")
    #    - 15% ($105) Mystery Corp (no company.theme, no sector -> "not_itemised")
    #    - 10% ($70) uncovered remainder -> "not_itemised"
    # Total portfolio = $1000. Never rescaled to 100%.
    etf_id = await _create_instrument(client, "CHIPETF", instrument_type="etf", name="Chip ETF")
    h_aapl = await _buy(client, account, "AAPL", "2", "100", instrument_name="Apple Inc.")
    h_infy = await _buy(client, account, "INFY", "1", "100", instrument_name="Infosys Ltd")
    h_etf = await _buy(
        client, account, "CHIPETF", "7", "100", instrument_type="etf", instrument_name="Chip ETF"
    )
    for hid in (h_aapl, h_infy, h_etf):
        await _submit_holding_price(client, hid, "100", "2026-11-20")

    # Create constituent snapshot with a NULL-ticker row resolved via ISIN
    await _write_snapshot(
        client,
        etf_id,
        [
            {
                "company_name": "Kioxia Holdings Corp.",
                "company_ticker": "KIOXIA",
                "weight": "0.50",
                "sector": None,
            },
            _constituent("Dell Tech", "DELL", "0.25", "Information Technology"),
            {
                "company_name": "Mystery Corp",
                "company_ticker": "MYST",
                "weight": "0.15",
                "sector": None,
            },
            {
                "company_name": "Other holdings",
                "company_ticker": "OTHER-CHIPETF",
                "weight": "0.10",
                "sector": None,
            },
        ],
        as_of_date="2026-11-01",
        fetched_at="2026-11-01T10:00:00Z",
        source="seed-v1",
    )

    # Clear ticker on Kioxia in DB so we exercise NULL-ticker readout + company_id targeting
    async with postgres.async_session_maker() as session:
        kioxia = (
            await session.execute(
                select(Company).where(
                    Company.workspace_id == ws, Company.name == "Kioxia Holdings Corp."
                )
            )
        ).scalar_one()
        kioxia.ticker = None
        await session.flush()
        kioxia_id = str(kioxia.public_id)

        # Also get AAPL & INFY company_ids
        aapl_co = (
            await session.execute(
                select(Company).where(Company.workspace_id == ws, Company.ticker == "AAPL")
            )
        ).scalar_one()
        infy_co = (
            await session.execute(
                select(Company).where(Company.workspace_id == ws, Company.ticker == "INFY")
            )
        ).scalar_one()
        aapl_co_id = str(aapl_co.public_id)
        infy_co_id = str(infy_co.public_id)
        await session.commit()

    # Set company themes via MCP by company_id
    theme_write = await tools["set_company_theme"](
        workspace_id=ws,
        rows=[
            {"company_id": aapl_co_id, "theme": "should_lose_to_holding_tag"},
            {"company_id": infy_co_id, "theme": "it_services"},
            {"company_id": kioxia_id, "theme": "semis_ai"},
        ],
        confirmed=True,
    )
    assert theme_write["status"] == "success"

    # Holding tag on AAPL only
    tag_res = await tools["set_holding_theme_tags"](
        workspace_id=ws,
        holdings=[{"holding_id": h_aapl, "tags": [{"theme": "megacap_tech"}]}],
        confirmed=True,
    )
    assert tag_res["status"] == "success"

    # Sector -> theme fallback map (via HTTP + readable via MCP)
    put_map = await client.put(
        "/v1/investing/analytics/sector-theme-map",
        json={"mapping": {"information  technology": "tech_other"}},
    )
    assert put_map.status_code == 200, put_map.text
    assert put_map.json() == {"mapping": {"Information Technology": "tech_other"}, "count": 1}

    mcp_map = await tools["get_sector_theme_map"](workspace_id=ws)
    assert mcp_map["mapping"] == {"Information Technology": "tech_other"}

    # 1. Default get_lookthrough_exposure preserves direct-only `by_theme` (UI contract)
    default_resp = await tools["get_lookthrough_exposure"](workspace_id=ws, as_of_date="2026-11-20")
    assert default_resp["status"] == "success"
    assert default_resp["by_theme"] == [
        {"theme": "megacap_tech", "holdings_count": 1, "value": "200.00", "pct": "20.00"}
    ]
    assert default_resp["unthemed_value"] == "800.00"

    # `by_company` includes `theme` even on the NULL-ticker row
    by_co = {row["company_name"]: row for row in default_resp["by_company"]}
    assert by_co["Kioxia Holdings Corp."]["company_ticker"] is None
    assert by_co["Kioxia Holdings Corp."]["theme"] == "semis_ai"
    assert by_co["Infosys Ltd"]["theme"] == "it_services"

    # Additive `by_theme_lookthrough` + `lookthrough_theme_summary` carry the full look-through breakdown
    lt_rows = {row["theme"]: row for row in default_resp["by_theme_lookthrough"]}
    assert lt_rows["semis_ai"] == {
        "theme": "semis_ai",
        "direct_value": "0.00",
        "lookthrough_value": "350.00",
        "value": "350.00",
        "pct": "35.00",
    }
    assert lt_rows["megacap_tech"] == {
        "theme": "megacap_tech",
        "direct_value": "200.00",
        "lookthrough_value": "0.00",
        "value": "200.00",
        "pct": "20.00",
    }
    assert "should_lose_to_holding_tag" not in lt_rows
    assert lt_rows["tech_other"] == {
        "theme": "tech_other",
        "direct_value": "0.00",
        "lookthrough_value": "175.00",
        "value": "175.00",
        "pct": "17.50",
    }
    assert lt_rows["it_services"] == {
        "theme": "it_services",
        "direct_value": "100.00",
        "lookthrough_value": "0.00",
        "value": "100.00",
        "pct": "10.00",
    }
    summary = default_resp["lookthrough_theme_summary"]
    assert summary["denominator_value"] == "1000.00"
    assert summary["direct_themed_value"] == "300.00"
    assert summary["lookthrough_themed_value"] == "525.00"
    assert summary["not_itemised_value"] == "175.00"  # 105 Mystery + 70 uncovered; never rescaled!
    assert summary["not_itemised_pct"] == "17.50"

    # 2. Opting in via include_company_themes=True switches `by_theme` to the look-through split
    opted = await tools["get_lookthrough_exposure"](
        workspace_id=ws, as_of_date="2026-11-20", group_by="theme", include_company_themes=True
    )
    assert {r["theme"]: r["pct"] for r in opted["by_theme"]} == {
        "semis_ai": "35.00",
        "megacap_tech": "20.00",
        "tech_other": "17.50",
        "it_services": "10.00",
    }
    assert opted["unthemed_value"] == "175.00"

    # 3. Writing a fresh constituent snapshot keeps the company's theme durable
    await _write_snapshot(
        client,
        etf_id,
        [
            {
                "company_name": "Kioxia Holdings Corp.",
                "company_ticker": "KIOXIA",
                "weight": "0.50",
                "sector": None,
            },
            _constituent("Dell Tech", "DELL", "0.25", "Information Technology"),
            {
                "company_name": "Other holdings",
                "company_ticker": "OTHER-CHIPETF",
                "weight": "0.25",
                "sector": None,
            },
        ],
        as_of_date="2026-11-20",
        fetched_at="2026-11-20T10:00:00Z",
        source="seed-v2",
    )
    after_refresh = await tools["get_lookthrough_exposure"](
        workspace_id=ws, as_of_date="2026-11-20", group_by="company"
    )
    by_co_after = {row["company_name"]: row for row in after_refresh["by_company"]}
    assert by_co_after["Kioxia Holdings Corp."]["theme"] == "semis_ai"


@pytest.mark.asyncio
async def test_sector_theme_map_mcp_lifecycle_isolation_and_merge_preserves_theme(
    client: AsyncClient, tools
):
    await _register(client, "map_ws_a")
    ws_a = (await _workspace_ids())[-1]

    # Dry-run & confirmed replace via MCP
    dry = await tools["set_sector_theme_map"](
        workspace_id=ws_a, mapping={"Energy": "energy_oil_gas"}, confirmed=False
    )
    assert dry["status"] == "needs_confirmation"
    assert dry["before"] == {}
    assert dry["after"] == {"Energy": "energy_oil_gas"}

    saved = await tools["set_sector_theme_map"](
        workspace_id=ws_a, mapping={"Energy": "energy_oil_gas"}, confirmed=True
    )
    assert saved["status"] == "success"
    assert saved["changed"] is True

    # Workspace B cannot see Workspace A's map
    await _register(client, "map_ws_b")
    ws_b = (await _workspace_ids())[-1]
    ws_b_map = await tools["get_sector_theme_map"](workspace_id=ws_b)
    assert ws_b_map["mapping"] == {}

    # Company merge inherits drop.theme when keep.theme is empty
    async with postgres.async_session_maker() as session:
        keep = Company(workspace_id=ws_a, name="Target Semiconductor")
        drop = Company(workspace_id=ws_a, name="Target Semi Duplicate", theme="semis_ai")
        session.add_all([keep, drop])
        await session.flush()
        service = CompanyMergeService(
            session,
            CompanyRepository(session),
            InstrumentRepository(session),
            InstrumentConstituentRepository(session),
        )
        outcome = await service.merge_companies(ws_a, keep.public_id, drop.public_id, actor_id=1)
        assert outcome["after"]["keep"]["theme"] == "semis_ai"
        assert "theme" in outcome["changed_fields"]
        await session.rollback()
