"""Todo capture tool methods for AgentTools."""

import uuid
from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import structlog
from pydantic import ValidationError as PydanticValidationError

from app.capture.tools_common import (
    _parse_due_datetime,
    _parse_due_time,
)
from app.core.exceptions import APIError, NotFoundError
from app.todo.schemas import RecurringTodoRuleCreate, TodoCreate, TodoUpdate

logger = structlog.get_logger(__name__)


class TodoToolsMixin:
    async def create_todo_task(
        self,
        title: str,
        due_date: str | None = None,
        priority: str = "medium",
        parent_public_id: str | None = None,
    ) -> dict:
        """Create a new todo task/item for the user.

        Args:
            title: The title or text of the todo task.
            due_date: Optional ISO 8601 due date/time (e.g. '2026-05-29T16:00:00+05:30').
            priority: The priority, one of 'low', 'medium', or 'high'.
            parent_public_id: Optional public_id of the parent todo this is a
                subtask of (one level only, same workspace).
        """
        parsed_due = None
        if due_date:
            try:
                parsed_due = _parse_due_datetime(due_date)
            except ValueError:
                return {
                    "status": "error",
                    "message": "Invalid due_date format. Use an ISO 8601 date or date-time.",
                }

        parent_uuid: uuid.UUID | None = None
        if parent_public_id is not None:
            try:
                parent_uuid = uuid.UUID(parent_public_id)
            except (ValueError, AttributeError):
                return {
                    "status": "error",
                    "message": "Invalid parent_public_id: must be a UUID.",
                }

        payload = TodoCreate(
            title=title,
            due_date=parsed_due,
            priority=priority,
            parent_public_id=parent_uuid,
        )
        todo = await self.todo_service.create_todo(
            user_id=self.user_id,
            workspace_id=self.workspace_id,
            todo_in=payload,
            audit_logger=self.audit_logger,
        )
        return {
            "status": "success",
            "entity_public_id": str(todo.public_id),
            "entity_type": "todo",
            "title": todo.title,
            "due_date": todo.due_date.isoformat() if todo.due_date else None,
            "priority": todo.priority,
            "summary": f"Added todo '{todo.title}'",
        }

    async def create_recurring_todo(
        self,
        title: str,
        frequency: str = "weekly",
        interval: int = 1,
        due_time: str | None = None,
        timezone: str | None = None,
        end_date: str | None = None,
        monthly_mode: str = "day_of_month",
        by_weekday: int | None = None,
        by_ordinal: int | None = None,
        priority: str = "medium",
    ) -> dict:
        """Create a recurring todo rule for reminders that repeat on a schedule.

        Use this (not `create_todo_task`) whenever the user's reminder repeats —
        e.g. "every other day", "every Monday", "on the 1st of each month".

        Args:
            title: English title for the recurring reminder.
            frequency: One of 'daily', 'weekly', 'monthly', 'yearly'.
            interval: Repeat every N periods (e.g. 2 with 'daily' = every other day).
            due_time: Optional 'HH:MM' clock time in the user's timezone (e.g. '09:00').
            timezone: IANA timezone (defaults to the user's session timezone).
            end_date: Optional ISO date (YYYY-MM-DD) after which the rule stops.
            monthly_mode: For monthly rules: 'day_of_month', 'last_day', or 'nth_weekday'.
            by_weekday: For 'nth_weekday' monthly rules, 0=Monday … 6=Sunday.
            by_ordinal: For 'nth_weekday' monthly rules, 1-4 or -1 (last).
        """
        rule_timezone = timezone or self.user_timezone
        try:
            # ZoneInfo raises ZoneInfoNotFoundError for unknown zones but
            # ValueError for malformed input (empty string, path traversal).
            anchor = datetime.now(ZoneInfo(rule_timezone)).date()
        except (ZoneInfoNotFoundError, ValueError):
            anchor = datetime.now(UTC).date()

        parsed_due_time: time | None = None
        if due_time:
            try:
                parsed_due_time = _parse_due_time(due_time)
            except ValueError:
                return {
                    "status": "error",
                    "message": "Invalid due_time format. Use 'HH:MM' (24-hour), e.g. '09:00'.",
                }

        parsed_end_date: date | None = None
        if end_date:
            try:
                parsed_end_date = date.fromisoformat(end_date.strip())
            except ValueError:
                return {
                    "status": "error",
                    "message": "Invalid end_date format. Use an ISO date, e.g. '2026-12-31'.",
                }

        # Validation (frequency/monthly-mode combinations, timezone, anchor vs
        # end_date) stays in the todo service and schema — the tool only
        # translates the arguments and surfaces the service's error message.
        try:
            rule_in = RecurringTodoRuleCreate(
                title=title,
                priority=priority,  # type: ignore[arg-type]
                frequency=frequency,  # type: ignore[arg-type]
                interval=interval,
                anchor_date=anchor,
                due_time=parsed_due_time,
                timezone=rule_timezone,
                end_date=parsed_end_date,
                monthly_mode=monthly_mode,  # type: ignore[arg-type]
                by_weekday=by_weekday,
                by_ordinal=by_ordinal,  # type: ignore[arg-type]
            )
        except (ValueError, PydanticValidationError) as exc:
            return {"status": "error", "message": f"Invalid recurring reminder: {exc}"}

        try:
            rule = await self.todo_service.create_recurring_rule(
                user_id=self.user_id,
                workspace_id=self.workspace_id,
                rule_in=rule_in,
                audit_logger=self.audit_logger,
            )
        except APIError as exc:
            await self.session.rollback()
            return {"status": "error", "message": exc.detail}

        return {
            "status": "success",
            "entity_public_id": str(rule.public_id),
            "entity_type": "recurring_todo",
            "title": rule.title,
            "frequency": rule.frequency,
            "interval": rule.interval,
            "due_time": rule.due_time.isoformat() if rule.due_time else None,
            "timezone": rule.timezone,
            "next_due_date": rule.next_due_date.isoformat() if rule.next_due_date else None,
            "summary": f"Added recurring todo '{rule.title}'",
        }

    async def list_todos(
        self, completed: bool | None = None, limit: int = 50, offset: int = 0
    ) -> dict:
        """List todos in the workspace. Returns a dict with items and total count."""
        todos, total = await self.todo_service.list_todos(
            self.workspace_id, completed, limit, offset
        )
        items = [
            {
                "public_id": str(t.public_id),
                "title": t.title,
                "category": t.category,
                "parent_public_id": str(t.parent_public_id) if t.parent_public_id else None,
                "subtask_count": t.subtask_count,
                "due_date": t.due_date.isoformat() if t.due_date else None,
                "priority": t.priority,
                "completed": t.completed,
            }
            for t in todos
        ]
        return {"status": "success", "total": total, "items": items}

    async def list_next_due_items(self, limit: int = 5) -> dict:
        """Return the next due todo items (title, due_date, public_id)."""
        todos = await self.todo_service.get_next_due_items(
            self.workspace_id, datetime.now(UTC), limit
        )
        items = []
        for todo in todos:
            response = await self.todo_service.to_response(self.workspace_id, todo)
            items.append({
                "public_id": str(response.public_id),
                "title": response.title,
                "category": response.category,
                "parent_public_id": (
                    str(response.parent_public_id) if response.parent_public_id else None
                ),
                "subtask_count": response.subtask_count,
                "due_date": response.due_date.isoformat() if response.due_date else None,
                "priority": response.priority,
                "completed": response.completed,
            })
        return {"status": "success", "total": len(items), "items": items}

    async def get_todo(self, public_id: str) -> dict:
        """Retrieve a single todo by public_id."""
        try:
            pid = uuid.UUID(public_id)
        except (TypeError, ValueError):
            return {"status": "error", "message": "Invalid public_id"}

        try:
            todo = await self.todo_service.get_todo_response(self.workspace_id, pid)
        except Exception as e:
            logger.error("get_todo_failed", public_id=public_id, error=str(e))
            return {
                "status": "error",
                "message": "An internal error occurred while executing the tool.",
            }

        return {
            "status": "success",
            "entity_public_id": str(todo.public_id),
            "title": todo.title,
            "category": todo.category,
            "description": todo.description,
            "parent_public_id": str(todo.parent_public_id) if todo.parent_public_id else None,
            "subtask_count": todo.subtask_count,
            "due_date": todo.due_date.isoformat() if todo.due_date else None,
            "priority": todo.priority,
            "completed": todo.completed,
        }

    async def update_todo(
        self,
        public_id: str,
        title: str | None = None,
        description: str | None = None,
        category: str | None = None,
        due_date: str | None = None,
        priority: str | None = None,
        completed: bool | None = None,
        parent_public_id: str | None = None,
        clear_parent: bool = False,
    ) -> dict:
        """Update fields on an existing todo. due_date should be ISO 8601 if provided.

        ``parent_public_id`` re-parents the todo to another todo in the same
        workspace (one level only). Pass ``clear_parent=true`` to detach the
        todo from its parent; when both are given, ``clear_parent`` wins.
        """
        try:
            pid = uuid.UUID(public_id)
        except (TypeError, ValueError):
            return {"status": "error", "message": "Invalid public_id"}

        parsed_due = None
        if due_date:
            try:
                parsed_due = _parse_due_datetime(due_date)
            except ValueError:
                return {
                    "status": "error",
                    "message": "Invalid due_date format. Use an ISO 8601 date or date-time.",
                }

        supplied_fields = {
            key: value
            for key, value in {
                "title": title,
                "description": description,
                "category": category,
                "due_date": parsed_due if due_date is not None else None,
                "priority": priority,
                "completed": completed,
            }.items()
            if value is not None
        }
        if parent_public_id is not None:
            supplied_fields["parent_public_id"] = parent_public_id
        elif clear_parent:
            supplied_fields["parent_public_id"] = None
        update_payload = TodoUpdate.model_validate(supplied_fields)

        try:
            todo = await self.todo_service.update_todo(
                self.workspace_id,
                pid,
                update_payload,
                actor_id=self.user_id,
                audit_logger=self.audit_logger,
            )
        except Exception as e:
            await self.session.rollback()
            logger.error("update_todo_failed", public_id=public_id, error=str(e))
            return {
                "status": "error",
                "message": "An internal error occurred while executing the tool.",
            }

        summary = f"Updated todo '{todo.title}'"
        if "completed" in supplied_fields:
            if completed:
                summary = f"Completed todo '{todo.title}'"
            else:
                summary = f"Reopened todo '{todo.title}'"

        return {
            "status": "success",
            "entity_public_id": str(todo.public_id),
            "entity_type": "todo",
            "title": todo.title,
            "due_date": todo.due_date.isoformat() if todo.due_date else None,
            "priority": todo.priority,
            "completed": todo.completed,
            "summary": summary,
        }

    async def delete_todo(self, public_id: str) -> dict:
        """Delete a todo by public_id."""
        try:
            pid = uuid.UUID(public_id)
        except (TypeError, ValueError):
            return {"status": "error", "message": "Invalid public_id"}

        # Pre-fetch the todo to obtain its title for the summary before deletion
        try:
            todo = await self.todo_service.get_todo(self.workspace_id, pid)
            todo_title = todo.title
        except NotFoundError:
            return {"status": "error", "message": "Todo not found."}

        try:
            await self.todo_service.delete_todo(
                self.workspace_id,
                pid,
                actor_id=self.user_id,
                audit_logger=self.audit_logger,
            )
        except Exception as e:
            logger.error("delete_todo_failed", public_id=public_id, error=str(e))
            return {
                "status": "error",
                "message": "An internal error occurred while executing the tool.",
            }
        return {
            "status": "success",
            "entity_public_id": public_id,
            "entity_type": "todo",
            "summary": f"Deleted todo '{todo_title}'",
        }
