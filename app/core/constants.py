# ---------------------------------------------------------------------------
# Advisory Lock Keys
# ---------------------------------------------------------------------------
# Each background job acquires a Postgres advisory lock to ensure only one
# instance runs at a time across horizontally scaled workers.
#
# Keys MUST be globally unique integers.  Use pg_try_advisory_xact_lock so
# the lock is automatically released on transaction commit/rollback (no
# explicit unlock required and no risk of leaking back into the pool).
#
# Key registry:
#   1001 – budget_guardrails_job
#   1002 – recurring_transactions_job
#   1003 – weekly_summary_job
#   1004 – fx_rate_ingestion_job
#   1005 – export_cleanup_job
#   1006 – session_cleanup_job
#   1007 – import_preview_cleanup_job
#   1008 – retired (NSE bhavcopy price feed, spec-120)
#   1009 – dashboard_insights_job
#   1010 – push_delivery_job
#   1011 – todo_reminder_job
#   1012 – net_worth_snapshot_job
#   1013 – retired (automated investment price refresh, spec-120)
#   1014 – morning_briefing_job
#   1015 – medication_reminder_job
#   1016 – kpi_guardrails_job
#   1017 – email_delivery_job
#   1018 – job_failure_digest_job
#   1019 – job_health_heartbeat_job
#   1020 – monthly_summary_job
#   1021 – weekly_wealth_push_job
# ---------------------------------------------------------------------------

ADVISORY_LOCK_BUDGET_GUARDRAILS: int = 1001
ADVISORY_LOCK_RECURRING_TRANSACTIONS: int = 1002
ADVISORY_LOCK_WEEKLY_SUMMARY: int = 1003
ADVISORY_LOCK_FX_RATE_INGESTION: int = 1004
ADVISORY_LOCK_EXPORT_CLEANUP: int = 1005
ADVISORY_LOCK_SESSION_CLEANUP: int = 1006
ADVISORY_LOCK_IMPORT_PREVIEW_CLEANUP: int = 1007
ADVISORY_LOCK_BHAVCOPY_PRICE_FEED: int = 1008
ADVISORY_LOCK_DASHBOARD_INSIGHTS: int = 1009
ADVISORY_LOCK_PUSH_DELIVERY: int = 1010
ADVISORY_LOCK_TODO_REMINDER: int = 1011
ADVISORY_LOCK_NET_WORTH_SNAPSHOT: int = 1012
ADVISORY_LOCK_INVESTMENT_CLOSING_PRICES: int = 1013
ADVISORY_LOCK_MORNING_BRIEFING: int = 1014
ADVISORY_LOCK_MEDICATION_REMINDER: int = 1015
ADVISORY_LOCK_KPI_GUARDRAILS: int = 1016
ADVISORY_LOCK_EMAIL_DELIVERY: int = 1017
ADVISORY_LOCK_JOB_FAILURE_DIGEST: int = 1018
ADVISORY_LOCK_JOB_HEALTH_HEARTBEAT: int = 1019
ADVISORY_LOCK_MONTHLY_SUMMARY: int = 1020
ADVISORY_LOCK_WEEKLY_WEALTH_PUSH: int = 1021
