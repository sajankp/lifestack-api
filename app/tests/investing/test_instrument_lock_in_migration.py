"""spec-113 step 6 (§5.5): migration 0079 adds ``investing_instruments.lock_in_months``."""

from __future__ import annotations

import asyncio

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from alembic import command
from app.config import settings

REVISION = "0079_instrument_lock_in"
PREVIOUS = "0078_overall_budget_scope"

_INSERT = text(
    "insert into investing_instruments "
    "(public_id, symbol, name, instrument_type, is_active, created_at, updated_at, lock_in_months) "
    "values (gen_random_uuid(), :symbol, 'Fund', 'mutual_fund', true, now(), now(), :months)"
)


def test_the_migration_extends_the_chain_with_a_single_head():
    script = ScriptDirectory.from_config(Config("alembic.ini"))
    assert len(script.get_heads()) == 1
    assert script.get_revision(REVISION).down_revision == PREVIOUS


@pytest.mark.asyncio
async def test_column_is_nullable_and_range_checked_then_round_trips(race_engine, monkeypatch):
    url = race_engine.url.render_as_string(hide_password=False)
    monkeypatch.setattr(settings, "DATABASE_URL", url)
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", settings.sync_database_url)

    async def columns() -> dict[str, bool]:
        async with race_engine.connect() as conn:
            found = await conn.run_sync(lambda c: inspect(c).get_columns("investing_instruments"))
        return {col["name"]: col["nullable"] for col in found}

    # Present, and nullable: existing instruments carry no lock-in.
    assert (await columns())["lock_in_months"] is True

    async with race_engine.begin() as conn:
        await conn.execute(_INSERT, {"symbol": "OKNULL", "months": None})
        await conn.execute(_INSERT, {"symbol": "OK36", "months": 36})

    for bad in (0, -3, 121):
        with pytest.raises(IntegrityError):
            async with race_engine.begin() as conn:
                await conn.execute(
                    _INSERT, {"symbol": f"BAD{bad}".replace("-", "M"), "months": bad}
                )

    await asyncio.to_thread(command.downgrade, config, PREVIOUS)
    assert "lock_in_months" not in await columns()

    await asyncio.to_thread(command.upgrade, config, REVISION)
    assert "lock_in_months" in await columns()
    async with race_engine.connect() as conn:
        version = (await conn.execute(text("select version_num from alembic_version"))).scalar()
    assert version == REVISION
    await asyncio.to_thread(command.upgrade, config, "head")
