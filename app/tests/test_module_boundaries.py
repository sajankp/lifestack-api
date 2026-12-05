"""AST module-boundary guards for Lifestack's modular monolith.

Mirrors ``app/tests/mcp_surface/test_seams.py``: verifies architectural rules
via static AST inspection so cross-module coupling cannot grow silently.

1. ``app/investing/tax/`` must remain pure Python with zero external ``app.*``
   imports (no DB/ORM/FastAPI coupling).
2. Domain modules must not introduce NEW cross-domain imports outside
   ``app/application/``. The existing edges are frozen in
   ``FROZEN_CROSS_DOMAIN_EDGES`` as a strict ratchet — removing an edge from
   code requires removing it here too so the count can only go down.
"""

import ast
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1]

DOMAIN_MODULES = frozenset({
    "auth",
    "dashboard",
    "exports",
    "finance",
    "health",
    "imports",
    "investing",
    "notifications",
    "platform",
    "spending",
    "summaries",
    "todo",
})

# Baseline cross-domain edges locked on 2026-12-05 (86 file -> domain edges after
# module splits; direct auth imports in finance/router.py and tax_whatif_router.py
# eliminated via app.core.dependencies.get_current_user_timezone).
# New cross-module orchestration belongs in app/application/ instead of growing
# this set. Remove entries as edges are refactored out.
FROZEN_CROSS_DOMAIN_EDGES: frozenset[tuple[str, str]] = frozenset({
    ("auth/oauth.py", "platform"),
    ("auth/router.py", "platform"),
    ("auth/service.py", "notifications"),
    ("dashboard/schemas.py", "spending"),
    ("exports/service.py", "finance"),
    ("exports/service.py", "health"),
    ("exports/service.py", "investing"),
    ("exports/service.py", "spending"),
    ("exports/service.py", "todo"),
    ("finance/activity_service.py", "investing"),
    ("finance/activity_service.py", "spending"),
    ("finance/lrs_service.py", "investing"),
    ("finance/net_worth_service.py", "investing"),
    ("finance/repository.py", "investing"),
    ("finance/repository.py", "spending"),
    ("finance/router.py", "investing"),
    ("finance/router.py", "spending"),
    ("finance/transfer_service.py", "investing"),
    ("health/measurements/repository.py", "auth"),
    ("health/measurements/weight_migration.py", "auth"),
    ("imports/cams_cas_import.py", "finance"),
    ("imports/cams_cas_import.py", "investing"),
    ("imports/commit_service.py", "finance"),
    ("imports/commit_service.py", "investing"),
    ("imports/demat_cas_import.py", "finance"),
    ("imports/demat_cas_import.py", "investing"),
    ("imports/finance_account_statement_import.py", "finance"),
    ("imports/finance_fx_rates_import.py", "finance"),
    ("imports/finance_net_worth_history_import.py", "finance"),
    ("imports/finance_transfers_import.py", "finance"),
    ("imports/finance_transfers_import.py", "investing"),
    ("imports/investing_constituents_import.py", "investing"),
    ("imports/investing_dividends_import.py", "investing"),
    ("imports/investing_orders_import.py", "investing"),
    ("imports/repository.py", "finance"),
    ("imports/repository.py", "investing"),
    ("imports/repository.py", "spending"),
    ("imports/service.py", "finance"),
    ("imports/service.py", "investing"),
    ("imports/spending_import.py", "finance"),
    ("imports/spending_import.py", "spending"),
    ("imports/validation_service.py", "finance"),
    ("imports/validation_service.py", "investing"),
    ("imports/validation_service.py", "spending"),
    ("investing/analytics_service.py", "finance"),
    ("investing/cash_audit.py", "finance"),
    ("investing/dividend_service.py", "finance"),
    ("investing/dividend_service.py", "spending"),
    ("investing/holding_service.py", "finance"),
    ("investing/holding_service.py", "imports"),
    ("investing/holding_service.py", "spending"),
    ("investing/order_service.py", "finance"),
    ("investing/performance_service.py", "finance"),
    ("investing/reconciliation.py", "finance"),
    ("investing/return_metrics_service.py", "finance"),
    ("investing/router_helpers.py", "finance"),
    ("investing/router_holdings.py", "finance"),
    ("investing/router_orders.py", "finance"),
    ("investing/router_reports_tax.py", "platform"),
    ("investing/schemas.py", "spending"),
    ("investing/tax_carry_forward.py", "finance"),
    ("investing/tax_service.py", "finance"),
    ("investing/tax_whatif_service.py", "finance"),
    ("investing/theme_service.py", "finance"),
    ("platform/demo_reset.py", "exports"),
    ("platform/demo_reset.py", "finance"),
    ("platform/demo_reset.py", "imports"),
    ("platform/demo_reset.py", "investing"),
    ("platform/demo_reset.py", "notifications"),
    ("platform/demo_reset.py", "spending"),
    ("platform/demo_reset.py", "todo"),
    ("platform/router.py", "auth"),
    ("spending/budget_service.py", "finance"),
    ("spending/budget_service.py", "imports"),
    ("spending/kpi_service.py", "finance"),
    ("spending/recurring_service.py", "finance"),
    ("spending/repository.py", "finance"),
    ("spending/repository.py", "investing"),
    ("spending/response_helpers.py", "imports"),
    ("spending/schemas.py", "imports"),
    ("spending/transaction_service.py", "finance"),
    ("spending/transaction_service.py", "imports"),
    ("summaries/service.py", "finance"),
    ("summaries/service.py", "health"),
    ("summaries/service.py", "investing"),
    ("summaries/service.py", "notifications"),
    ("summaries/service.py", "spending"),
    ("summaries/service.py", "todo"),
})


def _iter_domain_source_files():
    for path in sorted(APP_DIR.rglob("*.py")):
        if (
            "__pycache__" in path.parts
            or "/tests/" in path.as_posix()
            or path.name.startswith("test_")
        ):
            continue
        rel = path.relative_to(APP_DIR)
        if rel.parts[0] in DOMAIN_MODULES:
            yield path, rel


def _collect_cross_domain_edges() -> set[tuple[str, str]]:
    edges: set[tuple[str, str]] = set()
    for path, rel in _iter_domain_source_files():
        src_domain = rel.parts[0]
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            modules: list[str] = []
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules = [node.module]
            for mod in modules:
                if mod.startswith("app."):
                    parts = mod.split(".")
                    if len(parts) >= 2 and parts[1] in DOMAIN_MODULES and parts[1] != src_domain:
                        edges.add((rel.as_posix(), parts[1]))
    return edges


def test_investing_tax_engine_has_no_external_app_imports() -> None:
    tax_dir = APP_DIR / "investing" / "tax"
    offenders: list[str] = []
    for path in sorted(tax_dir.glob("*.py")):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            modules: list[str] = []
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules = [node.module]
            for mod in modules:
                if mod.startswith("app.") and not mod.startswith("app.investing.tax"):
                    offenders.append(f"{path.name}:{node.lineno} -> {mod}")
    assert not offenders, (
        "app/investing/tax/ must remain a pure domain engine without DB/ORM/app coupling:\n"
        + "\n".join(offenders)
    )


def test_no_new_cross_domain_imports() -> None:
    actual = _collect_cross_domain_edges()
    unexpected = sorted(actual - FROZEN_CROSS_DOMAIN_EDGES)
    assert not unexpected, (
        "New cross-domain imports are forbidden; move cross-module logic to app/application/:\n"
        + "\n".join(f"  {src} -> app.{target}" for src, target in unexpected)
    )


def test_cross_domain_allowlist_has_no_stale_entries() -> None:
    actual = _collect_cross_domain_edges()
    stale = sorted(FROZEN_CROSS_DOMAIN_EDGES - actual)
    assert not stale, (
        "Remove resolved edges from FROZEN_CROSS_DOMAIN_EDGES to keep the ratchet tight:\n"
        + "\n".join(f"  {src} -> app.{target}" for src, target in stale)
    )
