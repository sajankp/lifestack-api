"""Shared helper utilities for capture/MCP AgentTools mixins."""

from datetime import UTC, date, datetime, time, tzinfo
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import structlog

from app.finance.models import AccountType

logger = structlog.get_logger(__name__)


def _safe_timezone(value: str | None) -> tzinfo:
    try:
        return ZoneInfo(value or "UTC")
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        return UTC


def _parse_due_datetime(value: str) -> datetime:
    normalized = value.strip()
    if len(normalized) == 10:
        return datetime.strptime(normalized, "%Y-%m-%d").replace(tzinfo=UTC)
    parsed = datetime.fromisoformat(normalized.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _parse_due_time(value: str) -> time:
    """Parse an 'HH:MM' (or 'HH:MM:SS') clock time for a recurring rule."""
    return time.fromisoformat(value.strip())


def _parse_occurred_at(value: str, user_timezone: str) -> datetime:
    """Resolve a spoken/ISO occurrence date for a spending transaction into a
    UTC datetime (spec-061). A bare date is anchored to **noon in the
    user's timezone** — not midnight-UTC — so it never drifts onto the previous
    local calendar day for negative-offset users (which would corrupt local
    day-grouping in analytics). A naive date-time is interpreted in the user's
    timezone; an offset-aware one is converted to UTC. Raises ValueError on
    anything unparseable so the caller can surface a structured error.
    """
    normalized = value.strip()
    try:
        tz: tzinfo = ZoneInfo(user_timezone) if user_timezone else UTC
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        tz = UTC

    if len(normalized) == 10:  # bare ISO date, e.g. "2026-07-03"
        day = date.fromisoformat(normalized)
        local_noon = datetime(day.year, day.month, day.day, 12, 0, tzinfo=tz)
        return local_noon.astimezone(UTC)

    parsed = datetime.fromisoformat(normalized.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz)
    return parsed.astimezone(UTC)


# Voice spending targets: every account type except brokerage (spec-059) —
# investing is read-only on the voice surface.
_SPENDING_ACCOUNT_TYPES = frozenset(t for t in AccountType if t is not AccountType.brokerage)


def _round_money(value: Decimal) -> Decimal:
    """Round a derived money amount to the 2 dp the transfer schema accepts."""
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _normalize_name(value: str) -> str:
    return " ".join(value.strip().lower().split())


def _tool_error_message(
    exc: Exception, fallback: str = "The requested operation was rejected."
) -> str:
    detail = getattr(exc, "detail", None)
    if isinstance(detail, str) and detail:
        return detail
    return str(exc) or fallback
