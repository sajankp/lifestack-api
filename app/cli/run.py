import argparse
import asyncio
import sys
import traceback
from datetime import datetime

from app.application.jobs import (
    bhavcopy_price_feed_job,
    budget_guardrails_job,
    dashboard_insights_job,
    email_delivery_job,
    export_cleanup_job,
    fx_rate_ingestion_job,
    import_preview_cleanup_job,
    investment_closing_prices_job,
    job_failure_digest_job,
    job_health_heartbeat_job,
    kpi_guardrails_job,
    load_reference_securities_job,
    medication_reminder_job,
    merge_company_identities_job,
    morning_briefing_job,
    net_worth_snapshot_job,
    push_delivery_job,
    recurring_transactions_job,
    session_cleanup_job,
    todo_reminder_job,
    weekly_summary_job,
    weekly_wealth_push_job,
)
from app.core.database import postgres
from app.finance.repository import AccountRepository, CurrencyRepository
from app.investing.order_service import InvestingOrderService
from app.investing.repository import (
    CashBalanceRepository,
    CompanyRepository,
    CorporateActionRepository,
    HoldingRepository,
    InstrumentRepository,
    InvestingOrderRepository,
    LotRepository,
)
from app.investing.service import InstrumentService

# ——— Recompute holding cost basis using FIFO lot model ————————————————————
#
# Replays all buy orders chronologically with FIFO consumption (per
# Income-tax Act 1961 §45(2A) / spec-044), then persists the resulting
# weighted-average cost back to the holding record.  One call per holding
# that has order history; holdings with a single-lot entry are unchanged.
#
# Usage (CLI, one-time):
#   python -m app.cli.run recompute_holding_costs --workspace-id 1
#
# Usage (many-times, idempotent — safe to re-run):
#   Same command; each run recomputes from the current order state.


async def recompute_holding_costs_job(workspace_id: int | None = None) -> None:
    """Recompute avg_cost for all holdings that have order lot history.

    This is a one-shot "repair" job — safe to run multiple times.
    It uses the existing FIFO lot replay (_replay_orders) and writes the
    resulting avg_cost back to holding.avg_cost, so P&L % should align
    with broker-reported cost basis (e.g. Ind Money / Drivewealth FIFO).

    ``workspace_id`` is required: this job rewrites cost basis for real
    holdings, so it must never be run against an implicit "all
    workspaces" scope. The CLI enforces this.
    """
    if workspace_id is None:
        raise ValueError("recompute_holding_costs requires an explicit workspace_id")

    async with postgres.async_session_maker() as session:
        holding_repo = HoldingRepository(session)
        order_repo = InvestingOrderRepository(session)

        # InvestingOrderService is not a free function: _recompute_holding is
        # an instance method that needs the full repository graph, so the
        # service must be constructed (same wiring as app/mcp/server.py).
        order_service = InvestingOrderService(
            order_repo,
            holding_repo,
            CashBalanceRepository(session),
            AccountRepository(session),
            CurrencyRepository(session),
            InstrumentService(InstrumentRepository(session), CompanyRepository(session)),
            LotRepository(session),
            CorporateActionRepository(session),
        )

        # get_all returns (rows, total_count) — the second element is dropped.
        holdings = await holding_repo.get_all_rows(workspace_id, limit=10000, offset=0)

        updated = 0
        skipped = 0
        for holding in holdings:
            if holding.id is None or holding.account_id is None:
                skipped += 1
                continue

            # Skip if no order history — nothing to recompute.
            orders = await order_repo.list_by_holding(
                workspace_id, holding.symbol, holding.account_id
            )
            if not orders:
                skipped += 1
                continue

            # The FIFO replay mutates holding.avg_cost in place and persists
            # the holding plus its lots. user_id is the holding's owner, not
            # a placeholder — it is a foreign key on investing_holdings.
            await order_service._recompute_holding(
                workspace_id=workspace_id,
                user_id=holding.user_id,
                symbol=holding.symbol,
                account_id=holding.account_id,
            )
            updated += 1

        await session.commit()
        print(
            f"Recompute complete: workspace={workspace_id}",
            f"holdings_updated={updated}, holdings_skipped={skipped}",
        )


JOBS = {
    "bhavcopy_price_feed": bhavcopy_price_feed_job,
    "budget_guardrails": budget_guardrails_job,
    "dashboard_insights": dashboard_insights_job,
    "email_delivery": email_delivery_job,
    "export_cleanup": export_cleanup_job,
    "fx_rate_ingestion": fx_rate_ingestion_job,
    "import_preview_cleanup": import_preview_cleanup_job,
    "investment_closing_prices": investment_closing_prices_job,
    "job_failure_digest": job_failure_digest_job,
    "job_health_heartbeat": job_health_heartbeat_job,
    "kpi_guardrails": kpi_guardrails_job,
    "load_reference_securities": load_reference_securities_job,
    "medication_reminder": medication_reminder_job,
    "merge_company_identities": merge_company_identities_job,
    "morning_briefing": morning_briefing_job,
    "net_worth_snapshot": net_worth_snapshot_job,
    "push_delivery": push_delivery_job,
    "recurring_transactions": recurring_transactions_job,
    "recompute_holding_costs": recompute_holding_costs_job,
    "session_cleanup": session_cleanup_job,
    "todo_reminder": todo_reminder_job,
    "weekly_summary": weekly_summary_job,
    "weekly_wealth_push": weekly_wealth_push_job,
}


# ——— Jobs that accept --workspace-id (optional for these; mandatory below for
# ——— merge_company_identities specifically, per spec-083 §9). ————————

WORKSPACE_SCOPED_JOBS = {
    "budget_guardrails",
    "dashboard_insights",
    "investment_closing_prices",
    "kpi_guardrails",
    "medication_reminder",
    "merge_company_identities",
    "morning_briefing",
    "net_worth_snapshot",
    "recurring_transactions",
    "todo_reminder",
    "weekly_summary",
    "weekly_wealth_push",
    "recompute_holding_costs",
}


async def main() -> None:
    parser = argparse.ArgumentParser(
        description="Lifestack CLI Job Runner - manually trigger scheduler background tasks.",
    )
    parser.add_argument(
        "job",
        choices=list(JOBS.keys()),
        help="The name of the background job to trigger.",
    )
    parser.add_argument(
        "--workspace-id",
        type=int,
        default=None,
        help="Optional. Limit execution of the job to this workspace ID.",
    )
    parser.add_argument(
        "--week-start",
        type=str,
        default=None,
        help="Optional. Specific to weekly_summary (Format: YYYY-MM-DD).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Optional. Specific to merge_company_identities: report what would "
        "change without writing anything.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Optional. Bypass advisory lock for manual CLI invocation.",
    )

    args = parser.parse_args()

    if args.dry_run and args.job != "merge_company_identities":
        print(
            "Error: --dry-run is only applicable for the 'merge_company_identities' job.",
            file=sys.stderr,
        )
        sys.exit(1)

    if args.job == "merge_company_identities" and args.workspace_id is None:
        print(
            "Error: --workspace-id is required for the 'merge_company_identities' job.",
            file=sys.stderr,
        )
        sys.exit(1)

    if args.job == "recompute_holding_costs" and args.workspace_id is None:
        print(
            "Error: --workspace-id is required for the 'recompute_holding_costs' job.",
            file=sys.stderr,
        )
        sys.exit(1)

    # Validations
    week_start_date = None
    if args.week_start is not None:
        if args.job != "weekly_summary":
            print(
                "Error: --week-start is only applicable for the 'weekly_summary' job.",
                file=sys.stderr,
            )
            sys.exit(1)
        try:
            week_start_date = datetime.strptime(args.week_start, "%Y-%m-%d").date()
        except ValueError:
            print("Error: --week-start must be in YYYY-MM-DD format.", file=sys.stderr)
            sys.exit(1)
        if week_start_date.weekday() != 0:
            print("Error: --week-start must be a Monday.", file=sys.stderr)
            sys.exit(1)

    if args.workspace_id is not None and args.job not in WORKSPACE_SCOPED_JOBS:
        print(
            f"Error: --workspace-id is not supported for job '{args.job}'.",
            file=sys.stderr,
        )
        sys.exit(1)

    job_func = JOBS[args.job]
    print(f"Starting job: {args.job}...")

    # Pass workspace_id/week_start if supported
    kwargs = {}
    if args.job in WORKSPACE_SCOPED_JOBS:
        kwargs["workspace_id"] = args.workspace_id
    if args.job == "weekly_summary":
        kwargs["week_start"] = week_start_date
    if args.job in ("weekly_summary", "monthly_summary") and args.force:
        kwargs["ignore_lock"] = True
    if args.job == "merge_company_identities":
        kwargs["dry_run"] = args.dry_run

    try:
        await job_func(**kwargs)
        print(f"Job '{args.job}' completed successfully.")
    except Exception as e:
        print(f"Error executing job '{args.job}': {e}", file=sys.stderr)
        traceback.print_exc(file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
