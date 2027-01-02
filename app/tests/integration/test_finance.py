import uuid
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.auth.models import User
from app.config import settings
from app.core.database import postgres
from app.finance.models import Account, CapitalTransfer, FxRate, TransferModule
from app.investing.models import CashBalance
from app.mcp.tools.workspace import _load_workspace_reference_data
from app.platform.models import WorkspaceMembership
from app.spending.models import SpendingCategory, SpendingTransaction, TransactionType


async def _register_and_login(
    client: AsyncClient, *, email: str, username: str, password: str
) -> None:
    register_res = await client.post(
        "/v1/auth/register",
        json={"email": email, "username": username, "password": password},
    )
    assert register_res.status_code == 200
    login_res = await client.post(
        "/v1/auth/login",
        data={"username": username, "password": password},
    )
    assert login_res.status_code == 200


@pytest.mark.asyncio
async def test_finance_currencies_bootstrap_and_account_crud(client: AsyncClient):
    await _register_and_login(
        client,
        email="finance-e2e@example.com",
        username="finance-e2e",
        password="TestPass123!",
    )

    currencies_res = await client.get("/v1/finance/currencies")
    assert currencies_res.status_code == 200
    currencies = currencies_res.json()
    assert [currency["code"] for currency in currencies] == ["GBP", "INR", "USD"]

    create_res = await client.post(
        "/v1/finance/accounts",
        json={
            "name": "Primary Brokerage",
            "account_type": "brokerage",
            "default_currency_code": "usd",
        },
    )
    assert create_res.status_code == 201
    account = create_res.json()
    assert account["name"] == "Primary Brokerage"
    assert account["account_type"] == "brokerage"
    assert account["default_currency_code"] == "USD"

    list_res = await client.get("/v1/finance/accounts")
    assert list_res.status_code == 200
    listed = list_res.json()
    assert listed["total"] == 1
    assert listed["items"][0]["public_id"] == account["public_id"]

    update_res = await client.patch(
        f"/v1/finance/accounts/{account['public_id']}",
        json={
            "name": "Retirement Brokerage",
            "account_type": "wallet",
            "default_currency_code": "inr",
        },
    )
    assert update_res.status_code == 200
    updated = update_res.json()
    assert updated["name"] == "Retirement Brokerage"
    assert updated["account_type"] == "wallet"
    assert updated["default_currency_code"] == "INR"

    delete_res = await client.delete(f"/v1/finance/accounts/{account['public_id']}")
    assert delete_res.status_code == 204

    list_after_delete = await client.get("/v1/finance/accounts")
    assert list_after_delete.status_code == 200
    assert list_after_delete.json()["total"] == 0


@pytest.mark.asyncio
async def test_finance_account_validation_and_workspace_isolation(client: AsyncClient):
    await _register_and_login(
        client,
        email="finance-iso-a@example.com",
        username="finance-iso-a",
        password="TestPass123!",
    )

    create_res = await client.post(
        "/v1/finance/accounts",
        json={
            "name": "A-Brokerage",
            "account_type": "brokerage",
            "default_currency_code": "USD",
        },
    )
    assert create_res.status_code == 201
    account_id = create_res.json()["public_id"]

    duplicate_res = await client.post(
        "/v1/finance/accounts",
        json={
            "name": "A-Brokerage",
            "account_type": "brokerage",
            "default_currency_code": "USD",
        },
    )
    assert duplicate_res.status_code == 409
    assert duplicate_res.headers["content-type"].startswith("application/problem+json")

    invalid_currency_res = await client.post(
        "/v1/finance/accounts",
        json={
            "name": "Bad Currency Account",
            "account_type": "bank",
            "default_currency_code": "EUR",
        },
    )
    assert invalid_currency_res.status_code == 422
    assert invalid_currency_res.headers["content-type"].startswith("application/problem+json")

    await client.post("/v1/auth/logout")
    await _register_and_login(
        client,
        email="finance-iso-b@example.com",
        username="finance-iso-b",
        password="TestPass123!",
    )

    list_res = await client.get("/v1/finance/accounts")
    assert list_res.status_code == 200
    assert list_res.json()["items"] == []

    patch_res = await client.patch(
        f"/v1/finance/accounts/{account_id}",
        json={"name": "Should Not Work"},
    )
    assert patch_res.status_code == 404

    delete_res = await client.delete(f"/v1/finance/accounts/{account_id}")
    assert delete_res.status_code == 404


@pytest.mark.asyncio
async def test_finance_user_override_currency_validation(client: AsyncClient):
    await _register_and_login(
        client,
        email="finance-user-override-validation@example.com",
        username="finance-user-override-validation",
        password="TestPass123!",
    )

    update_user_setting = await client.patch(
        "/v1/finance/settings/user",
        json={"reporting_currency_override_code": "EUR"},
    )
    assert update_user_setting.status_code == 422
    assert update_user_setting.json()["code"] == "validation_error"


@pytest.mark.asyncio
async def test_finance_account_delete_rejected_when_in_use(client: AsyncClient):
    await _register_and_login(
        client,
        email="finance-delete-guard@example.com",
        username="finance-delete-guard",
        password="TestPass123!",
    )

    category_res = await client.get("/v1/spending/categories")
    assert category_res.status_code == 200
    category_id = category_res.json()["items"][0]["public_id"]

    account_res = await client.post(
        "/v1/finance/accounts",
        json={
            "name": "Wallet In Use",
            "account_type": "wallet",
            "default_currency_code": "USD",
        },
    )
    assert account_res.status_code == 201
    account_id = account_res.json()["public_id"]

    tx_res = await client.post(
        "/v1/spending/transactions",
        json={
            "amount": "12.00",
            "type": "expense",
            "category_id": category_id,
            "account_id": account_id,
            "occurred_at": datetime.now(UTC).isoformat(),
            "description": "coffee",
        },
    )
    assert tx_res.status_code == 201

    delete_res = await client.delete(f"/v1/finance/accounts/{account_id}")
    assert delete_res.status_code == 409
    assert "cannot be deleted" in delete_res.json()["detail"]


@pytest.mark.asyncio
async def test_finance_settings_fx_and_transfers_flow(client: AsyncClient):
    await _register_and_login(
        client,
        email="finance-transfer@example.com",
        username="finance-transfer",
        password="TestPass123!",
    )

    from_account = await client.post(
        "/v1/finance/accounts",
        json={
            "name": "Budget Bank",
            "account_type": "bank",
            "default_currency_code": "USD",
        },
    )
    assert from_account.status_code == 201
    to_account = await client.post(
        "/v1/finance/accounts",
        json={
            "name": "Global Brokerage",
            "account_type": "brokerage",
            "default_currency_code": "GBP",
        },
    )
    assert to_account.status_code == 201

    setting_res = await client.patch(
        "/v1/finance/settings",
        json={
            "reporting_currency_code": "USD",
            "currency_display_preference": "code",
        },
    )
    assert setting_res.status_code == 200
    assert setting_res.json()["reporting_currency_code"] == "USD"
    assert setting_res.json()["currency_display_preference"] == "code"

    user_setting_res = await client.get("/v1/finance/settings/user")
    assert user_setting_res.status_code == 200
    user_setting_body = user_setting_res.json()
    assert user_setting_body["workspace_reporting_currency_code"] == "USD"
    assert user_setting_body["workspace_currency_display_preference"] == "code"
    assert user_setting_body["effective_reporting_currency_code"] == "USD"
    assert user_setting_body["effective_currency_display_preference"] == "code"
    assert user_setting_body["reporting_currency_override_code"] is None
    assert user_setting_body["currency_display_preference_override"] is None

    update_user_setting = await client.patch(
        "/v1/finance/settings/user",
        json={
            "reporting_currency_override_code": "INR",
            "currency_display_preference_override": "symbol",
        },
    )
    assert update_user_setting.status_code == 200
    updated_user_setting_body = update_user_setting.json()
    assert updated_user_setting_body["reporting_currency_override_code"] == "INR"
    assert updated_user_setting_body["effective_reporting_currency_code"] == "INR"
    assert updated_user_setting_body["currency_display_preference_override"] == "symbol"
    assert updated_user_setting_body["effective_currency_display_preference"] == "symbol"

    clear_user_override = await client.patch(
        "/v1/finance/settings/user",
        json={
            "reporting_currency_override_code": None,
            "currency_display_preference_override": None,
        },
    )
    assert clear_user_override.status_code == 200
    cleared_body = clear_user_override.json()
    assert cleared_body["reporting_currency_override_code"] is None
    assert cleared_body["currency_display_preference_override"] is None
    assert cleared_body["effective_reporting_currency_code"] == "USD"
    assert cleared_body["effective_currency_display_preference"] == "code"

    fx_upsert = await client.post(
        "/v1/finance/fx-rates",
        json={
            "base_currency_code": "GBP",
            "quote_currency_code": "USD",
            "rate": "1.2500000000",
            "as_of": datetime.now(UTC).isoformat(),
            "fetched_at": datetime.now(UTC).isoformat(),
            "source": "test-seed",
        },
    )
    assert fx_upsert.status_code == 405

    fx_get = await client.get("/v1/finance/fx-rates", params={"base": "GBP", "quote": "USD"})
    assert fx_get.status_code == 404

    transfer_res = await client.post(
        "/v1/finance/transfers",
        json={
            "from_module": "spending",
            "to_module": "investing",
            "from_account_id": from_account.json()["public_id"],
            "to_account_id": to_account.json()["public_id"],
            "from_currency_code": "USD",
            "to_currency_code": "GBP",
            "gross_amount": "1000.00",
            "fx_rate_used": "0.8000000000",
            "fx_fee_amount": "5.00",
            "platform_fee_amount": "2.00",
            "tax_amount": "1.00",
            "net_amount_received": "792.00",
            "occurred_at": datetime.now(UTC).isoformat(),
            "notes": "Initial transfer",
        },
    )
    assert transfer_res.status_code == 201
    transfer_body = transfer_res.json()
    transfer_id = transfer_body["public_id"]
    assert transfer_body["from_account_public_id"] == from_account.json()["public_id"]
    assert transfer_body["to_account_public_id"] == to_account.json()["public_id"]
    assert transfer_body["from_account_name"] == "Budget Bank"
    assert transfer_body["to_account_name"] == "Global Brokerage"
    assert transfer_body["from_account_type"] == "bank"
    assert transfer_body["to_account_type"] == "brokerage"

    list_transfers = await client.get("/v1/finance/transfers")
    assert list_transfers.status_code == 200
    list_body = list_transfers.json()
    assert list_body["total"] == 1
    assert list_body["items"][0]["from_account_name"] == "Budget Bank"
    assert list_body["items"][0]["to_account_name"] == "Global Brokerage"

    get_transfer = await client.get(f"/v1/finance/transfers/{transfer_id}")
    assert get_transfer.status_code == 200
    get_body = get_transfer.json()
    assert get_body["net_amount_received"] == "792.00"
    assert get_body["from_account_public_id"] == from_account.json()["public_id"]
    assert get_body["to_account_public_id"] == to_account.json()["public_id"]

    async with postgres.async_session_maker() as session:
        stored_transfer = (
            await session.execute(
                select(CapitalTransfer).where(CapitalTransfer.public_id == uuid.UUID(transfer_id))
            )
        ).scalar_one()
        assert isinstance(stored_transfer.gross_amount, Decimal)
        assert stored_transfer.gross_amount == Decimal("1000.00")
        assert isinstance(stored_transfer.fx_rate_used, Decimal)
        assert stored_transfer.fx_rate_used == Decimal("0.8000000000")
        assert isinstance(stored_transfer.net_amount_received, Decimal)
        assert stored_transfer.net_amount_received == Decimal("792.00")


@pytest.mark.asyncio
async def test_fx_rate_same_currency_check_constraint(override_database_url):
    # 1. Insert matching currency with rate != 1.0: should fail due to DB constraint
    async with postgres.async_session_maker() as session:
        bad_rate = FxRate(
            base_currency_code="USD",
            quote_currency_code="USD",
            rate=1.05,
            as_of=datetime.now(UTC),
            fetched_at=datetime.now(UTC),
            source="test-violator",
        )
        session.add(bad_rate)
        with pytest.raises(DBAPIError) as exc:
            await session.commit()
        assert "ck_fx_rates_same_currency_rate" in str(exc.value)
        await session.rollback()

    # 2. Insert matching currency with rate == 1.0: should succeed
    async with postgres.async_session_maker() as session:
        good_rate = FxRate(
            base_currency_code="USD",
            quote_currency_code="USD",
            rate=1.0,
            as_of=datetime.now(UTC),
            fetched_at=datetime.now(UTC),
            source="test-good",
        )
        session.add(good_rate)
        await session.commit()

        # Clean up
        await session.delete(good_rate)
        await session.commit()


@pytest.mark.asyncio
async def test_transfer_arithmetic_validation_failure(client: AsyncClient):
    await _register_and_login(
        client,
        email="finance-transfer-err@example.com",
        username="finance-transfer-err",
        password="TestPass123!",
    )

    from_account = await client.post(
        "/v1/finance/accounts",
        json={
            "name": "Budget Bank",
            "account_type": "bank",
            "default_currency_code": "USD",
        },
    )
    assert from_account.status_code == 201
    to_account = await client.post(
        "/v1/finance/accounts",
        json={
            "name": "Global Brokerage",
            "account_type": "brokerage",
            "default_currency_code": "GBP",
        },
    )
    assert to_account.status_code == 201

    # Inconsistent arithmetic: gross=1000, rate=0.8 (converted=800), fees=8.0, but net=700 (should be 792)
    transfer_res = await client.post(
        "/v1/finance/transfers",
        json={
            "from_module": "spending",
            "to_module": "investing",
            "from_account_id": from_account.json()["public_id"],
            "to_account_id": to_account.json()["public_id"],
            "from_currency_code": "USD",
            "to_currency_code": "GBP",
            "gross_amount": "1000.00",
            "fx_rate_used": "0.8000000000",
            "fx_fee_amount": "5.00",
            "platform_fee_amount": "2.00",
            "tax_amount": "1.00",
            "net_amount_received": "700.00",
            "occurred_at": datetime.now(UTC).isoformat(),
            "notes": "Invalid transfer",
        },
    )
    assert transfer_res.status_code == 422
    assert "Transfer arithmetic inconsistent" in transfer_res.json()["detail"]


@pytest.mark.asyncio
async def test_spending_transaction_account_fk_is_tenant_safe(client: AsyncClient):
    await _register_and_login(
        client,
        email="finance-db-safe-a@example.com",
        username="finance-db-safe-a",
        password="TestPass123!",
    )
    account_res = await client.post(
        "/v1/finance/accounts",
        json={
            "name": "A Wallet",
            "account_type": "wallet",
            "default_currency_code": "USD",
        },
    )
    assert account_res.status_code == 201
    account_public_id = uuid.UUID(account_res.json()["public_id"])

    await client.post("/v1/auth/logout")
    await _register_and_login(
        client,
        email="finance-db-safe-b@example.com",
        username="finance-db-safe-b",
        password="TestPass123!",
    )
    categories_res = await client.get("/v1/spending/categories")
    assert categories_res.status_code == 200
    b_category_public_id = uuid.UUID(categories_res.json()["items"][0]["public_id"])

    async with postgres.async_session_maker() as session:
        a_account = (
            await session.execute(select(Account).where(Account.public_id == account_public_id))
        ).scalar_one()
        b_category = (
            await session.execute(
                select(SpendingCategory).where(SpendingCategory.public_id == b_category_public_id)
            )
        ).scalar_one()
        b_user = (
            await session.execute(select(User).where(User.username == "finance-db-safe-b"))
        ).scalar_one()

        session.add(
            SpendingTransaction(
                workspace_id=b_category.workspace_id,
                user_id=b_user.id,
                category_id=b_category.id,
                account_id=a_account.id,
                amount=Decimal("12.00"),
                type=TransactionType.expense,
                occurred_at=datetime.now(UTC),
                description="direct cross-workspace account link",
            )
        )

        with pytest.raises(IntegrityError):
            await session.commit()
        await session.rollback()


@pytest.mark.asyncio
async def test_capital_transfer_account_fks_are_tenant_safe(client: AsyncClient):
    await _register_and_login(
        client,
        email="finance-transfer-db-safe-a@example.com",
        username="finance-transfer-db-safe-a",
        password="TestPass123!",
    )
    a_from_account_res = await client.post(
        "/v1/finance/accounts",
        json={
            "name": "A Bank",
            "account_type": "bank",
            "default_currency_code": "USD",
        },
    )
    assert a_from_account_res.status_code == 201
    a_from_account_public_id = uuid.UUID(a_from_account_res.json()["public_id"])

    await client.post("/v1/auth/logout")
    await _register_and_login(
        client,
        email="finance-transfer-db-safe-b@example.com",
        username="finance-transfer-db-safe-b",
        password="TestPass123!",
    )
    b_to_account_res = await client.post(
        "/v1/finance/accounts",
        json={
            "name": "B Brokerage",
            "account_type": "brokerage",
            "default_currency_code": "GBP",
        },
    )
    assert b_to_account_res.status_code == 201
    b_to_account_public_id = uuid.UUID(b_to_account_res.json()["public_id"])

    async with postgres.async_session_maker() as session:
        a_from_account = (
            await session.execute(
                select(Account).where(Account.public_id == a_from_account_public_id)
            )
        ).scalar_one()
        b_to_account = (
            await session.execute(
                select(Account).where(Account.public_id == b_to_account_public_id)
            )
        ).scalar_one()
        a_actor = (
            await session.execute(select(User).where(User.username == "finance-transfer-db-safe-a"))
        ).scalar_one()

        session.add(
            CapitalTransfer(
                workspace_id=a_from_account.workspace_id,
                actor_id=a_actor.id,
                from_module=TransferModule.spending,
                to_module=TransferModule.investing,
                from_account_id=a_from_account.id,
                to_account_id=b_to_account.id,
                from_currency_code="USD",
                to_currency_code="GBP",
                gross_amount=Decimal("1000.00"),
                fx_rate_used=Decimal("0.8000000000"),
                fx_fee_amount=Decimal("5.00"),
                platform_fee_amount=Decimal("2.00"),
                tax_amount=Decimal("1.00"),
                net_amount_received=Decimal("792.00"),
                occurred_at=datetime.now(UTC),
                notes="direct cross-workspace account link",
            )
        )

        with pytest.raises(IntegrityError):
            await session.commit()
        await session.rollback()


@pytest.mark.asyncio
async def test_transfer_same_currency_fx_rate_enforced(client: AsyncClient):
    await _register_and_login(
        client,
        email="same-curr-transfer@example.com",
        username="samecurrtransfer",
        password="TestPass123!",
    )
    from_account = await client.post(
        "/v1/finance/accounts",
        json={
            "name": "USD Wallet 1",
            "account_type": "wallet",
            "default_currency_code": "USD",
        },
    )
    assert from_account.status_code == 201
    to_account = await client.post(
        "/v1/finance/accounts",
        json={
            "name": "USD Wallet 2",
            "account_type": "wallet",
            "default_currency_code": "USD",
        },
    )
    assert to_account.status_code == 201

    # Same currency USD -> USD, but fx_rate_used = 1.05: should fail validation
    res = await client.post(
        "/v1/finance/transfers",
        json={
            "from_module": "spending",
            "to_module": "spending",
            "from_account_id": from_account.json()["public_id"],
            "to_account_id": to_account.json()["public_id"],
            "from_currency_code": "USD",
            "to_currency_code": "USD",
            "gross_amount": "100.00",
            "fx_rate_used": "1.0500000000",
            "fx_fee_amount": "0.00",
            "platform_fee_amount": "0.00",
            "tax_amount": "0.00",
            "net_amount_received": "105.00",
            "occurred_at": datetime.now(UTC).isoformat(),
            "notes": "Same currency transfer invalid rate",
        },
    )
    assert res.status_code == 422
    assert "FX rate must be 1.0 when transferring between the same currency" in res.json()["detail"]

    # Same currency USD -> USD, fx_rate_used = 1.0: should succeed
    res_ok = await client.post(
        "/v1/finance/transfers",
        json={
            "from_module": "spending",
            "to_module": "spending",
            "from_account_id": from_account.json()["public_id"],
            "to_account_id": to_account.json()["public_id"],
            "from_currency_code": "USD",
            "to_currency_code": "USD",
            "gross_amount": "100.00",
            "fx_rate_used": "1.0000000000",
            "fx_fee_amount": "0.00",
            "platform_fee_amount": "0.00",
            "tax_amount": "0.00",
            "net_amount_received": "100.00",
            "occurred_at": datetime.now(UTC).isoformat(),
            "notes": "Same currency transfer valid rate",
        },
    )
    assert res_ok.status_code == 201


@pytest.mark.asyncio
async def test_finance_account_delete_rejected_when_in_use_by_investing_cash(client: AsyncClient):
    await _register_and_login(
        client,
        email="finance-delete-investing@example.com",
        username="finance-delete-investing",
        password="TestPass123!",
    )

    account_res = await client.post(
        "/v1/finance/accounts",
        json={
            "name": "Wallet Cash Use",
            "account_type": "wallet",
            "default_currency_code": "USD",
        },
    )
    assert account_res.status_code == 201
    account_id = account_res.json()["public_id"]

    # spec-122: seed a legacy frozen CashBalance row directly to ensure FK
    # safety check still blocks hard-deleting an account with legacy rows.
    async with postgres.async_session_maker() as session:
        user = (
            await session.execute(
                select(User).where(User.email == "finance-delete-investing@example.com")
            )
        ).scalar_one()
        acct = (
            await session.execute(select(Account).where(Account.public_id == uuid.UUID(account_id)))
        ).scalar_one()
        session.add(
            CashBalance(
                workspace_id=acct.workspace_id,
                user_id=user.id,
                account_id=acct.id,
                balance=Decimal("250.00"),
                currency="USD",
                as_of=datetime.now(UTC),
                source_type="manual",
            )
        )
        await session.commit()

    # Attempt to delete the account
    delete_res = await client.delete(f"/v1/finance/accounts/{account_id}")
    assert delete_res.status_code == 409
    assert "cannot be deleted" in delete_res.json()["detail"]


async def _create_bank_and_brokerage(client: AsyncClient, *, suffix: str = "") -> tuple[str, str]:
    bank = await client.post(
        "/v1/finance/accounts",
        json={"name": f"Bank{suffix}", "account_type": "bank", "default_currency_code": "USD"},
    )
    assert bank.status_code == 201
    broker = await client.post(
        "/v1/finance/accounts",
        json={
            "name": f"Broker{suffix}",
            "account_type": "brokerage",
            "default_currency_code": "USD",
        },
    )
    assert broker.status_code == 201
    return bank.json()["public_id"], broker.json()["public_id"]


async def _create_investing_transfer(
    client: AsyncClient, *, from_id: str, to_id: str, amount: str = "1000.00"
) -> dict:
    res = await client.post(
        "/v1/finance/transfers",
        json={
            "from_module": "spending",
            "to_module": "investing",
            "from_account_id": from_id,
            "to_account_id": to_id,
            "from_currency_code": "USD",
            "to_currency_code": "USD",
            "gross_amount": amount,
            "net_amount_received": amount,
            "occurred_at": datetime.now(UTC).isoformat(),
            "notes": "seed",
        },
    )
    assert res.status_code == 201
    return res.json()


@pytest.mark.asyncio
async def test_delete_transfer_removes_transfer_and_cash_balance(client: AsyncClient):
    await _register_and_login(
        client,
        email="delete-transfer@example.com",
        username="delete-transfer",
        password="TestPass123!",
    )
    bank_id, broker_id = await _create_bank_and_brokerage(client, suffix="-del")
    transfer = await _create_investing_transfer(client, from_id=bank_id, to_id=broker_id)
    transfer_id = transfer["public_id"]

    # spec-122: transfers no longer write investing_cash_balances rows;
    # derived cash is reflected directly in /v1/investing/summary.
    assert await _broker_cash(client, broker_id) == "1000.00"

    delete_res = await client.delete(f"/v1/finance/transfers/{transfer_id}")
    assert delete_res.status_code == 204

    # Transfer should be gone
    get_res = await client.get(f"/v1/finance/transfers/{transfer_id}")
    assert get_res.status_code == 404

    # Derived cash drops back to 0.00 with zero snapshot rows written
    assert await _broker_cash(client, broker_id) == "0.00"
    cb_after = await client.get("/v1/investing/cash-balances")
    assert cb_after.status_code == 200
    assert cb_after.json()["total"] == 0


@pytest.mark.asyncio
async def test_delete_transfer_blocked_by_newer_cash_balance(client: AsyncClient):
    """spec-122: legacy snapshots no longer block deleting transfers."""
    await _register_and_login(
        client,
        email="delete-transfer-blocked@example.com",
        username="delete-transfer-blocked",
        password="TestPass123!",
    )
    bank_id, broker_id = await _create_bank_and_brokerage(client, suffix="-blk")
    transfer = await _create_investing_transfer(client, from_id=bank_id, to_id=broker_id)
    transfer_id = transfer["public_id"]

    await _place_buy(client, broker_id=broker_id)

    delete_res = await client.delete(f"/v1/finance/transfers/{transfer_id}")
    assert delete_res.status_code == 204
    assert await _broker_cash(client, broker_id) == "-100.00"


@pytest.mark.asyncio
async def test_delete_transfer_not_found(client: AsyncClient):
    await _register_and_login(
        client,
        email="delete-transfer-404@example.com",
        username="delete-transfer-404",
        password="TestPass123!",
    )
    res = await client.delete(f"/v1/finance/transfers/{uuid.uuid4()}")
    assert res.status_code == 404


@pytest.mark.asyncio
async def test_patch_transfer_notes_only_no_balance_change(client: AsyncClient):
    await _register_and_login(
        client,
        email="patch-transfer-notes@example.com",
        username="patch-transfer-notes",
        password="TestPass123!",
    )
    bank_id, broker_id = await _create_bank_and_brokerage(client, suffix="-notes")
    transfer = await _create_investing_transfer(client, from_id=bank_id, to_id=broker_id)
    transfer_id = transfer["public_id"]

    patch_res = await client.patch(
        f"/v1/finance/transfers/{transfer_id}",
        json={"notes": "corrected note"},
    )
    assert patch_res.status_code == 200
    assert patch_res.json()["notes"] == "corrected note"
    assert patch_res.json()["net_amount_received"] == "1000.00"

    # Cash balance should be unchanged (derived)
    assert await _broker_cash(client, broker_id) == "1000.00"


@pytest.mark.asyncio
async def test_patch_transfer_amount_updates_cash_balance(client: AsyncClient):
    await _register_and_login(
        client,
        email="patch-transfer-amount@example.com",
        username="patch-transfer-amount",
        password="TestPass123!",
    )
    bank_id, broker_id = await _create_bank_and_brokerage(client, suffix="-amt")
    transfer = await _create_investing_transfer(
        client, from_id=bank_id, to_id=broker_id, amount="500.00"
    )
    transfer_id = transfer["public_id"]

    patch_res = await client.patch(
        f"/v1/finance/transfers/{transfer_id}",
        json={"gross_amount": "800.00", "net_amount_received": "800.00"},
    )
    assert patch_res.status_code == 200
    assert patch_res.json()["net_amount_received"] == "800.00"

    assert await _broker_cash(client, broker_id) == "800.00"


@pytest.mark.asyncio
async def test_patch_transfer_to_account_moves_cash_balance(client: AsyncClient):
    await _register_and_login(
        client,
        email="patch-transfer-acct@example.com",
        username="patch-transfer-acct",
        password="TestPass123!",
    )
    bank_id, broker1_id = await _create_bank_and_brokerage(client, suffix="-acct1")
    broker2 = await client.post(
        "/v1/finance/accounts",
        json={
            "name": "Broker2-acct",
            "account_type": "brokerage",
            "default_currency_code": "USD",
        },
    )
    assert broker2.status_code == 201
    broker2_id = broker2.json()["public_id"]

    transfer = await _create_investing_transfer(client, from_id=bank_id, to_id=broker1_id)
    transfer_id = transfer["public_id"]

    patch_res = await client.patch(
        f"/v1/finance/transfers/{transfer_id}",
        json={"to_account_id": broker2_id},
    )
    assert patch_res.status_code == 200
    assert patch_res.json()["to_account_public_id"] == broker2_id

    # Derived cash moves to broker2, leaving broker1 at 0.00
    assert await _broker_cash(client, broker2_id) == "1000.00"
    assert await _broker_cash(client, broker1_id) == "0.00"


@pytest.mark.asyncio
async def test_patch_transfer_blocked_by_newer_cash_balance(client: AsyncClient):
    """spec-122: editing a transfer after later orders succeeds and recomputes cash."""
    await _register_and_login(
        client,
        email="patch-transfer-blk@example.com",
        username="patch-transfer-blk",
        password="TestPass123!",
    )
    bank_id, broker_id = await _create_bank_and_brokerage(client, suffix="-pblk")
    transfer = await _create_investing_transfer(client, from_id=bank_id, to_id=broker_id)
    transfer_id = transfer["public_id"]

    await _place_buy(client, broker_id=broker_id)

    patch_res = await client.patch(
        f"/v1/finance/transfers/{transfer_id}",
        json={"net_amount_received": "1200.00", "gross_amount": "1200.00"},
    )
    assert patch_res.status_code == 200
    assert await _broker_cash(client, broker_id) == "1100.00"


@pytest.mark.asyncio
async def test_patch_transfer_to_new_account_blocked_by_newer_snapshot_on_target(
    client: AsyncClient,
):
    """spec-122: moving a transfer to another brokerage account with existing
    activity succeeds and recomputes both accounts' derived balances."""
    await _register_and_login(
        client,
        email="patch-transfer-target-blk@example.com",
        username="patch-transfer-target-blk",
        password="TestPass123!",
    )
    bank_id, broker1_id = await _create_bank_and_brokerage(client, suffix="-tblk1")
    broker2 = await client.post(
        "/v1/finance/accounts",
        json={
            "name": "Broker2-tblk",
            "account_type": "brokerage",
            "default_currency_code": "USD",
            "opening_balance": "5000.00",
        },
    )
    assert broker2.status_code == 201
    broker2_id = broker2.json()["public_id"]

    transfer = await _create_investing_transfer(client, from_id=bank_id, to_id=broker1_id)
    transfer_id = transfer["public_id"]

    patch_res = await client.patch(
        f"/v1/finance/transfers/{transfer_id}",
        json={"to_account_id": broker2_id},
    )
    assert patch_res.status_code == 200
    assert await _broker_cash(client, broker1_id) == "0.00"
    assert await _broker_cash(client, broker2_id) == "6000.00"


@pytest.mark.asyncio
async def test_patch_transfer_from_account_not_blocked_when_from_side_unlinked(
    client: AsyncClient,
):
    """Regression test for a bug caught in PR #99's own review
    (PRRT_kwDORhelTM6Nxv4r / PRRT_kwDORhelTM6Nxv4u): the from_module="spending"
    side of a spending->investing transfer has no linked cash-balance
    snapshot (from_linked is None), so changing from_account_id to a
    *different* account must NOT be blocked just because that new account
    happens to have unrelated newer investing cash-balance snapshots --
    there is no snapshot chain on the spending side to protect."""
    await _register_and_login(
        client,
        email="patch-transfer-unlinked-from@example.com",
        username="patch-transfer-unlinked-from",
        password="TestPass123!",
    )
    bank1_id, broker_id = await _create_bank_and_brokerage(client, suffix="-ufrom1")
    bank2 = await client.post(
        "/v1/finance/accounts",
        json={"name": "Bank2-ufrom", "account_type": "bank", "default_currency_code": "USD"},
    )
    assert bank2.status_code == 201
    bank2_id = bank2.json()["public_id"]

    # from_module defaults to "spending" in _create_investing_transfer, so the
    # from-side never gets a linked InvestingCashBalance snapshot.
    transfer = await _create_investing_transfer(client, from_id=bank1_id, to_id=broker_id)
    transfer_id = transfer["public_id"]

    # bank2 has no cash-balance snapshots (bank accounts aren't investing
    # accounts), but even if some unrelated investing account did have newer
    # snapshots, moving the unlinked from-side must not be blocked by them.
    patch_res = await client.patch(
        f"/v1/finance/transfers/{transfer_id}",
        json={"from_account_id": bank2_id},
    )
    assert patch_res.status_code == 200, patch_res.text
    assert patch_res.json()["from_account_public_id"] == bank2_id


# ---------------------------------------------------------------------------
# spec-049: transfers OUT of a brokerage account (from_module == "investing")
# must also decrement the source account's cash-balance snapshot.
# ---------------------------------------------------------------------------


async def _create_outflow_transfer(
    client: AsyncClient, *, from_id: str, to_id: str, amount: str = "1000.00"
) -> dict:
    res = await client.post(
        "/v1/finance/transfers",
        json={
            "from_module": "investing",
            "to_module": "spending",
            "from_account_id": from_id,
            "to_account_id": to_id,
            "from_currency_code": "USD",
            "to_currency_code": "USD",
            "gross_amount": amount,
            "net_amount_received": amount,
            "occurred_at": datetime.now(UTC).isoformat(),
            "notes": "outflow",
        },
    )
    assert res.status_code == 201
    return res.json()


@pytest.mark.asyncio
async def test_create_outflow_transfer_decrements_brokerage_cash(client: AsyncClient):
    await _register_and_login(
        client,
        email="outflow-create@example.com",
        username="outflow-create",
        password="TestPass123!",
    )
    bank_id, broker_id = await _create_bank_and_brokerage(client, suffix="-out")

    # Seed the brokerage with 1000 via a to-investing transfer first.
    await _create_investing_transfer(client, from_id=bank_id, to_id=broker_id, amount="1000.00")

    # Now transfer 300 OUT of the brokerage back to the bank.
    await _create_outflow_transfer(client, from_id=broker_id, to_id=bank_id, amount="300.00")

    assert await _broker_cash(client, broker_id) == "700.00"


@pytest.mark.asyncio
async def test_delete_outflow_transfer_removes_from_side_cash_balance(client: AsyncClient):
    await _register_and_login(
        client,
        email="outflow-delete@example.com",
        username="outflow-delete",
        password="TestPass123!",
    )
    bank_id, broker_id = await _create_bank_and_brokerage(client, suffix="-outdel")
    await _create_investing_transfer(client, from_id=bank_id, to_id=broker_id, amount="1000.00")
    outflow = await _create_outflow_transfer(
        client, from_id=broker_id, to_id=bank_id, amount="300.00"
    )

    assert await _broker_cash(client, broker_id) == "700.00"

    delete_res = await client.delete(f"/v1/finance/transfers/{outflow['public_id']}")
    assert delete_res.status_code == 204

    assert await _broker_cash(client, broker_id) == "1000.00"


@pytest.mark.asyncio
async def test_delete_outflow_transfer_blocked_by_newer_cash_balance(client: AsyncClient):
    """spec-122: deleting an outflow transfer after a later order succeeds and recomputes cash."""
    await _register_and_login(
        client,
        email="outflow-delete-blk@example.com",
        username="outflow-delete-blk",
        password="TestPass123!",
    )
    bank_id, broker_id = await _create_bank_and_brokerage(client, suffix="-outdelblk")
    await _create_investing_transfer(client, from_id=bank_id, to_id=broker_id, amount="1000.00")
    outflow = await _create_outflow_transfer(
        client, from_id=broker_id, to_id=bank_id, amount="300.00"
    )
    await _place_buy(client, broker_id=broker_id)

    delete_res = await client.delete(f"/v1/finance/transfers/{outflow['public_id']}")
    assert delete_res.status_code == 204
    assert await _broker_cash(client, broker_id) == "900.00"


@pytest.mark.asyncio
async def test_patch_outflow_transfer_amount_updates_from_side_cash_balance(client: AsyncClient):
    await _register_and_login(
        client,
        email="outflow-patch@example.com",
        username="outflow-patch",
        password="TestPass123!",
    )
    bank_id, broker_id = await _create_bank_and_brokerage(client, suffix="-outpatch")
    await _create_investing_transfer(client, from_id=bank_id, to_id=broker_id, amount="1000.00")
    outflow = await _create_outflow_transfer(
        client, from_id=broker_id, to_id=bank_id, amount="300.00"
    )

    patch_res = await client.patch(
        f"/v1/finance/transfers/{outflow['public_id']}",
        json={"gross_amount": "500.00", "net_amount_received": "500.00"},
    )
    assert patch_res.status_code == 200

    assert await _broker_cash(client, broker_id) == "500.00"


@pytest.mark.asyncio
async def test_investing_to_investing_transfer_writes_two_snapshots(client: AsyncClient):
    """An investing-to-investing transfer triggers both the to-side and
    from-side branches, producing two CashBalance rows that share
    trigger_ref=transfer.public_id -- exercises get_by_trigger_ref_and_account
    disambiguation rather than the old single-row get_by_trigger_ref."""
    await _register_and_login(
        client,
        email="inv-to-inv@example.com",
        username="inv-to-inv",
        password="TestPass123!",
    )
    broker_a = await client.post(
        "/v1/finance/accounts",
        json={"name": "BrokerA", "account_type": "brokerage", "default_currency_code": "USD"},
    )
    broker_b = await client.post(
        "/v1/finance/accounts",
        json={"name": "BrokerB", "account_type": "brokerage", "default_currency_code": "USD"},
    )
    assert broker_a.status_code == 201 and broker_b.status_code == 201
    a_id, b_id = broker_a.json()["public_id"], broker_b.json()["public_id"]

    # Seed BrokerA with 1000 first.
    bank_id, _ = await _create_bank_and_brokerage(client, suffix="-i2ifund")
    await _create_investing_transfer(client, from_id=bank_id, to_id=a_id, amount="1000.00")

    transfer = await client.post(
        "/v1/finance/transfers",
        json={
            "from_module": "investing",
            "to_module": "investing",
            "from_account_id": a_id,
            "to_account_id": b_id,
            "from_currency_code": "USD",
            "to_currency_code": "USD",
            "gross_amount": "400.00",
            "net_amount_received": "400.00",
            "occurred_at": datetime.now(UTC).isoformat(),
        },
    )
    assert transfer.status_code == 201
    transfer_id = transfer.json()["public_id"]

    # spec-122: investing-to-investing transfer derives both sides without writing snapshots.
    assert await _broker_cash(client, a_id) == "600.00"  # 1000 - 400
    assert await _broker_cash(client, b_id) == "400.00"

    delete_res = await client.delete(f"/v1/finance/transfers/{transfer_id}")
    assert delete_res.status_code == 204

    assert await _broker_cash(client, a_id) == "1000.00"
    assert await _broker_cash(client, b_id) == "0.00"


@pytest.mark.asyncio
async def test_legacy_outflow_transfer_without_snapshot_is_unaffected(client: AsyncClient):
    """A transfer created before this fix (or any from_module='spending'
    transfer) has no from-side snapshot at all -- delete/update must treat
    that side as unmanaged (no-op), not error."""
    await _register_and_login(
        client,
        email="legacy-outflow@example.com",
        username="legacy-outflow",
        password="TestPass123!",
    )
    bank_id, _broker_id = await _create_bank_and_brokerage(client, suffix="-legacy")
    second_bank = await client.post(
        "/v1/finance/accounts",
        json={
            "name": "SecondBank-legacy",
            "account_type": "bank",
            "default_currency_code": "USD",
        },
    )
    assert second_bank.status_code == 201
    second_bank_id = second_bank.json()["public_id"]
    # A spending-to-spending transfer: neither side is ever snapshot-managed.
    transfer = await client.post(
        "/v1/finance/transfers",
        json={
            "from_module": "spending",
            "to_module": "spending",
            "from_account_id": bank_id,
            "to_account_id": second_bank_id,
            "from_currency_code": "USD",
            "to_currency_code": "USD",
            "gross_amount": "50.00",
            "net_amount_received": "50.00",
            "occurred_at": datetime.now(UTC).isoformat(),
        },
    )
    assert transfer.status_code == 201
    transfer_id = transfer.json()["public_id"]

    patch_res = await client.patch(
        f"/v1/finance/transfers/{transfer_id}",
        json={"gross_amount": "75.00", "net_amount_received": "75.00"},
    )
    assert patch_res.status_code == 200

    delete_res = await client.delete(f"/v1/finance/transfers/{transfer_id}")
    assert delete_res.status_code == 204


# ---------------------------------------------------------------------------
# Response cache (spec-087)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_net_worth_cache_hit_returns_stale_value(client: AsyncClient, enable_response_cache):
    await _register_and_login(
        client, email="nwcache1@example.com", username="nwcache1", password="TestPass123!"
    )

    first = await client.get("/v1/finance/net-worth")
    assert first.status_code == 200
    assert first.json()["spending_accounts"] == []

    create_res = await client.post(
        "/v1/finance/accounts",
        json={"name": "Wallet", "account_type": "wallet", "default_currency_code": "USD"},
    )
    assert create_res.status_code == 201

    # Within TTL, the cached (stale) value should still be served — new account not reflected.
    second = await client.get("/v1/finance/net-worth")
    assert second.status_code == 200
    assert second.json()["spending_accounts"] == []


@pytest.mark.asyncio
async def test_net_worth_cache_disabled_by_default_recomputes_live(client: AsyncClient):
    assert settings.ENABLE_RESPONSE_CACHE is False

    await _register_and_login(
        client, email="nwcache2@example.com", username="nwcache2", password="TestPass123!"
    )

    first = await client.get("/v1/finance/net-worth")
    assert first.status_code == 200
    assert first.json()["spending_accounts"] == []

    create_res = await client.post(
        "/v1/finance/accounts",
        json={"name": "Wallet", "account_type": "wallet", "default_currency_code": "USD"},
    )
    assert create_res.status_code == 201

    second = await client.get("/v1/finance/net-worth")
    assert second.status_code == 200
    assert len(second.json()["spending_accounts"]) == 1


@pytest.mark.asyncio
async def test_net_worth_cache_workspace_isolation(client: AsyncClient, enable_response_cache):
    await _register_and_login(
        client, email="nwcache_iso1@example.com", username="nwcache_iso1", password="TestPass123!"
    )
    create_res = await client.post(
        "/v1/finance/accounts",
        json={"name": "Wallet", "account_type": "wallet", "default_currency_code": "USD"},
    )
    assert create_res.status_code == 201
    ws1_net_worth = await client.get("/v1/finance/net-worth")
    assert ws1_net_worth.status_code == 200
    assert len(ws1_net_worth.json()["spending_accounts"]) == 1

    await client.post("/v1/auth/logout")
    await _register_and_login(
        client, email="nwcache_iso2@example.com", username="nwcache_iso2", password="TestPass123!"
    )

    ws2_net_worth = await client.get("/v1/finance/net-worth")
    assert ws2_net_worth.status_code == 200
    assert ws2_net_worth.json()["spending_accounts"] == []


# ---------------------------------------------------------------------------
# Historical data ingestion (spec-072): user FX rates + net-worth backfill
# ---------------------------------------------------------------------------


async def _workspace_id_for_username(username: str) -> int:
    async with postgres.async_session_maker() as session:
        user = (
            (await session.execute(select(User).where(User.username == username))).scalars().one()
        )
        membership = (
            (
                await session.execute(
                    select(WorkspaceMembership).where(WorkspaceMembership.user_id == user.id)
                )
            )
            .scalars()
            .first()
        )
        return membership.workspace_id


# --- Stale-snapshot guard: order/dividend snapshots must block transfer edits ---
# Cash snapshots are an append-only chain of absolute balances (each = prev + delta).
# Deleting or editing a mid-chain transfer snapshot leaves every later snapshot --
# and therefore the displayed brokerage cash -- unchanged. The guard must treat a
# later *order* snapshot (trigger_ref = order id) as blocking, not only manual ones.


async def _place_buy(client: AsyncClient, *, broker_id: str, qty: str = "1") -> None:
    res = await client.post(
        "/v1/investing/orders",
        json={
            "account_id": broker_id,
            "order_type": "buy",
            "symbol": "AAPL",
            "quantity": qty,
            "price_per_unit": "100.00",
            "currency": "USD",
            "occurred_at": datetime.now(UTC).isoformat(),
        },
    )
    assert res.status_code == 201, res.text


async def _broker_cash(client: AsyncClient, broker_id: str) -> str:
    res = await client.get("/v1/finance/net-worth")
    assert res.status_code == 200, res.text
    for item in res.json()["investing_accounts"]:
        if item["account_public_id"] == broker_id:
            return f"{Decimal(str(item['balance'])):.2f}"
    return "0.00"


@pytest.mark.asyncio
async def test_delete_inflow_transfer_blocked_by_later_order_snapshot(client: AsyncClient):
    """spec-122: deleting an inflow transfer after a later buy succeeds and recomputes cash."""
    await _register_and_login(
        client,
        email="del-in-order-blk@example.com",
        username="del-in-order-blk",
        password="TestPass123!",
    )
    bank_id, broker_id = await _create_bank_and_brokerage(client, suffix="-dio")
    transfer = await _create_investing_transfer(client, from_id=bank_id, to_id=broker_id)
    await _place_buy(client, broker_id=broker_id)  # 1000 -> 900
    assert await _broker_cash(client, broker_id) == "900.00"

    res = await client.delete(f"/v1/finance/transfers/{transfer['public_id']}")

    assert res.status_code == 204, res.text
    assert (await client.get(f"/v1/finance/transfers/{transfer['public_id']}")).status_code == 404
    assert await _broker_cash(client, broker_id) == "-100.00"


@pytest.mark.asyncio
async def test_patch_inflow_transfer_blocked_by_later_order_snapshot(client: AsyncClient):
    """spec-122: editing an inflow transfer after a later buy succeeds and recomputes cash."""
    await _register_and_login(
        client,
        email="patch-in-order-blk@example.com",
        username="patch-in-order-blk",
        password="TestPass123!",
    )
    bank_id, broker_id = await _create_bank_and_brokerage(client, suffix="-pio")
    transfer = await _create_investing_transfer(client, from_id=bank_id, to_id=broker_id)
    await _place_buy(client, broker_id=broker_id)

    res = await client.patch(
        f"/v1/finance/transfers/{transfer['public_id']}",
        json={"net_amount_received": "1200.00", "gross_amount": "1200.00"},
    )

    assert res.status_code == 200, res.text
    assert await _broker_cash(client, broker_id) == "1100.00"


@pytest.mark.asyncio
async def test_delete_outflow_transfer_blocked_by_later_order_snapshot(client: AsyncClient):
    """spec-122: deleting an outflow transfer after a later buy succeeds and recomputes cash."""
    await _register_and_login(
        client,
        email="del-out-order-blk@example.com",
        username="del-out-order-blk",
        password="TestPass123!",
    )
    bank_id, broker_id = await _create_bank_and_brokerage(client, suffix="-doo")
    await _create_investing_transfer(client, from_id=bank_id, to_id=broker_id, amount="1000.00")
    outflow = await _create_outflow_transfer(
        client, from_id=broker_id, to_id=bank_id, amount="100.00"
    )
    await _place_buy(client, broker_id=broker_id)  # 900 -> 800
    assert await _broker_cash(client, broker_id) == "800.00"

    res = await client.delete(f"/v1/finance/transfers/{outflow['public_id']}")

    assert res.status_code == 204, res.text
    assert await _broker_cash(client, broker_id) == "900.00"


@pytest.mark.asyncio
async def test_patch_transfer_notes_only_allowed_after_later_order_snapshot(client: AsyncClient):
    await _register_and_login(
        client,
        email="notes-order@example.com",
        username="notes-order",
        password="TestPass123!",
    )
    bank_id, broker_id = await _create_bank_and_brokerage(client, suffix="-nto")
    transfer = await _create_investing_transfer(client, from_id=bank_id, to_id=broker_id)
    await _place_buy(client, broker_id=broker_id)

    res = await client.patch(
        f"/v1/finance/transfers/{transfer['public_id']}", json={"notes": "edited"}
    )

    assert res.status_code == 200, res.text
    assert await _broker_cash(client, broker_id) == "900.00"


@pytest.mark.asyncio
async def test_workspace_reference_data_loads_real_accounts(client: AsyncClient):
    """account_type is stored as a plain string column; the loader must not
    assume an Enum instance (regression: 'str' object has no attribute 'value')."""
    await _register_and_login(
        client,
        email="refdata@example.com",
        username="refdata",
        password="TestPass123!",
    )
    await _create_bank_and_brokerage(client, suffix="-ref")
    async with postgres.async_session_maker() as session:
        user = (
            await session.execute(select(User).where(User.email == "refdata@example.com"))
        ).scalar_one()
        membership = (
            (
                await session.execute(
                    select(WorkspaceMembership).where(WorkspaceMembership.user_id == user.id)
                )
            )
            .scalars()
            .first()
        )
        data = await _load_workspace_reference_data(session, membership.workspace_id, user.id)

    names = {a["name"]: a["account_type"] for a in data["accounts"]}
    assert names.get("Bank-ref") == "bank", names
