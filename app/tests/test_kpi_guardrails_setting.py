"""spec-113 step 5 (§4.2): the KPI guardrail job is off unless KPI_GUARDRAILS_ENABLED."""

import pytest

from app.config import settings
from app.core.scheduler import scheduler
from app.main import app, lifespan


def test_kpi_guardrails_are_off_by_default():
    assert settings.KPI_GUARDRAILS_ENABLED is False


@pytest.mark.asyncio
async def test_kpi_job_is_not_registered_when_disabled(override_database_url, monkeypatch):
    monkeypatch.setattr(settings, "SCHEDULER_ENABLED", True)
    monkeypatch.setattr(settings, "KPI_GUARDRAILS_ENABLED", False)
    async with lifespan(app):
        assert scheduler.get_job("kpi_guardrails") is None
        # The budget guardrail next to it is unaffected.
        assert scheduler.get_job("budget_guardrails") is not None


@pytest.mark.asyncio
async def test_kpi_job_is_registered_when_enabled(override_database_url, monkeypatch):
    monkeypatch.setattr(settings, "SCHEDULER_ENABLED", True)
    monkeypatch.setattr(settings, "KPI_GUARDRAILS_ENABLED", True)
    async with lifespan(app):
        assert scheduler.get_job("kpi_guardrails") is not None
