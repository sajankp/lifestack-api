import uuid
from datetime import UTC, datetime

from sqlalchemy.exc import IntegrityError

from app.core.audit import AuditLogger
from app.core.database import postgres
from app.core.exceptions import NotFoundError, ValidationError
from app.finance.repository import AccountRepository, CurrencyRepository
from app.finance.service import FxRateService, NetWorthService
from app.finance.statement_models import AccountStatement
from app.imports.demat_cas_import import (
    finalize_demat_cas_commit,
)
from app.imports.finance_account_statement_import import (
    commit_finance_account_statement_chunk,
    prepare_finance_account_statement_commit,
)
from app.imports.finance_fx_rates_import import (
    commit_finance_fx_rates_chunk,
)
from app.imports.finance_net_worth_history_import import (
    commit_finance_net_worth_history_chunk,
)
from app.imports.finance_transfers_import import (
    commit_finance_transfers_chunk,
)
from app.imports.investing_constituents_import import (
    commit_constituents_chunk,
    prepare_constituents_commit,
)
from app.imports.investing_dividends_import import (
    commit_investing_dividends_chunk,
)
from app.imports.investing_orders_import import (
    commit_investing_orders_chunk,
    rollback_investing_orders_import,
)
from app.imports.models import (
    ImportBatch,
    ImportModule,
    ImportStatus,
)
from app.imports.repository import ImportRepository
from app.imports.spending_import import (
    commit_spending_budgets_chunk,
    commit_spending_transactions_chunk,
)
from app.investing.order_service import InvestingOrderService
from app.investing.repository import (
    CashBalanceRepository,
    CompanyRepository,
    CorporateActionRepository,
    HoldingRepository,
    HoldingVerificationRepository,
    InstrumentRepository,
    InvestingOrderRepository,
    LotRepository,
)
from app.investing.service import DividendService, InstrumentService

try:
    import boto3  # type: ignore
except Exception:  # pragma: no cover
    boto3 = None


import sys


def _import_service_cls():
    facade = sys.modules.get("app.imports.service")
    if facade is not None and hasattr(facade, "ImportService"):
        return facade.ImportService
    raise RuntimeError("app.imports.service.ImportService is not loaded")


class ImportCommitMixin:
    async def start_commit(
        self,
        workspace_id: int,
        import_public_id: uuid.UUID,
    ) -> ImportBatch:
        batch = await self.repository.get_by_public_id(workspace_id, import_public_id)
        if not batch:
            raise NotFoundError(detail=f"Import batch with id {import_public_id} not found")
        if batch.module == ImportModule.investing_constituents:
            raise ValidationError(
                detail="This constituent CSV import is retired; no rows were committed. Use the MCP write tool."
            )
        if batch.status != ImportStatus.validated or batch.error_rows > 0:
            raise ValidationError(detail="Only fully validated imports can be committed")

        if not await self.repository.preview_rows_exist(batch.id):
            raise ValidationError(detail="No validated rows to commit")

        transitioned = await self.repository.begin_commit_transition(batch.id)
        if not transitioned:
            raise ValidationError(detail="Import is no longer in a committable state")
        batch.status = ImportStatus.committing
        batch.updated_at = datetime.now(UTC)
        return await self.repository.save_batch(batch)

    async def commit_batch(
        self,
        workspace_id: int,
        user_id: int,
        import_public_id: uuid.UUID,
        audit_logger: AuditLogger,
    ) -> tuple[ImportBatch, int, list[str]]:
        batch = await self.repository.get_by_public_id(workspace_id, import_public_id)
        if not batch:
            raise NotFoundError(detail=f"Import batch with id {import_public_id} not found")
        if batch.module == ImportModule.investing_constituents:
            raise ValidationError(
                detail="This constituent CSV import is retired; no rows were committed. Use the MCP write tool."
            )
        if batch.status != ImportStatus.committing:
            raise ValidationError(detail="Import is not in committing state")

        self._ensure_cache_session()

        inserted = 0
        auto_created_categories: list[str] = []
        demat_cas_report: list[dict] = []
        extra_json = None
        if batch.module in {
            ImportModule.investing_dividends,
            ImportModule.finance_fx_rates,
            ImportModule.finance_net_worth_history,
        }:
            extra_json = {"imported": 0, "updated": 0, "skipped": 0, "rejected": []}
        elif batch.module == ImportModule.finance_account_statement:
            extra_json = {"skipped": 0}
        account_statement: AccountStatement | None = None

        try:
            if batch.module == ImportModule.investing_constituents:
                company_cache = await prepare_constituents_commit(
                    self.session, self.repository, workspace_id, batch
                )
            elif batch.module == ImportModule.finance_account_statement:
                account_statement = await prepare_finance_account_statement_commit(
                    self.session, self.repository, workspace_id, batch
                )

            category_name_to_id = await self._category_maps(workspace_id)

            by_name, _by_public = category_name_to_id
            offset = 0
            while True:
                rows = await self.repository.iter_preview_rows_chunk(
                    batch.id, self.COMMIT_CHUNK_SIZE, offset
                )
                if not rows:
                    break

                if batch.module == ImportModule.spending_transactions:
                    inserted += await commit_spending_transactions_chunk(
                        self.session,
                        workspace_id,
                        user_id,
                        batch,
                        rows,
                        by_name,
                        auto_created_categories,
                    )
                elif batch.module == ImportModule.spending_budgets:
                    inserted += await commit_spending_budgets_chunk(
                        self.session, workspace_id, batch, rows
                    )
                elif batch.module in {
                    ImportModule.investing_orders,
                    ImportModule.investing_cams_cas,
                }:
                    if self.order_service is None:
                        raise ValidationError(
                            detail="Order service is not available for this import type"
                        )
                    inserted += await commit_investing_orders_chunk(
                        self.order_service, workspace_id, user_id, batch, rows, audit_logger
                    )
                elif batch.module == ImportModule.finance_transfers:
                    inserted += await commit_finance_transfers_chunk(
                        self.session,
                        self.order_service,
                        workspace_id,
                        user_id,
                        batch,
                        rows,
                        self._cash_balance_cache,
                    )
                elif batch.module == ImportModule.investing_demat_cas:
                    # Accumulated across chunks; the HoldingVerification row is
                    # built once, after the loop, from the full report — this
                    # is a single verification snapshot, not N inserted rows.
                    for row in rows:
                        demat_cas_report.append(row.payload_json)
                elif batch.module == ImportModule.investing_dividends:
                    if self.dividend_service is None:
                        raise ValidationError(detail="Dividend service is not available")
                    inserted_chunk, extra_chunk = await commit_investing_dividends_chunk(
                        self.dividend_service, workspace_id, user_id, batch, rows, audit_logger
                    )
                    inserted += inserted_chunk
                    if extra_json is not None:
                        extra_json["imported"] += extra_chunk.get("imported", 0)
                        extra_json["updated"] += extra_chunk.get("updated", 0)
                        extra_json["skipped"] += extra_chunk.get("skipped", 0)
                        extra_json["rejected"].extend(extra_chunk.get("rejected", []))
                elif batch.module == ImportModule.finance_fx_rates:
                    if self.fx_rate_service is None:
                        raise ValidationError(detail="FX rate service is not available")
                    inserted_chunk, extra_chunk = await commit_finance_fx_rates_chunk(
                        self.fx_rate_service, workspace_id, user_id, batch, rows
                    )
                    inserted += inserted_chunk
                    if extra_json is not None:
                        extra_json["imported"] += extra_chunk.get("imported", 0)
                        extra_json["updated"] += extra_chunk.get("updated", 0)
                        extra_json["skipped"] += extra_chunk.get("skipped", 0)
                        extra_json["rejected"].extend(extra_chunk.get("rejected", []))
                elif batch.module == ImportModule.finance_net_worth_history:
                    if self.net_worth_service is None:
                        raise ValidationError(detail="Net worth service is not available")
                    inserted_chunk, extra_chunk = await commit_finance_net_worth_history_chunk(
                        self.net_worth_service, workspace_id, user_id, batch, rows
                    )
                    inserted += inserted_chunk
                    if extra_json is not None:
                        extra_json["imported"] += extra_chunk.get("imported", 0)
                        extra_json["updated"] += extra_chunk.get("updated", 0)
                        extra_json["skipped"] += extra_chunk.get("skipped", 0)
                        extra_json["rejected"].extend(extra_chunk.get("rejected", []))
                elif batch.module == ImportModule.finance_account_statement:
                    if account_statement is None:
                        raise ValidationError(detail="Account statement was not prepared")
                    inserted_chunk, extra_chunk = await commit_finance_account_statement_chunk(
                        self.session,
                        workspace_id,
                        account_statement.account_id,
                        account_statement,
                        rows,
                    )
                    inserted += inserted_chunk
                    if extra_json is not None:
                        extra_json["skipped"] += extra_chunk.get("skipped", 0)
                else:  # ImportModule.investing_constituents
                    inserted += await commit_constituents_chunk(
                        self.session, workspace_id, rows, company_cache
                    )

                await self.session.flush()
                offset += self.COMMIT_CHUNK_SIZE

            if batch.module == ImportModule.investing_demat_cas:
                inserted = await finalize_demat_cas_commit(
                    self.session, workspace_id, batch, demat_cas_report
                )

            if extra_json is not None:
                batch.extra_json = extra_json

            batch.status = ImportStatus.completed
            batch.committed_at = datetime.now(UTC)
            batch.updated_at = datetime.now(UTC)
            await self.repository.save_batch(batch)
            await self.repository.clear_preview_rows(batch.id)

            await audit_logger.log(
                workspace_id=workspace_id,
                actor_id=user_id,
                action="import_committed",
                module="import",
                entity_type="import_batch",
                entity_id=batch.id,  # type: ignore[arg-type]
                details={
                    "entity_public_id": str(batch.public_id),
                    "before": {"status": self._enum_value(ImportStatus.validated)},
                    "after": {"status": self._enum_value(batch.status), "inserted_rows": inserted},
                    "changed_fields": ["status", "inserted_rows"],
                },
            )
        except Exception as e:
            await self.session.rollback()
            batch = await self.repository.get_by_public_id(workspace_id, import_public_id)
            if not batch:
                raise
            batch.status = ImportStatus.failed_commit
            batch.updated_at = datetime.now(UTC)
            if isinstance(e, ValidationError):
                batch.commit_error = e.detail
            elif isinstance(e, IntegrityError):
                batch.commit_error = f"Database conflict or integrity error: {e.orig}"
            else:
                batch.commit_error = str(e)
            await self.repository.save_batch(batch)
            await self.session.commit()
            if isinstance(e, IntegrityError):
                raise ValidationError(
                    detail=f"Database conflict or integrity error during import: {e.orig}"
                ) from e
            raise

        return batch, inserted, auto_created_categories

    async def list_batches(self, workspace_id: int, limit: int, offset: int):
        return await self.repository.list_batches(workspace_id, limit, offset)

    async def get_batch_with_errors(self, workspace_id: int, public_id: uuid.UUID):
        batch = await self.repository.get_by_public_id(workspace_id, public_id)
        if not batch:
            raise NotFoundError(detail=f"Import batch with id {public_id} not found")
        errors = await self.repository.list_errors(batch.id, limit=200)
        return batch, errors

    async def _rollback_investing_orders(
        self, workspace_id: int, user_id: int, import_batch_id: int
    ) -> int:
        """Roll back a committed investing-orders import.

        Thin delegator kept on the façade (rather than inlined at the call
        site) because it's exercised directly in unit tests
        (`test_import_order_rollback.py`). See
        `app/imports/investing_orders_import.py` for the implementation.
        """
        return await rollback_investing_orders_import(
            self.repository, self.order_service, workspace_id, user_id, import_batch_id
        )

    async def delete_batch(
        self,
        workspace_id: int,
        user_id: int,
        public_id: uuid.UUID,
        audit_logger: AuditLogger,
    ) -> None:
        """Delete an import batch and its associated data.

        Completed spending-transaction imports are rolled back before deletion.
        Other completed modules are blocked until their committed rows have source metadata.
        """
        batch = await self.repository.get_by_public_id(workspace_id, public_id)
        if not batch:
            raise NotFoundError(detail=f"Import batch with id {public_id} not found")
        if batch.id is None:
            raise ValidationError(detail="Import batch is not persisted and cannot be deleted")

        if batch.status == ImportStatus.committing:
            raise ValidationError(
                detail=(
                    f"Import batch with status '{batch.status}' cannot be deleted. "
                    "Wait for the import commit to finish before deleting it."
                )
            )
        if batch.status == ImportStatus.completed:
            if batch.module == ImportModule.spending_transactions:
                deleted_records = await self.repository.delete_spending_transactions_for_batch(
                    workspace_id, batch.id
                )
            elif batch.module == ImportModule.spending_budgets:
                deleted_records = await self.repository.delete_spending_budgets_for_batch(
                    workspace_id, batch.id
                )
            elif batch.module in {
                ImportModule.investing_orders,
                ImportModule.investing_cams_cas,
            }:
                deleted_records = await self._rollback_investing_orders(
                    workspace_id, user_id, batch.id
                )
            elif batch.module == ImportModule.finance_transfers:
                # spec-122: derived cash updates automatically when transfer rows are deleted;
                # frozen legacy investing_cash_balances rows are left untouched.
                deleted_records = await self.repository.delete_capital_transfers_for_batch(
                    workspace_id, batch.id
                )
            elif batch.module == ImportModule.investing_demat_cas:
                # Read-only verification snapshot — deleting it is always safe,
                # no holding/order/cash side effects to unwind (unlike orders).
                deleted_records = await HoldingVerificationRepository(
                    self.session
                ).delete_for_import_batch(workspace_id, batch.id)
            elif batch.module == ImportModule.finance_account_statement:
                deleted_records = await self.repository.delete_account_statement_for_batch(
                    workspace_id, batch.id
                )
            else:
                deleted_records = 0
            action = "import_rolled_back"

            # spec-086 Layer 1: a rollback removes holdings/orders/cash/
            # transactions that fed today's valuation, but snapshots are
            # date-keyed and not otherwise touched — so invalidate the
            # current-day net-worth and portfolio snapshots, exactly as every
            # interactive mutation endpoint does (delete_for_date(today)).
            # Without this, the history/weekly-summary read paths (which read
            # snapshots directly, no recompute) serve a snapshot captured while
            # the now-reverted data was live (api#183 item 2, same-day case).
            from app.finance.repository import (  # noqa: PLC0415
                NetWorthSnapshotRepository,
            )
            from app.investing.repository import (  # noqa: PLC0415
                PortfolioSnapshotRepository,
            )

            today = datetime.now(UTC).date()
            await NetWorthSnapshotRepository(self.session).delete_for_date(workspace_id, today)
            await PortfolioSnapshotRepository(self.session).delete_for_date(workspace_id, today)
        else:
            deleted_records = 0
            action = "import_deleted"

        await audit_logger.log(
            workspace_id=workspace_id,
            actor_id=user_id,
            action=action,
            module="import",
            entity_type="import_batch",
            entity_id=batch.id,
            details={
                "entity_public_id": str(batch.public_id),
                "before": {
                    "module": self._enum_value(batch.module),
                    "status": self._enum_value(batch.status),
                    "total_rows": batch.total_rows,
                    "valid_rows": batch.valid_rows,
                    "error_rows": batch.error_rows,
                    # spec-086 Layers 2-3: the ONLY surviving record of when
                    # this batch's data went live, once the ImportBatch row
                    # itself is hard-deleted below. Lets a later read of a
                    # snapshot/summary/history point detect "this covers a
                    # period when since-reverted data was live" via an
                    # append-only, tamper-proof trail -- never by mutating
                    # the historical snapshot itself (see spec-086 "Why
                    # restatement is not viable").
                    "committed_at": (
                        batch.committed_at.isoformat() if batch.committed_at else None
                    ),
                },
                "after": None,
                "changed_fields": ["status", "deleted_records"],
                "deleted_records": deleted_records,
            },
        )

        await self.repository.delete_batch(batch)

    async def retry_commit(self, batch_id: int) -> bool:
        """Recovery path for a batch permanently stuck in 'committing'.
        The production path (commit_import) sets batch.status='committing'
        then runs run_background_commit. If the process crashes between those
        two steps, the batch is permanently stuck because:
        - start_commit (commit_batch) requires status==validated
        - delete_batch explicitly refuses 'committing'
        - no reaper existed to reset it.
        This method resets the batch back to 'validated' status so the
        normal commit flow can resume. Callers should verify that the
        underlying data is still consistent before calling this.
        """
        return await self.repository.retry_commit(batch_id)


async def run_background_commit(
    workspace_id: int,
    user_id: int,
    batch_public_id: uuid.UUID,
) -> None:
    async with postgres.async_session_maker() as session:
        # commit_batch dispatches to dividend_service/fx_rate_service/net_worth_service
        # for their respective modules (investing-dividends, finance-fx-rates,
        # finance-net-worth-history) same as the synchronous get_import_service DI
        # wiring — omitting any of these here means those modules' commits always
        # fail once RUN_BACKGROUND_TASKS_SYNCHRONOUSLY is off (i.e. in production).
        from app.finance.repository import (  # noqa: PLC0415
            FinanceSettingRepository,
            FxRateRepository,
            NetWorthSnapshotRepository,
        )
        from app.finance.service import AccountService  # noqa: PLC0415
        from app.investing.performance_service import InvestingSummaryService  # noqa: PLC0415
        from app.investing.repository import (  # noqa: PLC0415
            DividendRepository,
            HoldingPriceRepository,
            PortfolioSnapshotRepository,
        )

        repo = ImportRepository(session)
        account_repo = AccountRepository(session)
        currency_repo = CurrencyRepository(session)
        cash_balance_repo = CashBalanceRepository(session)
        holding_repo = HoldingRepository(session)
        setting_repo = FinanceSettingRepository(session)
        fx_rate_repo = FxRateRepository(session)

        order_service = InvestingOrderService(
            order_repository=InvestingOrderRepository(session),
            holding_repository=holding_repo,
            cash_balance_repository=cash_balance_repo,
            account_repository=account_repo,
            currency_repository=currency_repo,
            instrument_service=InstrumentService(
                InstrumentRepository(session), CompanyRepository(session)
            ),
            lot_repository=LotRepository(session),
            corporate_action_repository=CorporateActionRepository(session),
        )
        dividend_service = DividendService(
            repository=DividendRepository(session),
            cash_balance_repository=cash_balance_repo,
            account_repository=account_repo,
            holding_repository=holding_repo,
            currency_repository=currency_repo,
        )
        fx_rate_service = FxRateService(fx_rate_repo, currency_repo)
        summary_service = InvestingSummaryService(
            holding_repo=holding_repo,
            cash_repo=cash_balance_repo,
            finance_setting_repo=setting_repo,
            fx_rate_repo=fx_rate_repo,
            holding_price_repo=HoldingPriceRepository(session),
            snapshot_repo=PortfolioSnapshotRepository(session),
            account_repo=account_repo,
        )
        net_worth_service = NetWorthService(
            session=session,
            account_service=AccountService(
                account_repository=account_repo,
                currency_repository=currency_repo,
                setting_repository=setting_repo,
            ),
            summary_service=summary_service,
            cash_balance_repo=cash_balance_repo,
            setting_repo=setting_repo,
            fx_rate_repo=fx_rate_repo,
            net_worth_snapshot_repo=NetWorthSnapshotRepository(session),
        )
        service = _import_service_cls()(
            repo,
            session,
            order_service=order_service,
            dividend_service=dividend_service,
            fx_rate_service=fx_rate_service,
            net_worth_service=net_worth_service,
        )
        audit_logger = AuditLogger(session)
        try:
            await service.commit_batch(workspace_id, user_id, batch_public_id, audit_logger)
            await session.commit()
        except Exception:
            # commit_batch already rolled back, saved failed_commit status with error
            # message, and committed that status update — don't double-rollback here,
            # but re-raise so monitoring tools can log/alert on the failure
            raise
