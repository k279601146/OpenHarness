"""Tool for listing local cron jobs."""

from __future__ import annotations

from pydantic import BaseModel

from openharness.services.cron import load_cron_jobs
from openharness.services.cron_scheduler import is_scheduler_running
from openharness.tools.base import BaseTool, ToolExecutionContext, ToolResult
from openharness.tools.cron_policy import (
    json_safe,
    scheduled_run_cron_block_result,
    scheduled_run_metadata,
)


def _format_dt(value: object) -> str:
    if value is None:
        return "never"
    text = value.isoformat() if hasattr(value, "isoformat") else str(value)
    return text[:19]


def _list_saas_scheduled_tasks(context: ToolExecutionContext) -> ToolResult | None:
    metadata = context.metadata or {}
    db = metadata.get("db_session")
    user_id = metadata.get("user_id")
    if db is None or not user_id:
        return None

    try:
        from models import ScheduledTask
        from scheduled_task_service import serialize_task
    except Exception as exc:
        return ToolResult(
            output=f"Cannot list SaaS scheduled tasks: scheduled task service is unavailable ({exc}).",
            is_error=True,
        )

    scheduled = scheduled_run_metadata(metadata)
    in_scheduled_run = bool(scheduled.get("scheduled_run_id")) and not bool(
        scheduled.get("allow_schedule_management")
    )
    scheduled_task_id = str(scheduled.get("scheduled_task_id") or "").strip()

    query = db.query(ScheduledTask).filter(
        ScheduledTask.owner_id == int(user_id),
        ScheduledTask.deleted_at.is_(None),
    )
    if in_scheduled_run:
        if not scheduled_task_id:
            return ToolResult(output="No matching scheduled task found for this run.")
        query = query.filter(ScheduledTask.id == scheduled_task_id)

    tasks = query.order_by(ScheduledTask.created_at.desc()).all()
    if not tasks:
        return ToolResult(
            output="No scheduled tasks configured.",
            metadata={"scheduled_tasks": []},
        )

    serialized_tasks = [json_safe(serialize_task(task, runs=[])) for task in tasks]
    lines: list[str] = ["SaaS Scheduled Tasks:", ""]
    show_full_prompt = in_scheduled_run or len(tasks) == 1
    for task in tasks:
        enabled = "on" if task.enabled else "off"
        timezone = f" ({task.timezone})" if task.timezone else ""
        last_run = _format_dt(task.last_run_at)
        next_run = _format_dt(task.next_run_at) if task.next_run_at else "n/a"
        status_str = f" ({task.last_status})" if task.last_status else ""
        raw_prompt = (task.prompt or "").strip()
        if show_full_prompt or len(raw_prompt) <= 500:
            prompt_text = raw_prompt
        else:
            prompt_text = f"{raw_prompt[:500]}... (truncated)"
        lines.append(
            f"[{enabled}] {task.title}  {task.schedule}{timezone}  id={task.id}\n"
            f"     last: {last_run}{status_str}  next: {next_run}\n"
            f"     prompt: {prompt_text}"
        )

    return ToolResult(
        output="\n".join(lines),
        metadata={"scheduled_tasks": serialized_tasks},
    )


class CronListToolInput(BaseModel):
    """Arguments for cron listing."""


class CronListTool(BaseTool):
    """List local or SaaS scheduled cron jobs."""

    name = "cron_list"
    description = "List configured scheduled tasks / cron jobs with schedule, status, prompt, and next run time."
    input_model = CronListToolInput

    def is_read_only(self, arguments: CronListToolInput) -> bool:
        del arguments
        return True

    async def execute(
        self,
        arguments: CronListToolInput,
        context: ToolExecutionContext,
    ) -> ToolResult:
        del arguments
        blocked = scheduled_run_cron_block_result(context.metadata, tool_name=self.name)
        if blocked is not None:
            return blocked
        saas_result = _list_saas_scheduled_tasks(context)
        if saas_result is not None:
            return saas_result
        jobs = load_cron_jobs()
        if not jobs:
            return ToolResult(output="No cron jobs configured.")

        scheduler = "running" if is_scheduler_running() else "stopped"
        lines = [f"Scheduler: {scheduler}", ""]

        for job in jobs:
            enabled = "on" if job.get("enabled", True) else "off"
            last_run = job.get("last_run", "never")
            if last_run != "never":
                last_run = last_run[:19]
            next_run = job.get("next_run", "n/a")
            if next_run != "n/a":
                next_run = next_run[:19]
            last_status = job.get("last_status", "")
            status_str = f" ({last_status})" if last_status else ""
            notify = job.get("notify")
            notify_line = ""
            if isinstance(notify, dict):
                notify_type = notify.get("type", "?")
                target = notify.get("user_open_id") or notify.get("open_id") or notify.get("chat_id") or "?"
                notify_line = f"\n     notify: {notify_type} -> {target}"
            timezone = f" ({job['timezone']})" if job.get("timezone") else ""
            payload = job.get("payload")
            payload_line = ""
            if isinstance(payload, dict):
                payload_line = f"\n     payload: {payload.get('kind', 'agent_turn')} -> {payload.get('channel', '?')}:{payload.get('to', '?')}"
            command = job.get("command") or "(agent_turn)"
            lines.append(
                f"[{enabled}] {job['name']}  {job.get('schedule', '?')}{timezone}\n"
                f"     cmd: {command}"
                f"{payload_line}"
                f"{notify_line}\n"
                f"     last: {last_run}{status_str}  next: {next_run}"
            )
        return ToolResult(output="\n".join(lines))
