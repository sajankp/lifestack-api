"""Exhaustive test suite for all Lifestack MCP server tools and resources."""

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config import settings
from app.core.exceptions import ForbiddenError, ValidationError
from app.mcp.server import create_mcp_server
from app.mcp.tools.orders import _dividend_response
from app.mcp.tools.portfolio import _decimal_string
from app.todo.schemas import TodoCreate


class MockAsyncSession:
    """Mock async database session for lightning-fast unit tests."""

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        pass

    def begin(self):
        return self

    async def commit(self):
        pass

    async def rollback(self):
        pass

    async def flush(self):
        pass

    def add(self, obj):
        pass


class _MockExecuteResult:
    """Result stand-in for session.execute in preview-only MCP tool paths."""

    def scalars(self):
        return self

    def all(self):
        return []


async def _execute_mock(self, *args, **kwargs):
    return _MockExecuteResult()


MockAsyncSession.execute = _execute_mock


@pytest.fixture(autouse=True)
def mock_mcp_environment(monkeypatch):
    """Set MCP environment and mock DB session maker."""
    monkeypatch.setattr(settings, "MCP_BASE_URL", "https://api.lifestack.test")
    monkeypatch.setattr(
        "app.core.database.postgres.async_session_maker",
        lambda: MockAsyncSession(),
    )


@pytest.mark.anyio
async def test_mcp_tool_catalog_contains_all_expected_tools():
    """Verify that create_mcp_server registers every documented tool."""
    server = create_mcp_server()
    tools = await server.list_tools()
    registered_tools = {t.name for t in tools}

    expected_tools = {
        "create_investment_dividend",
        "create_portfolio_report",
        "create_recurring_todo",
        "create_todo",
        "create_todo_task",
        "create_transfer",
        "delete_investment_constituent_snapshot",
        "delete_spending_transaction",
        "delete_todo",
        "delete_transfer",
        "find_spending_transactions",
        "find_transfers",
        "get_account_balances",
        "get_allocation_vs_target",
        "get_fx_rate",
        "get_holding_compliance",
        "get_investing_cash_balances",
        "get_investing_summary",
        "get_investment_constituents",
        "get_investment_sector_allocation",
        "get_lookthrough_exposure",
        "get_lrs_summary",
        "get_net_worth",
        "get_performance",
        "get_purification_estimate",
        "get_sector_theme_map",
        "get_spending_budgets",
        "get_tax_profile",
        "get_tax_summary",
        "get_todo",
        "get_todo_summary",
        "get_weight_history",
        "get_workspace_reference_data",
        "harvest_candidates",
        "list_investment_dividends",
        "list_investment_holdings",
        "list_medication_events",
        "list_missing_fx_rates",
        "list_next_due_items",
        "list_portfolio_reports",
        "list_recent_changes",
        "list_spending_transactions",
        "list_tax_loss_carry_forward",
        "list_tax_lots",
        "list_todos",
        "list_transfers",
        "list_workspaces",
        "log_medication_event",
        "log_spending_transaction",
        "log_spending_transactions_batch",
        "log_weight",
        "merge_companies",
        "reconcile_holdings",
        "set_company_details",
        "set_company_sector",
        "set_company_theme",
        "set_fx_rate",
        "set_fx_rates",
        "set_holding_compliance",
        "set_holding_theme_tags",
        "set_instrument_price",
        "set_sector_theme_map",
        "set_tax_loss_carry_forward",
        "simulate_sale",
        "update_spending_transaction",
        "update_tax_profile",
        "update_todo",
        "update_transfer",
        "write_investment_constituent_snapshot",
    }

    missing = expected_tools - registered_tools
    assert not missing, f"Missing MCP tools from server: {missing}"
    assert len(expected_tools) == 69


@pytest.mark.anyio
async def test_mcp_resource_catalog_contains_all_expected_resources():
    """Verify static resources and templates are registered."""
    server = create_mcp_server()
    resources = await server.list_resources()
    resource_uris = {str(r.uri) for r in resources}
    assert "lifestack://me/workspaces" in resource_uris

    templates = await server.list_resource_templates()
    template_uris = {t.uri_template for t in templates}
    assert "lifestack://workspaces/{workspace_id}/reference-data" in template_uris


# ---------------------------------------------------------------------------
# Helper tests
# ---------------------------------------------------------------------------


def test_decimal_string_helper():
    assert _decimal_string(Decimal("123.45")) == "123.45"
    assert _decimal_string(None) is None


def test_dividend_response_helper():
    div = SimpleNamespace(
        public_id=uuid.uuid4(),
        symbol="AAPL",
        income_type="dividend",
        gross_amount=Decimal("10.00"),
        tax_withheld=Decimal("1.50"),
        net_amount=Decimal("8.50"),
        currency="USD",
        pay_date=date(2026, 9, 15),
        created_at=datetime(2026, 9, 15, 12, 0, tzinfo=UTC),
        updated_at=datetime(2026, 9, 15, 12, 0, tzinfo=UTC),
        external_ref="DIV-1",
        notes="Q3 dividend",
    )
    acc = SimpleNamespace(public_id=uuid.uuid4(), name="Brokerage", default_currency_code="USD")
    res = _dividend_response(div, acc)

    assert res["symbol"] == "AAPL"
    assert res["income_type"] == "dividend"
    assert res["gross_amount"] == "10.00"
    assert res["tax_withheld"] == "1.50"
    assert res["net_amount"] == "8.50"
    assert res["account_name"] == "Brokerage"


# ---------------------------------------------------------------------------
# Unit tests for MCP server tools
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_mcp_todo_tools(monkeypatch):
    """Test create_todo, list_todos, get_todo_summary."""
    server = create_mcp_server()
    tools = await server.list_tools()
    tool_map = {t.name: t.fn for t in tools}

    monkeypatch.setattr("app.mcp.security.authorize_workspace", AsyncMock(return_value=101))

    fake_todo = SimpleNamespace(
        id=1,
        public_id=uuid.uuid4(),
        workspace_id=202,
        user_id=101,
        title="Test Todo",
        description="Description",
        due_date=datetime(2026, 10, 5, 10, 0, tzinfo=UTC),
        priority="medium",
        completed=False,
        category="Finance",
        parent_public_id=uuid.uuid4(),
        subtask_count=2,
        created_at=datetime(2026, 10, 4, 10, 0, tzinfo=UTC),
        updated_at=datetime(2026, 10, 4, 10, 0, tzinfo=UTC),
    )

    with patch("app.mcp.tools.todos.TodoService") as mock_todo_svc_cls:
        mock_todo_svc = mock_todo_svc_cls.return_value
        mock_todo_svc.create_todo = AsyncMock(return_value=fake_todo)
        mock_todo_svc.list_todos = AsyncMock(return_value=([fake_todo], 1))
        mock_todo_svc.get_summary_counts = AsyncMock(return_value=(5, 10))
        mock_todo_svc.get_overdue_items = AsyncMock(return_value=[fake_todo])
        mock_todo_svc.get_next_due_items = AsyncMock(return_value=[fake_todo])

        # 1. create_todo
        parent_public_id = uuid.uuid4()
        res_create = await tool_map["create_todo"](
            workspace_id=202,
            title="Test Todo",
            description="Description",
            category="Finance",
            due_date="2026-10-05T10:00:00Z",
            parent_public_id=str(parent_public_id),
        )
        assert res_create["title"] == "Test Todo"
        assert res_create["category"] == "Finance"
        assert res_create["subtask_count"] == 2

        create_call = mock_todo_svc.create_todo.call_args
        assert isinstance(create_call.args[2], TodoCreate)
        assert create_call.args[2].parent_public_id == parent_public_id

        # 2. list_todos
        res_list = await tool_map["list_todos"](workspace_id=202, limit=10, offset=0)
        assert res_list["total"] == 1
        assert len(res_list["items"]) == 1
        assert res_list["items"][0]["category"] == "Finance"
        assert res_list["items"][0]["parent_public_id"] == fake_todo.parent_public_id
        assert res_list["items"][0]["subtask_count"] == 2

        # 3. list_todos filtered by category reaches the service
        await tool_map["list_todos"](workspace_id=202, category="Finance", limit=10, offset=0)
        mock_todo_svc.list_todos.assert_called_with(202, None, "Finance", 10, 0)

        # 4. get_todo_summary
        res_sum = await tool_map["get_todo_summary"](workspace_id=202)
        assert res_sum["pending"] == 5
        assert res_sum["completed"] == 10
        assert res_sum["overdue_count"] == 1


@pytest.mark.anyio
async def test_mcp_create_todo_passes_user_and_workspace_in_correct_order(monkeypatch):
    """Regression test: MCP create_todo must forward (user_id, workspace_id).

    TodoService.create_todo is declared as create_todo(user_id, workspace_id,
    todo_in). The MCP tool previously passed them positionally swapped, so
    every MCP-created todo got workspace_id=<user id> and user_id=<requested
    workspace id> — a cross-tenant write when the ids collide, or an FK
    violation (500) otherwise.
    """
    server = create_mcp_server()
    tools = await server.list_tools()
    tool_map = {t.name: t.fn for t in tools}

    # authorize_workspace resolves to the authenticated user (id 101).
    monkeypatch.setattr("app.mcp.security.authorize_workspace", AsyncMock(return_value=101))

    fake_todo = SimpleNamespace(
        id=1,
        public_id=uuid.uuid4(),
        workspace_id=202,
        user_id=101,
        title="Test Todo",
        description=None,
        due_date=None,
        priority="medium",
        completed=False,
        completed_at=None,
        created_at=datetime(2026, 10, 4, 10, 0, tzinfo=UTC),
        updated_at=datetime(2026, 10, 4, 10, 0, tzinfo=UTC),
    )

    with patch("app.mcp.tools.todos.TodoService") as mock_todo_svc_cls:
        mock_todo_svc = mock_todo_svc_cls.return_value
        mock_todo_svc.create_todo = AsyncMock(return_value=fake_todo)

        await tool_map["create_todo"](workspace_id=202, title="Test Todo")

        mock_todo_svc.create_todo.assert_called_once()
        args, _kwargs = mock_todo_svc.create_todo.call_args
        assert args[0] == 101, (
            "first positional arg must be the authorized user_id, got workspace_id instead"
        )
        assert args[1] == 202, (
            "second positional arg must be the requested workspace_id, got user_id instead"
        )


@pytest.mark.anyio
async def test_mcp_net_worth_and_spending_budgets(monkeypatch):
    """Test get_net_worth and get_spending_budgets tools."""
    server = create_mcp_server()
    tools = await server.list_tools()
    tool_map = {t.name: t.fn for t in tools}

    monkeypatch.setattr("app.mcp.security.authorize_workspace", AsyncMock(return_value=101))

    # 1. get_net_worth
    with patch("app.mcp.tools.finance.NetWorthService") as mock_nw_cls:
        mock_nw_svc = mock_nw_cls.return_value
        mock_nw_svc.get_net_worth = AsyncMock(
            return_value={"total_net_worth": "50000.00", "currency": "USD"}
        )
        nw = await tool_map["get_net_worth"](workspace_id=202)
        assert nw["total_net_worth"] == "50000.00"

    # 2. get_spending_budgets
    with patch("app.mcp.tools.spending.BudgetService") as mock_b_cls:
        mock_b_svc = mock_b_cls.return_value
        fake_b = SimpleNamespace(
            model_dump=lambda: {"id": 1, "category": "Groceries", "amount": "500.00"}
        )
        mock_b_svc.list_budgets_with_details = AsyncMock(return_value=([fake_b], 1))
        b_res = await tool_map["get_spending_budgets"](workspace_id=202)
        assert b_res["total"] == 1
        assert len(b_res["budgets"]) == 1


@pytest.mark.anyio
async def test_mcp_workspace_discovery_and_resources(monkeypatch):
    """Test list_workspaces, get_workspace_reference_data, and resources."""
    server = create_mcp_server()
    tools = await server.list_tools()
    tool_map = {t.name: t.fn for t in tools}

    monkeypatch.setattr("app.mcp.security.authorize_user", lambda **kwargs: 101)
    monkeypatch.setattr("app.mcp.security.authorize_workspace", AsyncMock(return_value=101))

    mock_choices = [{"id": 202, "name": "Primary Workspace", "role": "owner"}]
    monkeypatch.setattr(
        "app.mcp.tools.workspace._load_workspace_choices",
        AsyncMock(return_value=mock_choices),
    )

    mock_ref = {
        "categories": ["Food", "Travel"],
        "accounts": ["Checking", "Credit Card"],
        "tags": ["personal"],
        "medications": ["Vitamin D"],
        "timezone": "UTC",
    }
    monkeypatch.setattr(
        "app.mcp.tools.workspace._load_workspace_reference_data",
        AsyncMock(return_value=mock_ref),
    )

    # 1. list_workspaces tool
    ws_res = await tool_map["list_workspaces"]()
    assert ws_res["workspaces"] == mock_choices

    # 2. get_workspace_reference_data tool
    ref_res = await tool_map["get_workspace_reference_data"](workspace_id=202)
    assert ref_res["categories"] == ["Food", "Travel"]

    # 3. my_workspaces resource
    my_ws_resource = await server.get_resource("lifestack://me/workspaces")
    assert my_ws_resource is not None
    ws_json = await my_ws_resource.fn()
    assert "Primary Workspace" in ws_json

    # 4. workspace_reference_data template resource
    ws_ref_tmpl = await server.get_resource_template(
        "lifestack://workspaces/{workspace_id}/reference-data"
    )
    assert ws_ref_tmpl is not None
    ref_json = await ws_ref_tmpl.fn(workspace_id=202)
    assert "Vitamin D" in ref_json


@pytest.mark.anyio
async def test_mcp_investment_holdings_validation_errors(monkeypatch):
    """Test parameter validation in list_investment_holdings."""
    server = create_mcp_server()
    tools = await server.list_tools()
    fn = {t.name: t.fn for t in tools}["list_investment_holdings"]

    # Invalid quantity_state
    res = await fn(workspace_id=202, quantity_state="invalid_state")
    assert res["status"] == "error"
    assert "quantity_state" in res["message"]

    # Invalid sort_by
    res = await fn(workspace_id=202, sort_by="non_existent_column")
    assert res["status"] == "error"
    assert "sort_by" in res["message"]

    # Invalid sort_direction
    res = await fn(workspace_id=202, sort_direction="upwards")
    assert res["status"] == "error"
    assert "sort_direction" in res["message"]

    # Invalid instrument_type
    res = await fn(workspace_id=202, instrument_type="crypto_token")
    assert res["status"] == "error"
    assert "instrument_type" in res["message"]

    # Invalid account_id (malformed UUID)
    res = await fn(workspace_id=202, account_id="not-a-uuid")
    assert res["status"] == "error"
    assert "Invalid account_id" in res["message"]


@pytest.mark.anyio
async def test_mcp_investment_constituents_tools(monkeypatch):
    """Test get, write, delete constituent snapshots with confirmation gating."""
    server = create_mcp_server()
    tools = await server.list_tools()
    tool_map = {t.name: t.fn for t in tools}

    monkeypatch.setattr("app.mcp.security.authorize_workspace", AsyncMock(return_value=101))

    inst_id = str(uuid.uuid4())

    # 1. get_investment_constituents invalid UUID
    bad_res = await tool_map["get_investment_constituents"](
        workspace_id=202, instrument_public_id="invalid"
    )
    assert bad_res["status"] == "error"

    # 2. write_investment_constituent_snapshot needs confirmation
    preview_write = await tool_map["write_investment_constituent_snapshot"](
        workspace_id=202,
        instrument_public_id=inst_id,
        as_of_date="2026-09-01",
        source="etfdb",
        fetched_at="2026-09-01T12:00:00Z",
        constituents=[{"symbol": "AAPL", "weight": "0.1"}],
        confirmed=False,
    )
    assert preview_write["status"] == "needs_confirmation"
    assert preview_write["needs_confirmation"] is True

    # 3. delete_investment_constituent_snapshot needs confirmation
    preview_del = await tool_map["delete_investment_constituent_snapshot"](
        workspace_id=202,
        instrument_public_id=inst_id,
        as_of_date="2026-09-01",
        source="etfdb",
        confirmed=False,
    )
    assert preview_del["status"] == "needs_confirmation"
    assert preview_del["needs_confirmation"] is True


@pytest.mark.anyio
async def test_mcp_investment_dividends_tools(monkeypatch):
    """Test list_investment_dividends and create_investment_dividend."""
    server = create_mcp_server()
    tools = await server.list_tools()
    tool_map = {t.name: t.fn for t in tools}

    monkeypatch.setattr("app.mcp.security.authorize_workspace", AsyncMock(return_value=101))

    acc_id = str(uuid.uuid4())

    # 1. create_investment_dividend needs confirmation
    preview_div = await tool_map["create_investment_dividend"](
        workspace_id=202,
        account_id=acc_id,
        gross_amount="100.00",
        currency="USD",
        pay_date="2026-09-15",
        symbol="MSFT",
        confirmed=False,
    )
    assert preview_div["status"] == "needs_confirmation"
    assert preview_div["gross_amount"] == "100.00"

    # 2. create_investment_dividend invalid income type
    bad_type = await tool_map["create_investment_dividend"](
        workspace_id=202,
        account_id=acc_id,
        gross_amount="100.00",
        currency="USD",
        pay_date="2026-09-15",
        income_type="invalid_type",
        confirmed=True,
    )
    assert bad_type["status"] == "error"
    assert "income_type must be one of" in bad_type["message"]

    # 3. create_investment_dividend confirmed execution returns valid response and summary
    mock_div = MagicMock()
    mock_div.public_id = uuid.uuid4()
    mock_div.symbol = "MSFT"
    mock_div.income_type = "dividend"
    mock_div.gross_amount = Decimal("100.00")
    mock_div.tax_withheld = Decimal("0.00")
    mock_div.net_amount = Decimal("100.00")
    mock_div.currency = "USD"
    mock_div.pay_date = date(2026, 9, 15)
    mock_div.external_ref = None
    mock_div.notes = None
    mock_div.created_at = datetime.now(UTC)
    mock_div.updated_at = datetime.now(UTC)

    mock_acc = MagicMock()
    mock_acc.public_id = uuid.UUID(acc_id)
    mock_acc.name = "Brokerage"

    mock_service = MagicMock()
    mock_service.create_dividend = AsyncMock(return_value=(mock_div, mock_acc))
    monkeypatch.setattr("app.mcp.support.services.dividend_service", lambda session: mock_service)

    res_div = await tool_map["create_investment_dividend"](
        workspace_id=202,
        account_id=acc_id,
        gross_amount="100.00",
        currency="USD",
        pay_date="2026-09-15",
        symbol="MSFT",
        confirmed=True,
    )
    assert res_div["status"] == "success"
    assert res_div["entity_type"] == "investment_dividend"
    assert res_div["summary"] == "Recorded dividend income of 100.00 USD."
    assert res_div["item"]["net_amount"] == "100.00"


@pytest.mark.anyio
async def test_mcp_delegated_capture_tools(monkeypatch):
    """Test all capture-delegated tools (spending, transfers, todos, health, summary)."""
    server = create_mcp_server()
    tools = await server.list_tools()
    tool_map = {t.name: t.fn for t in tools}

    called_tools = []

    async def fake_run_capture_tool(workspace_id, required_scope, tool_name, kwargs):
        called_tools.append((workspace_id, required_scope, tool_name, kwargs))
        return {
            "status": "success",
            "tool_name": tool_name,
            "workspace_id": workspace_id,
        }

    monkeypatch.setattr("app.mcp.support.common.run_capture_tool", fake_run_capture_tool)

    # 1. find_spending_transactions
    res = await tool_map["find_spending_transactions"](workspace_id=202, search="coffee", limit=5)
    assert res["status"] == "success"
    assert called_tools[-1][1] == "mcp:read"
    assert called_tools[-1][2] == "find_spending_transactions"

    # 2. update_spending_transaction
    await tool_map["update_spending_transaction"](
        workspace_id=202, public_id="tx-1", amount="25.00", confirmed=True
    )
    assert called_tools[-1][1] == "mcp:write"
    assert called_tools[-1][2] == "update_spending_transaction"

    # 3. delete_spending_transaction
    await tool_map["delete_spending_transaction"](
        workspace_id=202, public_id="tx-1", confirmed=True
    )
    assert called_tools[-1][1] == "mcp:write"
    assert called_tools[-1][2] == "delete_spending_transaction"

    # 4. list_transfers
    await tool_map["list_transfers"](workspace_id=202, day="2026-10-04")
    assert called_tools[-1][1] == "mcp:read"
    assert called_tools[-1][2] == "list_transfers"

    # 5. find_transfers
    await tool_map["find_transfers"](workspace_id=202, amount="100.00")
    assert called_tools[-1][1] == "mcp:read"
    assert called_tools[-1][2] == "find_transfers"

    # 6. create_transfer
    await tool_map["create_transfer"](
        workspace_id=202,
        from_account_name="Checking",
        to_account_name="Savings",
        amount="500.00",
        confirmed=True,
    )
    assert called_tools[-1][1] == "mcp:write"
    assert called_tools[-1][2] == "create_transfer"

    # 7. update_transfer
    await tool_map["update_transfer"](
        workspace_id=202, public_id="tf-1", amount="600.00", confirmed=True
    )
    assert called_tools[-1][1] == "mcp:write"
    assert called_tools[-1][2] == "update_transfer"

    # 8. delete_transfer
    await tool_map["delete_transfer"](workspace_id=202, public_id="tf-1", confirmed=True)
    assert called_tools[-1][1] == "mcp:write"
    assert called_tools[-1][2] == "delete_transfer"

    # 9. create_todo_task
    await tool_map["create_todo_task"](workspace_id=202, title="Task via capture")
    assert called_tools[-1][1] == "mcp:write"
    assert called_tools[-1][2] == "create_todo_task"

    # 9b. create_todo_task forwards parent_public_id to the capture tool
    subtask_parent = str(uuid.uuid4())
    await tool_map["create_todo_task"](
        workspace_id=202, title="Sub-task", parent_public_id=subtask_parent
    )
    assert called_tools[-1][1] == "mcp:write"
    assert called_tools[-1][2] == "create_todo_task"
    assert called_tools[-1][3]["parent_public_id"] == subtask_parent

    # 10. create_recurring_todo
    await tool_map["create_recurring_todo"](
        workspace_id=202, title="Weekly review", frequency="weekly"
    )
    assert called_tools[-1][1] == "mcp:write"
    assert called_tools[-1][2] == "create_recurring_todo"

    # 11. get_todo
    await tool_map["get_todo"](workspace_id=202, public_id="td-1")
    assert called_tools[-1][1] == "mcp:read"
    assert called_tools[-1][2] == "get_todo"

    # 12. update_todo
    await tool_map["update_todo"](workspace_id=202, public_id="td-1", completed=True)
    assert called_tools[-1][1] == "mcp:write"
    assert called_tools[-1][2] == "update_todo"

    # 12b. update_todo re-parents via parent_public_id
    await tool_map["update_todo"](
        workspace_id=202, public_id="td-1", parent_public_id=str(uuid.uuid4())
    )
    assert called_tools[-1][3]["parent_public_id"] is not None

    # 12c. update_todo detaches via clear_parent
    await tool_map["update_todo"](workspace_id=202, public_id="td-1", clear_parent=True)
    assert called_tools[-1][3]["clear_parent"] is True
    assert called_tools[-1][3].get("parent_public_id") is None

    # 13. delete_todo
    await tool_map["delete_todo"](workspace_id=202, public_id="td-1")
    assert called_tools[-1][1] == "mcp:write"
    assert called_tools[-1][2] == "delete_todo"

    # 14. list_next_due_items
    await tool_map["list_next_due_items"](workspace_id=202, limit=5)
    assert called_tools[-1][1] == "mcp:read"
    assert called_tools[-1][2] == "list_next_due_items"

    # 15. log_spending_transaction
    await tool_map["log_spending_transaction"](
        workspace_id=202, amount="15.50", category_name="Lunch"
    )
    assert called_tools[-1][1] == "mcp:write"
    assert called_tools[-1][2] == "log_spending_transaction"

    # 16. list_spending_transactions
    await tool_map["list_spending_transactions"](workspace_id=202, day="2026-10-04")
    assert called_tools[-1][1] == "mcp:read"
    assert called_tools[-1][2] == "list_spending_transactions"

    # 17. log_weight
    await tool_map["log_weight"](workspace_id=202, weight_kg="72.5")
    assert called_tools[-1][1] == "mcp:write"
    assert called_tools[-1][2] == "log_weight"

    # 18. log_medication_event
    await tool_map["log_medication_event"](workspace_id=202, name="Aspirin", status="taken")
    assert called_tools[-1][1] == "mcp:write"
    assert called_tools[-1][2] == "log_medication_event"

    # 19. get_investing_summary
    await tool_map["get_investing_summary"](workspace_id=202)
    assert called_tools[-1][1] == "mcp:read"
    assert called_tools[-1][2] == "get_investing_summary"

    # 20. get_account_balances
    await tool_map["get_account_balances"](workspace_id=202)
    assert called_tools[-1][1] == "mcp:read"
    assert called_tools[-1][2] == "get_account_balances"


@pytest.mark.anyio
async def test_mcp_set_company_sector_validation_and_preview(monkeypatch):
    """set_company_sector: row validation and unconfirmed preview (no writes)."""
    server = create_mcp_server()
    tools = await server.list_tools()
    tool = {t.name: t.fn for t in tools}["set_company_sector"]

    auth = AsyncMock(return_value=101)
    monkeypatch.setattr("app.mcp.security.authorize_workspace", auth)
    service = SimpleNamespace(set_sectors=AsyncMock())
    monkeypatch.setattr("app.mcp.support.services.company_sector_service", lambda session: service)

    holding = str(uuid.uuid4())
    bad_rows = {
        "no sector": ([{"holding_public_id": holding}], "sector is required"),
        "blank sector": ([{"holding_public_id": holding, "sector": "   "}], "sector is required"),
        "no key": ([{"sector": "Energy"}], "exactly one of"),
        "two keys": (
            [{"holding_public_id": holding, "isin": "US0378331005", "sector": "Energy"}],
            "exactly one of",
        ),
        "ticker without exchange": ([{"ticker": "AAPL", "sector": "Energy"}], "together"),
        "long sector": ([{"holding_public_id": holding, "sector": "x" * 101}], "row 0"),
        "bad holding id": ([{"holding_public_id": "nope", "sector": "Energy"}], "row 0"),
    }
    for label, (rows, fragment) in bad_rows.items():
        res = await tool(workspace_id=202, rows=rows, confirmed=True)
        assert res["status"] == "error", label
        assert fragment in res["message"], (label, res)

    empty = await tool(workspace_id=202, rows=[], confirmed=True)
    assert empty["status"] == "error"
    too_many = await tool(
        workspace_id=202,
        rows=[{"isin": f"US{i:010d}", "sector": "Energy"} for i in range(201)],
        confirmed=True,
    )
    assert too_many["status"] == "error"
    service.set_sectors.assert_not_called()

    preview = await tool(
        workspace_id=202,
        rows=[{"holding_public_id": holding, "sector": "health  care", "industry": "Biotech"}],
        confirmed=False,
    )
    assert preview["status"] == "needs_confirmation"
    assert preview["needs_confirmation"] is True
    assert preview["row_count"] == 1
    assert preview["rows"][0]["requested_sector"] == "Health Care"
    service.set_sectors.assert_not_called()
    assert auth.call_args.kwargs["required_scope"] == "mcp:research"


@pytest.mark.anyio
async def test_mcp_set_company_sector_confirmed_and_failure_rolls_back(monkeypatch):
    server = create_mcp_server()
    tools = await server.list_tools()
    tool = {t.name: t.fn for t in tools}["set_company_sector"]
    monkeypatch.setattr("app.mcp.security.authorize_workspace", AsyncMock(return_value=101))

    commits: list[str] = []

    class RecordingSession(MockAsyncSession):
        async def commit(self):
            commits.append("commit")

        async def rollback(self):
            commits.append("rollback")

    monkeypatch.setattr(
        "app.core.database.postgres.async_session_maker", lambda: RecordingSession()
    )

    outcome = {
        "updated": [{"row_index": 0, "before": {"sector": None}, "after": {"sector": "Energy"}}],
        "errors": [{"row_index": 1, "message": "holding not found"}],
    }
    service = SimpleNamespace(set_sectors=AsyncMock(return_value=outcome))
    monkeypatch.setattr("app.mcp.support.services.company_sector_service", lambda session: service)
    rows = [
        {"isin": "US0378331005", "sector": "energy"},
        {"holding_public_id": str(uuid.uuid4()), "sector": "Energy"},
    ]
    res = await tool(workspace_id=202, rows=rows, confirmed=True)
    assert res["status"] == "success"
    assert res["updated"] == outcome["updated"]
    assert res["errors"] == outcome["errors"]
    assert commits == ["commit"]
    parsed_rows = service.set_sectors.call_args.args[1]
    assert [r.sector for r in parsed_rows] == ["Energy", "Energy"]

    # An unexpected failure never commits: everything is rolled back.
    commits.clear()
    service.set_sectors = AsyncMock(side_effect=RuntimeError("boom"))
    res = await tool(workspace_id=202, rows=rows, confirmed=True)
    assert res["status"] == "error"
    assert "no changes were saved" in res["message"]
    assert commits == ["rollback"]


@pytest.mark.anyio
async def test_mcp_get_investment_sector_allocation(monkeypatch):
    """get_investment_sector_allocation delegates to the analytics service."""
    server = create_mcp_server()
    tools = await server.list_tools()
    tool_map = {t.name: t.fn for t in tools}

    monkeypatch.setattr("app.mcp.security.authorize_workspace", AsyncMock(return_value=101))

    # 1. Invalid date is rejected without touching the database.
    bad = await tool_map["get_investment_sector_allocation"](
        workspace_id=202, as_of_date="not-a-date"
    )
    assert bad["status"] == "error"

    # 2. Valid request maps the analytics result into the response shape.
    fake_result = {
        "as_of_date": "2026-11-08",
        "currency": "USD",
        "lookthrough": True,
        "total_portfolio_value": "3600.00",
        "holdings_value": "3600.00",
        "sectors": [
            {"sector": "Information Technology", "value": "2000.00", "pct": 55.56},
            {"sector": "Other / not itemised", "value": "1600.00", "pct": 44.44},
        ],
        "fund_coverage": [],
        "warnings": [],
        "fx_as_of": None,
        "fx_rates_used": {},
    }
    fake_service = SimpleNamespace(sector_allocation=AsyncMock(return_value=fake_result))
    monkeypatch.setattr("app.mcp.support.services.analytics_service", lambda session: fake_service)

    res = await tool_map["get_investment_sector_allocation"](
        workspace_id=202, as_of_date="2026-11-08", lookthrough=True
    )
    assert res["status"] == "success"
    assert res["workspace_id"] == 202
    assert res["sectors"][0]["sector"] == "Information Technology"
    assert round(sum(s["pct"] for s in res["sectors"]), 2) == 100.0

    args, kwargs = fake_service.sector_allocation.call_args
    assert args == (202, date(2026, 11, 8))
    assert kwargs["lookthrough"] is True


# ---------------------------------------------------------------------------
# LRS summary + stored Rule 115 FX rate reads
# ---------------------------------------------------------------------------


async def _tool_map():
    server = create_mcp_server()
    return {t.name: t.fn for t in await server.list_tools()}


@pytest.mark.anyio
async def test_mcp_fx_and_lrs_tools_require_read_scope_on_the_workspace(monkeypatch):
    tool_map = await _tool_map()
    authorize = AsyncMock(return_value=101)
    monkeypatch.setattr("app.mcp.security.authorize_workspace", authorize)
    tax = MagicMock()
    tax.get_fx_rate = AsyncMock(return_value=None)
    tax.list_missing_fx_rates = AsyncMock(return_value=[])
    monkeypatch.setattr("app.mcp.support.services.tax_service", lambda session: tax)
    with patch("app.mcp.tools.finance.LrsService") as lrs_cls:
        lrs_cls.return_value.get_lrs_summary = AsyncMock(
            return_value={"fy_start": date(2026, 4, 1), "fy_end": date(2027, 3, 31)}
        )
        await tool_map["get_lrs_summary"](workspace_id=202)
    await tool_map["get_fx_rate"](workspace_id=202, date_str="2026-01-31", currency="USD")
    await tool_map["list_missing_fx_rates"](
        workspace_id=202, from_date="2026-01-01", to_date="2026-01-02", currency="USD"
    )

    assert authorize.await_count == 3
    for call, tool in zip(
        authorize.await_args_list,
        ["get_lrs_summary", "get_fx_rate", "list_missing_fx_rates"],
        strict=True,
    ):
        assert call.args[1] == 202
        assert call.kwargs == {"required_scope": "mcp:read", "tool": tool}


@pytest.mark.anyio
async def test_mcp_get_lrs_summary(monkeypatch):
    tool_map = await _tool_map()
    monkeypatch.setattr("app.mcp.security.authorize_workspace", AsyncMock(return_value=101))
    summary = {
        "fy_label": "2026-27",
        "fy_start": date(2026, 4, 1),
        "fy_end": date(2027, 3, 31),
        "transfer_count": 2,
        "total_usd": "3000.00",
        "cap_usd": "250000.00",
        "cap_remaining_usd": "247000.00",
        "cap_exceeded": False,
        "tcs_applicable": False,
        "tcs_amount_inr": "0.00",
        "assumptions": ["x"],
    }
    with patch("app.mcp.tools.finance.LrsService") as lrs_cls:
        svc = lrs_cls.return_value
        svc.get_lrs_summary = AsyncMock(return_value=summary)
        res = await tool_map["get_lrs_summary"](workspace_id=202, fy="2026-27")
        svc.get_lrs_summary.assert_awaited_once_with(202, "2026-27")
    assert res["status"] == "success"
    assert res["workspace_id"] == 202
    assert res["fy_start"] == "2026-04-01" and res["fy_end"] == "2027-03-31"
    assert res["total_usd"] == "3000.00" and res["cap_remaining_usd"] == "247000.00"
    assert res["tcs_applicable"] is False

    with patch("app.mcp.tools.finance.LrsService") as lrs_cls:
        lrs_cls.return_value.get_lrs_summary = AsyncMock(
            side_effect=ValidationError(detail="Invalid FY label 'bad'")
        )
        bad = await tool_map["get_lrs_summary"](workspace_id=202, fy="bad")
    assert bad == {"status": "error", "message": "Invalid FY label 'bad'"}


@pytest.mark.anyio
async def test_mcp_get_fx_rate(monkeypatch):
    tool_map = await _tool_map()
    monkeypatch.setattr("app.mcp.security.authorize_workspace", AsyncMock(return_value=101))
    tax = MagicMock()
    tax.get_fx_rate = AsyncMock(return_value="86.50")
    monkeypatch.setattr("app.mcp.support.services.tax_service", lambda session: tax)

    ok = await tool_map["get_fx_rate"](workspace_id=202, date_str="2026-01-31", currency="usd")
    assert ok == {
        "status": "success",
        "date": "2026-01-31",
        "currency": "USD",
        "rate": "86.50",
        "source": "user_provided",
    }
    tax.get_fx_rate.assert_awaited_once_with(202, date(2026, 1, 31), "USD")

    tax.get_fx_rate = AsyncMock(return_value=None)
    nf = await tool_map["get_fx_rate"](workspace_id=202, date_str="2026-01-30", currency="USD")
    assert nf["status"] == "not_found"

    for bad_date in ("2026-02-30", "31-01-2026", "2026-1-31"):
        res = await tool_map["get_fx_rate"](workspace_id=202, date_str=bad_date, currency="USD")
        assert res["status"] == "error", bad_date
    bad_ccy = await tool_map["get_fx_rate"](workspace_id=202, date_str="2026-01-31", currency="US")
    assert bad_ccy["status"] == "error"


@pytest.mark.anyio
async def test_mcp_list_missing_fx_rates(monkeypatch):
    tool_map = await _tool_map()
    monkeypatch.setattr("app.mcp.security.authorize_workspace", AsyncMock(return_value=101))
    tax = MagicMock()
    tax.list_missing_fx_rates = AsyncMock(return_value=[date(2026, 2, 1), date(2026, 2, 2)])
    monkeypatch.setattr("app.mcp.support.services.tax_service", lambda session: tax)

    res = await tool_map["list_missing_fx_rates"](
        workspace_id=202, from_date="2026-01-31", to_date="2026-02-02", currency="usd"
    )
    assert res == {
        "status": "success",
        "workspace_id": 202,
        "from_date": "2026-01-31",
        "to_date": "2026-02-02",
        "currency": "USD",
        "missing": ["2026-02-01", "2026-02-02"],
        "missing_count": 2,
    }
    tax.list_missing_fx_rates.assert_awaited_once_with(
        202, date(2026, 1, 31), date(2026, 2, 2), "USD"
    )

    bad_date = await tool_map["list_missing_fx_rates"](
        workspace_id=202, from_date="nope", to_date="2026-02-02", currency="USD"
    )
    assert bad_date["status"] == "error"

    tax.list_missing_fx_rates = AsyncMock(side_effect=ValidationError(detail="range too long"))
    too_long = await tool_map["list_missing_fx_rates"](
        workspace_id=202, from_date="2020-01-01", to_date="2026-02-02", currency="USD"
    )
    assert too_long == {"status": "error", "message": "range too long"}


SPEC_103_READ_TOOLS = (
    "reconcile_holdings",
    "list_recent_changes",
    "get_performance",
    "get_weight_history",
    "list_medication_events",
)


@pytest.mark.anyio
async def test_spec_103_tools_are_registered_read_only_and_existing_writers_kept():
    """The 5 new tools exist alongside the pre-existing write-only log_* tools."""
    server = create_mcp_server()
    names = {t.name for t in await server.list_tools()}
    assert set(SPEC_103_READ_TOOLS) <= names
    assert {"log_weight", "log_medication_event"} <= names
    # log_medication_event is not duplicated by this card.
    all_names = [t.name for t in await server.list_tools()]
    assert all_names.count("log_medication_event") == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    "tool,kwargs",
    [
        ("reconcile_holdings", {"external_list": [{"symbol": "X", "quantity": "1"}]}),
        ("list_recent_changes", {}),
        ("get_performance", {}),
        ("get_weight_history", {}),
        ("list_medication_events", {}),
    ],
)
async def test_spec_103_tools_authorize_with_read_scope_before_touching_data(
    monkeypatch, tool, kwargs
):
    """Every new tool authorizes via authorize_workspace(mcp:read, <own name>); a
    denial propagates and nothing is read (the mocked session has no query API)."""
    authorize = AsyncMock(side_effect=ForbiddenError(detail="denied"))
    monkeypatch.setattr("app.mcp.security.authorize_workspace", authorize)
    server = create_mcp_server()
    tool_map = {t.name: t.fn for t in await server.list_tools()}

    with pytest.raises(ForbiddenError):
        await tool_map[tool](workspace_id=202, **kwargs)

    authorize.assert_awaited_once()
    assert authorize.await_args.args[1] == 202
    assert authorize.await_args.kwargs == {"required_scope": "mcp:read", "tool": tool}


@pytest.mark.anyio
@pytest.mark.parametrize(
    "tool", ["list_recent_changes", "get_weight_history", "list_medication_events"]
)
@pytest.mark.parametrize("page", [{"limit": 101}, {"limit": 0}, {"limit": -3}, {"offset": -1}])
async def test_spec_103_paginated_tools_cap_page_size(monkeypatch, tool, page):
    authorize = AsyncMock(return_value=101)
    monkeypatch.setattr("app.mcp.security.authorize_workspace", authorize)
    server = create_mcp_server()
    tool_map = {t.name: t.fn for t in await server.list_tools()}

    with pytest.raises(ValidationError):
        await tool_map[tool](workspace_id=202, **page)
    authorize.assert_not_awaited()


@pytest.mark.anyio
async def test_spec_103_input_validation_happens_before_authorization(monkeypatch):
    authorize = AsyncMock(return_value=101)
    monkeypatch.setattr("app.mcp.security.authorize_workspace", authorize)
    server = create_mcp_server()
    tool_map = {t.name: t.fn for t in await server.list_tools()}

    oversize = [{"symbol": f"S{i}", "quantity": "1"} for i in range(501)]
    res = await tool_map["reconcile_holdings"](workspace_id=202, external_list=oversize)
    assert res["status"] == "error" and "500" in res["message"]
    res = await tool_map["get_performance"](workspace_id=202, period="forever")
    assert res["status"] == "error"
    res = await tool_map["get_weight_history"](workspace_id=202, start="not-a-date")
    assert res["status"] == "error"
    res = await tool_map["list_recent_changes"](workspace_id=202, until="not-a-date")
    assert res["status"] == "error"
    res = await tool_map["list_medication_events"](workspace_id=202, status="bogus")
    assert res["status"] == "error"
    authorize.assert_not_awaited()


@pytest.mark.anyio
async def test_mcp_merge_companies_preview_and_confirm(monkeypatch):
    """merge_companies: unconfirmed preview writes nothing; confirmed merges and audits."""
    server = create_mcp_server()
    tools = {t.name: t.fn for t in await server.list_tools()}
    tool = tools["merge_companies"]
    monkeypatch.setattr("app.mcp.security.authorize_workspace", AsyncMock(return_value=101))

    keep_public_id = str(uuid.uuid4())
    drop_public_id = str(uuid.uuid4())

    class FakeCompany:
        def __init__(self, public_id, name, ticker, isin, sector, workspace_id):
            self.id = 1
            self.public_id = public_id
            self.name = name
            self.ticker = ticker
            self.isin = isin
            self.sector = sector
            self.workspace_id = workspace_id

    class FakeCompanyRepo:
        async def get_by_public_id(self, workspace_id, public_id):
            if str(public_id) == keep_public_id:
                return FakeCompany(keep_public_id, "Old Name", "OLD", None, None, workspace_id)
            if str(public_id) == drop_public_id:
                return FakeCompany(
                    drop_public_id, "Drop Name", "DROP", "US0000000001", None, workspace_id
                )
            return None

    class FakeInstrumentRepo:
        async def get_by_company(self, workspace_id, company_id):
            return []

    class FakeMergeService:
        def __init__(self) -> None:
            self.company_repo = FakeCompanyRepo()
            self.instrument_repo = FakeInstrumentRepo()

        async def merge_companies(self, workspace_id, keep_id, drop_id, *, actor_id):
            assert actor_id == 101
            return {
                "company_id": 1,
                "company_public_id": keep_public_id,
                "changed": True,
                "before": {
                    "keep": {
                        "company_public_id": keep_public_id,
                        "name": "Old Name",
                        "ticker": "OLD",
                        "isin": None,
                        "sector": None,
                    },
                    "drop": {
                        "company_public_id": drop_public_id,
                        "name": "Drop Name",
                        "ticker": "DROP",
                        "isin": "US0000000001",
                        "sector": None,
                    },
                },
                "after": {
                    "keep": {
                        "company_public_id": keep_public_id,
                        "name": "Old Name",
                        "ticker": "OLD",
                        "isin": "US0000000001",
                        "sector": None,
                    },
                    "drop": {
                        "company_public_id": drop_public_id,
                        "name": "Drop Name",
                        "ticker": "DROP",
                        "isin": "US0000000001",
                        "sector": None,
                        "retired": True,
                    },
                },
                "changed_fields": ["isin"],
                "summary": {
                    "instruments_repointed": 0,
                    "constituent_rows_repointed": 0,
                    "constituent_weights_summed": 0,
                    "drop_retired": True,
                },
            }

    monkeypatch.setattr(
        "app.mcp.tools.research.CompanyMergeService",
        lambda session, company_repo, instrument_repo, constituent_repo: FakeMergeService(),
    )

    preview = await tool(
        workspace_id=202,
        keep_company_public_id=keep_public_id,
        drop_company_public_id=drop_public_id,
        confirmed=False,
    )
    assert preview["status"] == "needs_confirmation"
    assert preview["needs_confirmation"] is True
    assert preview["keep"]["name"] == "Old Name"
    assert preview["drop"]["isin"] == "US0000000001"

    res = await tool(
        workspace_id=202,
        keep_company_public_id=keep_public_id,
        drop_company_public_id=drop_public_id,
        confirmed=True,
    )
    assert res["status"] == "success", res
    assert res["changed"] is True
    assert res["before"]["keep"]["name"] == "Old Name"
    assert res["before"]["drop"]["isin"] == "US0000000001"
    assert res["after"]["keep"]["isin"] == "US0000000001"
    assert res["after"]["drop"]["retired"] is True
    assert res["summary"]["drop_retired"] is True
    assert "drop retired" in res["summary_text"]


@pytest.mark.anyio
async def test_mcp_set_instrument_price_preview_and_confirm(monkeypatch):
    """set_instrument_price: preview writes nothing; confirmed upserts and audits."""
    server = create_mcp_server()
    tools = {t.name: t.fn for t in await server.list_tools()}
    tool = tools["set_instrument_price"]
    monkeypatch.setattr("app.mcp.security.authorize_workspace", AsyncMock(return_value=101))

    holding = SimpleNamespace(id=9, public_id=uuid.uuid4(), symbol="TEST", currency="USD")
    logs: list = []

    class FakeAuditLogger:
        def __init__(self, session) -> None:
            pass

        async def log(self, **kwargs) -> None:
            logs.append(kwargs)

    class FakePriceRepo:
        upserted = None

        def __init__(self, session) -> None:
            pass

        async def latest_price_on_or_before(self, *args, **kwargs):
            return None

        async def upsert_price(
            self, workspace_id, holding_id, price_date, unit_price, source="manual"
        ):
            FakePriceRepo.upserted = (holding_id, price_date, unit_price, source)

    class FakeSnapshotRepo:
        deleted = None

        def __init__(self, session) -> None:
            pass

        async def delete_for_date(self, workspace_id, snapshot_date):
            FakeSnapshotRepo.deleted = snapshot_date

    class FakeHoldingRepo:
        def __init__(self, session) -> None:
            pass

        async def get_by_public_id(self, workspace_id, public_id):
            return holding

    monkeypatch.setattr("app.mcp.tools.portfolio.HoldingRepository", FakeHoldingRepo)
    monkeypatch.setattr("app.mcp.tools.portfolio.HoldingPriceRepository", FakePriceRepo)
    monkeypatch.setattr("app.mcp.tools.portfolio.PortfolioSnapshotRepository", FakeSnapshotRepo)
    monkeypatch.setattr("app.mcp.tools.portfolio.AuditLogger", FakeAuditLogger)

    holding_public_id = str(holding.public_id)

    preview = await tool(
        workspace_id=202,
        holding_public_id=holding_public_id,
        price_date="2026-11-09",
        unit_price="123.45",
        source="manual",
        confirmed=False,
    )
    assert preview["status"] == "needs_confirmation"
    assert preview["needs_confirmation"] is True
    assert FakePriceRepo.upserted is None

    res = await tool(
        workspace_id=202,
        holding_public_id=holding_public_id,
        price_date="2026-11-09",
        unit_price="123.45",
        confirmed=True,
    )
    assert res["status"] == "success", res
    assert res["changed"] is False
    assert res["unit_price"] == "123.45"
    assert res["source"] == "manual"
    assert FakePriceRepo.upserted == (
        9,
        date(2026, 11, 9),
        Decimal("123.45"),
        "manual",
    )
    # A non-today price does not invalidate today's snapshot.
    assert FakeSnapshotRepo.deleted is None
    # No row existed for 2026-11-09, so this is a create (before = null).
    assert logs and logs[0]["action"] == "create"
    assert logs[0]["entity_type"] == "holding_price"
    assert logs[0]["details"]["before"] is None
    assert logs[0]["details"]["after"] == "123.45"
    assert logs[0]["details"]["changed_fields"] == ["unit_price"]

    # Bad input is rejected before any write.
    FakePriceRepo.upserted = None
    bad = await tool(
        workspace_id=202,
        holding_public_id=holding_public_id,
        price_date="2026-11-09",
        unit_price="not-a-price",
        confirmed=True,
    )
    assert bad["status"] == "error"
    assert FakePriceRepo.upserted is None


@pytest.mark.anyio
async def test_mcp_set_instrument_price_audit_changed_fields(monkeypatch):
    """set_instrument_price confirmed path records changed_fields in the audit detail.

    Regression test: a confirmed call without ``changed_fields`` used to fail
    with ``Missing required audit detail key: changed_fields``.
    """
    server = create_mcp_server()
    tools = {t.name: t.fn for t in await server.list_tools()}
    tool = tools["set_instrument_price"]
    monkeypatch.setattr("app.mcp.security.authorize_workspace", AsyncMock(return_value=101))

    holding = SimpleNamespace(id=9, public_id=uuid.uuid4(), symbol="TEST", currency="USD")
    logs: list = []

    class FakeAuditLogger:
        def __init__(self, session) -> None:
            pass

        async def log(self, **kwargs) -> None:
            logs.append(kwargs)

    class ExistingPrice:
        unit_price = Decimal("100.00")
        price_date = date(2026, 11, 9)

    class FakePriceRepo:
        existing_price = None

        def __init__(self, session) -> None:
            pass

        async def latest_price_on_or_before(self, *args, **kwargs):
            return self.existing_price

        async def upsert_price(
            self, workspace_id, holding_id, price_date, unit_price, source="manual"
        ):
            pass

    class FakeSnapshotRepo:
        def __init__(self, session) -> None:
            pass

        async def delete_for_date(self, workspace_id, snapshot_date):
            pass

    class FakeHoldingRepo:
        def __init__(self, session) -> None:
            pass

        async def get_by_public_id(self, workspace_id, public_id):
            return holding

    monkeypatch.setattr("app.mcp.tools.portfolio.HoldingRepository", FakeHoldingRepo)
    monkeypatch.setattr("app.mcp.tools.portfolio.HoldingPriceRepository", FakePriceRepo)
    monkeypatch.setattr("app.mcp.tools.portfolio.PortfolioSnapshotRepository", FakeSnapshotRepo)
    monkeypatch.setattr("app.mcp.tools.portfolio.AuditLogger", FakeAuditLogger)

    holding_public_id = str(holding.public_id)
    common = {
        "workspace_id": 202,
        "holding_public_id": holding_public_id,
        "price_date": "2026-11-09",
        "confirmed": True,
    }

    # New price row: changed_fields lists unit_price.
    FakePriceRepo.existing_price = None
    res = await tool(unit_price="123.45", source="manual", **common)
    assert res["status"] == "success", res
    assert logs[0]["action"] == "create"
    assert logs[0]["details"]["changed_fields"] == ["unit_price"]
    assert logs[0]["details"]["before"] is None
    assert logs[0]["details"]["after"] == "123.45"

    # Re-setting the same price: nothing changed.
    FakePriceRepo.existing_price = ExistingPrice()
    ExistingPrice.unit_price = Decimal("123.45")
    logs.clear()
    res = await tool(unit_price="123.45", source="manual", **common)
    assert res["status"] == "success", res
    assert res["changed"] is False
    assert logs[0]["action"] == "update"
    assert logs[0]["details"]["changed_fields"] == []

    # Same numeric value, different scale: stored "93.947800" (6 dp),
    # input "93.9478". String comparison would falsely flag unit_price.
    ExistingPrice.unit_price = Decimal("93.947800")
    logs.clear()
    res = await tool(unit_price="93.9478", source="manual", **common)
    assert res["status"] == "success", res
    assert res["changed"] is False
    assert logs[0]["action"] == "update"
    assert logs[0]["details"]["changed_fields"] == []
    assert logs[0]["details"]["before"] == "93.947800"
    assert logs[0]["details"]["after"] == "93.947800"

    # Price changed on an existing row: changed_fields records unit_price.
    ExistingPrice.unit_price = Decimal("100.00")
    logs.clear()
    res = await tool(unit_price="93.9478", source="indmoney-nav", **common)
    assert res["status"] == "success", res
    assert logs[0]["action"] == "update"
    assert logs[0]["details"]["changed_fields"] == ["unit_price"]
    assert logs[0]["details"]["before"] == "100.00"
    assert logs[0]["details"]["after"] == "93.9478"
