"""Shared cron tool execution policy."""

from __future__ import annotations

import datetime
from typing import Any

from openharness.tools.base import ToolResult


SCHEDULE_MANAGEMENT_TOOL_NAMES = frozenset(
    {"cron_create", "cron_list", "cron_toggle", "cron_delete"}
)
SCHEDULED_RUN_SELF_UPDATE_TOOL_NAMES = frozenset({"cron_list", "cron_create"})
SCHEDULED_RUN_CRON_BLOCK_MESSAGE = (
    "Schedule management tools are unavailable while executing an existing scheduled task run. "
    "Execute the scheduled task's business work directly."
)


def json_safe(value: Any) -> Any:
    if isinstance(value, (datetime.datetime, datetime.date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, list):
        return [json_safe(item) for item in value]
    if isinstance(value, tuple):
        return [json_safe(item) for item in value]
    return value


def scheduled_run_metadata(metadata: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(metadata, dict):
        return {}
    nested = metadata.get("scheduled_run")
    if isinstance(nested, dict):
        merged = dict(nested)
        merged.update(metadata)
        return merged
    return metadata


def is_scheduled_run_self_update_allowed(metadata: dict[str, Any] | None) -> bool:
    scheduled = scheduled_run_metadata(metadata)
    return bool(
        scheduled.get("scheduled_run_id")
        and scheduled.get("scheduled_task_id")
        and scheduled.get("allow_self_update")
    )


def is_schedule_management_blocked(
    metadata: dict[str, Any] | None,
    *,
    tool_name: str | None = None,
) -> bool:
    scheduled = scheduled_run_metadata(metadata)
    if not scheduled.get("scheduled_run_id"):
        return False
    if bool(scheduled.get("allow_schedule_management")):
        return False
    if (
        tool_name in SCHEDULED_RUN_SELF_UPDATE_TOOL_NAMES
        and is_scheduled_run_self_update_allowed(metadata)
    ):
        return False
    return True


def scheduled_run_cron_block_result(
    metadata: dict[str, Any] | None,
    *,
    tool_name: str | None = None,
) -> ToolResult | None:
    if not is_schedule_management_blocked(metadata, tool_name=tool_name):
        return None
    return ToolResult(
        output=SCHEDULED_RUN_CRON_BLOCK_MESSAGE,
        is_error=True,
        metadata={"error_code": "scheduled_run_schedule_management_blocked"},
    )
