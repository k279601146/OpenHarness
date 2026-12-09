"""Core tool-aware query loop."""

from __future__ import annotations

import inspect
import json
import logging
import os
import re
import time
import asyncio
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable
from uuid import uuid4

from pydantic import ValidationError

from openharness.api.client import SupportsStreamingMessages
from openharness.api.usage import UsageSnapshot
from openharness.config.paths import get_data_dir
from openharness.engine.inbox import AgentInbox, InboxMessage
from openharness.engine.messages import (
    ConversationMessage,
    ImageBlock,
    TextBlock,
    ToolResultBlock,
)
from openharness.engine.stream_events import (
    AgentProgressEvent,
    AssistantTurnComplete,
    CompactProgressEvent,
    ErrorEvent,
    StatusEvent,
    StreamEvent,
    ToolExecutionCompleted,
    ToolExecutionStarted,
)
from openharness.engine.model_turn import ModelTurnComplete, stream_model_turn
from openharness.engine.tool_progress import run_tool_with_progress
from openharness.engine.turn_state import (
    RunTimingTrace as _RunTimingTrace,
    progress_event as _progress_event,
    query_cancel_reason as _query_cancel_reason,
    query_cancelled as _query_cancelled,
)
from openharness.hooks import HookEvent, HookExecutor
from openharness.permissions.checker import PermissionChecker
from openharness.services.compact.image_offload import (
    MAX_IMAGE_OFFLOAD_RETRIES,
    count_inline_images,
    extract_image_limit_from_error,
    is_image_limit_error,
    offload_oldest_images,
)
from openharness.services.tool_outputs import (
    retain_tool_output_preview,
    should_offload_tool_output,
    tool_output_inline_chars,
    tool_output_inline_tokens,
    tool_output_preview_chars,
    tool_output_preview_tokens,
)
from openharness.tools.ask_user_interaction import AskUserInteractionPaused
from openharness.tools.base import BaseTool, CancellationToken, ToolExecutionContext, ToolResult
from openharness.tools.base import ToolRegistry
from openharness.tools.cron_policy import (
    SCHEDULE_MANAGEMENT_TOOL_NAMES,
    SCHEDULED_RUN_CRON_BLOCK_MESSAGE,
    is_schedule_management_blocked,
)
from openharness.utils.paths import normalize_host_path

AUTO_COMPACT_STATUS_MESSAGE = "Auto-compacting conversation memory to keep things fast and focused."
REACTIVE_COMPACT_STATUS_MESSAGE = "Prompt too long; compacting conversation memory and retrying."
MAX_SAFE_COMPLETION_TOKENS = 256_000

log = logging.getLogger(__name__)


PermissionPrompt = Callable[[str, str], Awaitable[bool]]
AskUserPrompt = Callable[[str | dict[str, Any]], Awaitable[str]]

MAX_TRACKED_READ_FILES = 6
MAX_TRACKED_SKILLS = 8
MAX_TRACKED_ASYNC_AGENT_EVENTS = 8
MAX_TRACKED_ASYNC_AGENT_TASKS = 12
MAX_TRACKED_WORK_LOG = 10
MAX_TRACKED_USER_GOALS = 5
MAX_TRACKED_ACTIVE_ARTIFACTS = 8
MAX_TRACKED_VERIFIED_WORK = 10
AGENT_PROGRESS_HEARTBEAT_SECONDS = 8.0
EMPTY_RESPONSE_MAX_RETRIES = 2
EMPTY_RESPONSE_RETRY_BASE_DELAY_SECONDS = 0.25


def _elapsed_ms(started_at: float) -> int:
    return max(0, int((time.monotonic() - started_at) * 1000))


def _format_tool_validation_error(tool_name: str, exc: ValidationError) -> str:
    reasons: list[str] = []
    object_string_fields: list[str] = []
    object_fields_by_tool = {
        "generate_image": {"brief", "output", "edit_policy", "text_policy"},
        "generate_video": {"brief", "output"},
        "generate_audio": {"brief", "output"},
        "create_handdraw_story_video": {"output", "caption_policy", "bgm"},
    }
    object_fields = object_fields_by_tool.get(tool_name, set())
    for error in exc.errors():
        loc = ".".join(str(part) for part in error.get("loc", ()) if part != "__root__") or "input"
        error_type = str(error.get("type") or "")
        message = str(error.get("msg") or "invalid value")
        if error_type == "extra_forbidden":
            reasons.append(f"unexpected field `{loc}`")
        elif error_type == "model_type":
            if isinstance(error.get("input"), str):
                reasons.append(f"`{loc}` must be an object, not a JSON string")
                object_string_fields.append(loc)
            else:
                reasons.append(f"`{loc}` must be an object")
        elif error_type.startswith("literal_error"):
            reasons.append(f"`{loc}` has an unsupported value")
        elif error_type == "missing":
            if loc in object_fields:
                reasons.append(f"`{loc}` is required and must be an object")
                object_string_fields.append(loc)
            else:
                reasons.append(f"`{loc}` is required")
        else:
            reasons.append(f"`{loc}`: {message}")
    detail = "; ".join(reasons[:6]) or "input does not match the tool schema"
    if len(reasons) > 6:
        detail += f"; plus {len(reasons) - 6} more issue(s)"
    retry_hint = ""
    if object_string_fields:
        fields = ", ".join(f"`{field}`" for field in object_string_fields[:4])
        retry_hint = f" Retry by calling {tool_name} again with {fields} as nested object values, using {{}} when empty, not quoted JSON."
    return f"invalid_canonical_request: {tool_name} input does not match its tool schema. {detail}.{retry_hint}"


def _safe_request_failure_detail(exc: Exception) -> dict[str, Any] | None:
    body = getattr(exc, "body", None)
    if not isinstance(body, dict) or not body:
        return None
    detail: dict[str, Any] = {}
    for key in ("event_type", "status", "finish_reason", "request_id", "content_chars", "reasoning_chars", "tool_call_count", "hosted_tool_events_seen"):
        value = body.get(key)
        if value not in (None, "", [], {}):
            detail[key] = value
    event_ref = body.get("event_ref")
    if isinstance(event_ref, dict) and event_ref:
        detail["event_ref"] = {
            key: value
            for key, value in event_ref.items()
            if value not in (None, "", [], {})
        }
    incomplete_details = body.get("incomplete_details")
    if isinstance(incomplete_details, dict) and incomplete_details:
        detail["incomplete_details"] = {
            key: value
            for key, value in incomplete_details.items()
            if value not in (None, "", [], {})
        }
    elif isinstance(incomplete_details, str) and incomplete_details:
        match = re.search(r"reason=['\"]?([a-z0-9_:-]+)['\"]?", incomplete_details, re.IGNORECASE)
        if match:
            detail["incomplete_details"] = {"reason": match.group(1)}
    error = body.get("error")
    if error not in (None, "", [], {}):
        detail["error"] = error
    usage = body.get("usage")
    if isinstance(usage, dict) and usage:
        detail["usage"] = usage
    return detail or None


def _concrete_path(path: Path) -> Path:
    return normalize_host_path(Path.cwd(), path)


def _is_prompt_too_long_error(exc: Exception) -> bool:
    text = str(exc).lower()
    return any(
        needle in text
        for needle in (
            "prompt too long",
            "context_length_exceeded",
            "context length",
            "maximum context",
            "context window",
            "input tokens exceed",
            "messages resulted in",
            "reduce the length of the messages",
            "configured limit",
            "too many tokens",
            "too large for the model",
            "maximum context length",
            "exceed_context",
            "exceeds the available context size",
            "available context size",
        )
    )


def _bounded_completion_tokens(
    max_tokens: int,
    context_window_tokens: int | None = None,
    *,
    model: str | None = None,
) -> int:
    """Return a conservative per-request output token cap.

    Some OpenAI-compatible providers reject very large ``max_tokens`` before
    the request reaches model-side context management.  Keep oversized user
    config from making every turn fail while preserving normal defaults.
    """
    limit = MAX_SAFE_COMPLETION_TOKENS
    resolved_window = context_window_tokens
    if (resolved_window is None or resolved_window <= 0) and model:
        from openharness.services.compact import get_context_window

        resolved_window = get_context_window(model)
    if resolved_window is not None and resolved_window > 0:
        limit = min(limit, int(resolved_window))
    return max(1, min(int(max_tokens), limit))


def _tool_available_for_context(tool_name: str, context: QueryContext) -> bool:
    if (
        tool_name in SCHEDULE_MANAGEMENT_TOOL_NAMES
        and is_schedule_management_blocked(context.tool_metadata, tool_name=tool_name)
    ):
        return False
    return True


def _tool_unavailable_message(tool_name: str, context: QueryContext) -> str:
    if (
        tool_name in SCHEDULE_MANAGEMENT_TOOL_NAMES
        and is_schedule_management_blocked(context.tool_metadata, tool_name=tool_name)
    ):
        return SCHEDULED_RUN_CRON_BLOCK_MESSAGE
    return (
        f"{tool_name} is not available for the active model. "
        "Use the model's native image understanding instead."
    )


# Always-declared tool schemas. Low-frequency or overlapping tools are deferred
# (DeepSeek Harness `deferLoading` style): their schemas stay out of the request
# until `tool_search` activates them via `invoked_tools`.
CORE_TOOL_SCHEMA_NAMES = {
    "ask_user_question",
    "bash",
    "deliver_artifact",
    "edit_file",
    "glob",
    "grep",
    "read_file",
    "run_code",
    "skill",
    "todo_write",
    "tool_search",
    "web_fetch",
    "web_search",
    "write_file",
}
# Deferred general-purpose tools that `tool_search` may activate on demand.
DEFERRED_TOOL_SCHEMA_NAMES = (
    "apply_patch",
    "ask_user_form",
    "brief",
    "create_folder",
    "interrupt_agent",
    "list_agents",
    "ralph",
    "send_message",
    "sleep",
    "task_board",
    "wait_agent",
    "workflow",
)
# Subagent control tools are only declared after the first `agent` delegation.
SUBAGENT_CONTROL_TOOL_NAMES = ("send_message", "wait_agent", "list_agents", "interrupt_agent", "task_board")
MAX_TRACKED_INVOKED_TOOLS = 24

MEDIA_TOOL_SCHEMA_NAMES = {
    "generate_image",
    "generate_video",
    "generate_audio",
    "merge_video_tool",
    "create_handdraw_story_video",
    "prepare_web_image_reference",
}
TASK_TOOL_SCHEMA_NAMES = {
    "agent",
    "send_message",
    "wait_agent",
    "list_agents",
    "interrupt_agent",
    "task_board",
}
SCHEDULE_TOOL_SCHEMA_NAMES = set(SCHEDULE_MANAGEMENT_TOOL_NAMES) | {"remote_trigger"}
FORM_TOOL_SCHEMA_NAMES = {"ask_user_form"}
PLAN_TOOL_SCHEMA_NAMES = {"enter_plan_mode", "exit_plan_mode"}
MCP_TOOL_SCHEMA_NAMES = {"mcp_auth", "list_mcp_resources", "read_mcp_resource"}
MEMORY_TOOL_SCHEMA_NAMES = {"query_memory"}


_WORKSPACE_WRITE_TOOL_NAMES = {"bash", "create_folder", "write_file", "edit_file", "apply_patch", "deliver_artifact"}
_TASK_MUTATION_TOOL_NAMES = {
    "send_message",
}
_SCHEDULE_MUTATION_TOOL_NAMES = {"cron_create", "cron_delete", "cron_toggle", "remote_trigger"}


def _tool_execution_group(
    context: QueryContext,
    tool_name: str,
    tool_input: dict[str, object] | None = None,
) -> str | None:
    if tool_name in _WORKSPACE_WRITE_TOOL_NAMES:
        return "workspace_write"
    if tool_name.startswith("canvas_") and tool_name not in {
        "canvas_get_state",
        "canvas_get_selection",
        "canvas_get_request_references",
    }:
        return "canvas"
    if tool_name in _TASK_MUTATION_TOOL_NAMES:
        return "task_manager"
    if tool_name in _SCHEDULE_MUTATION_TOOL_NAMES:
        return "schedule"
    if tool_name == "todo_write":
        return "turn_state"
    tool = context.tool_registry.get(tool_name)
    if tool is not None:
        if tool_input is not None:
            try:
                parsed = tool.input_model.model_validate(tool_input)
                if tool.is_concurrency_safe(parsed):
                    return None
            except Exception:
                pass
        explicit_group = getattr(tool, "execution_group", None)
        if explicit_group:
            return str(explicit_group)
        if getattr(tool, "parallel_safe", True) is False:
            return f"tool:{tool_name}"
    return None


def _is_tool_call_concurrency_safe(
    context: QueryContext,
    prepared: _PreparedToolCall,
    *,
    group: str | None = None,
) -> bool:
    if group is not None:
        return False
    tool = context.tool_registry.get(prepared.tool_name)
    if tool is None:
        return True
    try:
        parsed = tool.input_model.model_validate(prepared.tool_input)
        return bool(tool.is_concurrency_safe(parsed))
    except Exception:
        return bool(getattr(tool, "parallel_safe", True))


def _metadata_list(metadata: dict[str, object] | None, key: str) -> list[str]:
    if not isinstance(metadata, dict):
        return []
    value = metadata.get(key)
    if not isinstance(value, list):
        return []
    return [str(item).strip().lower() for item in value if str(item).strip()]


def _metadata_dict(metadata: dict[str, object] | None, key: str) -> dict[str, object]:
    if not isinstance(metadata, dict):
        return {}
    value = metadata.get(key)
    return value if isinstance(value, dict) else {}


def _has_selected_skill(metadata: dict[str, object] | None, *needles: str) -> bool:
    selected = (
        _metadata_list(metadata, "selected_skill_ids")
        + _metadata_list(metadata, "required_skill_ids")
        + _metadata_list(metadata, "invoked_skills")
    )
    if not selected:
        return False
    normalized_needles = tuple(needle.lower() for needle in needles)
    return any(any(needle in skill_id for needle in normalized_needles) for skill_id in selected)


def _has_canvas_context(metadata: dict[str, object] | None) -> bool:
    canvas_request = _metadata_dict(metadata, "canvas_request")
    canvas_context = _metadata_dict(metadata, "canvas_context")
    return bool(canvas_request or canvas_context)


def _has_media_context(metadata: dict[str, object] | None) -> bool:
    if _has_selected_skill(metadata, "hypit"):
        return False
    canvas_request = _metadata_dict(metadata, "canvas_request")
    request_kind = str(canvas_request.get("kind") or "").lower()
    if request_kind in {"image_generation", "video_generation", "audio_generation", "music_generation"}:
        return True
    if _has_selected_skill(metadata, "image", "video", "media", "drama", "visual", "shot"):
        return True
    if bool(_metadata_list(metadata, "mentioned_media_inputs")):
        return True
    if bool(_metadata_list(metadata, "recent_media_inputs")):
        return True
    return False


def _has_schedule_context(metadata: dict[str, object] | None) -> bool:
    scheduled_run = _metadata_dict(metadata, "scheduled_run")
    if scheduled_run.get("scheduled_run_id"):
        return bool(scheduled_run.get("allow_schedule_management"))
    return _has_selected_skill(metadata, "automation", "schedule", "cron")


def _has_mcp_context(context: QueryContext) -> bool:
    mcp_servers = _metadata_dict(context.tool_metadata, "mcp_servers")
    if mcp_servers:
        return True
    return _has_selected_skill(context.tool_metadata, "mcp")


def _tool_schema_selected_for_context(tool_name: str, context: QueryContext) -> bool:
    metadata = context.tool_metadata
    if isinstance(metadata, dict):
        disallowed = {str(x).strip().lower() for x in (metadata.get("preset_disallowed_tools") or ()) if str(x).strip()}
        if tool_name.lower() in disallowed:
            return False
        allowed = {str(x).strip().lower() for x in (metadata.get("preset_allowed_tools") or ()) if str(x).strip()}
        if allowed and tool_name.lower() not in allowed:
            return False

    tool = context.tool_registry.get(tool_name)
    if tool is not None:
        predicate_result = tool.when(context)
        if predicate_result is not None:
            return bool(predicate_result)

    if tool_name in CORE_TOOL_SCHEMA_NAMES:
        return True
    # Dynamically activated tools (from `tool_search`, `agent` delegation, or loaded skills).
    invoked_tools = _metadata_list(metadata, "invoked_tools") + _metadata_list(metadata, "required_tools")
    if tool_name.lower() in invoked_tools:
        if tool_name == "agent":
            depth = int((metadata or {}).get("subagent_depth") or 0)
            max_depth = int((metadata or {}).get("subagent_max_depth") or 2)
            if depth >= max_depth:
                return False
        return True
    if tool_name.startswith("connector__"):
        return bool(_metadata_list(metadata, "selected_connector_ids"))
    if tool_name.startswith("canvas_"):
        return _has_canvas_context(metadata)
    if tool_name in MEDIA_TOOL_SCHEMA_NAMES:
        return _has_media_context(metadata)
    if tool_name in SCHEDULE_TOOL_SCHEMA_NAMES:
        return _has_schedule_context(metadata)
    if tool_name in TASK_TOOL_SCHEMA_NAMES:
        if tool_name == "agent":
            depth = int((metadata or {}).get("subagent_depth") or 0)
            max_depth = int((metadata or {}).get("subagent_max_depth") or 2)
            if depth >= max_depth:
                return False
            return (
                bool(metadata and metadata.get("enable_subagents"))
                or _has_selected_skill(metadata, "agent", "task", "team", "project", "orchestrator")
            )
        return _has_selected_skill(metadata, "agent", "task", "team", "project", "orchestrator")
    if tool_name in FORM_TOOL_SCHEMA_NAMES:
        return _has_selected_skill(metadata, "form", "survey", "brief", "marketing", "drama", "ad", "design")
    if tool_name in PLAN_TOOL_SCHEMA_NAMES:
        return _has_selected_skill(metadata, "plan")
    if tool_name in MCP_TOOL_SCHEMA_NAMES:
        return _has_mcp_context(context)
    if tool_name in MEMORY_TOOL_SCHEMA_NAMES:
        return _has_selected_skill(metadata, "memory", "viking", "recall")
    if tool_name == "workflow":
        return _has_selected_skill(metadata, "workflow", "orchestrator")
    if tool_name == "ralph":
        return _has_selected_skill(metadata, "ralph")
    return False


def _tool_schemas_for_context(context: QueryContext) -> list[dict[str, Any]]:
    schemas = [
        tool.to_api_schema()
        for tool in context.tool_registry.list_tools()
        if _tool_available_for_context(tool.name, context)
        and _tool_schema_selected_for_context(tool.name, context)
    ]
    if schemas:
        # [Claude Code Pattern 13.2 / Anthropic Prompt Caching]
        # 为最后一个工具注入缓存标记，锁定庞大的 Tools 协议层 (通常节省 2k~5k Tokens)
        schemas[-1]["cache_control"] = {"type": "ephemeral"}
    return schemas


_TOOL_RATIONALE_FIELDS = ("rationale", "purpose", "thought")


@dataclass(frozen=True)
class _PreparedToolCall:
    tool_name: str
    tool_use_id: str
    tool_input: dict[str, Any]
    rationale: str | None
    display_name: str | None
    start_message: str | None


def _tool_input_fields(tool: BaseTool) -> set[str]:
    fields = getattr(tool.input_model, "model_fields", None)
    if isinstance(fields, dict):
        return set(fields)
    legacy_fields = getattr(tool.input_model, "__fields__", None)
    if isinstance(legacy_fields, dict):
        return set(legacy_fields)
    return set()


def _split_tool_display_context(
    tool: BaseTool | None,
    raw_input: dict[str, Any],
) -> tuple[dict[str, Any], str | None, str | None, str | None]:
    clean_input = dict(raw_input)
    if tool is None:
        return clean_input, None, None, None

    input_fields = _tool_input_fields(tool)
    rationale: str | None = None
    for field_name in _TOOL_RATIONALE_FIELDS:
        if field_name in input_fields:
            value = clean_input.get(field_name)
            if rationale is None and isinstance(value, str) and value.strip():
                rationale = value.strip()
            continue
        value = clean_input.pop(field_name, None)
        if rationale is None and isinstance(value, str) and value.strip():
            rationale = value.strip()

    display_label = tool.display_label() if callable(getattr(tool, "display_label", None)) else None
    start_message = tool.start_message() if callable(getattr(tool, "start_message", None)) else None
    return clean_input, rationale, display_label, start_message


def _stringify_ask_user_scalar(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return None


def _normalize_ask_user_question_input(raw_input: dict[str, Any]) -> dict[str, Any]:
    clean_input = dict(raw_input)
    for key in ("question", "purpose"):
        normalized = _stringify_ask_user_scalar(clean_input.get(key))
        if normalized is not None:
            clean_input[key] = normalized

    questions = clean_input.get("questions")
    if not isinstance(questions, list):
        return clean_input

    normalized_questions: list[Any] = []
    for question in questions:
        if not isinstance(question, dict):
            normalized_questions.append(question)
            continue
        next_question = dict(question)
        for key in ("id", "question"):
            normalized = _stringify_ask_user_scalar(next_question.get(key))
            if normalized is not None:
                next_question[key] = normalized
        options = next_question.get("options")
        if isinstance(options, list):
            normalized_options: list[Any] = []
            for option in options:
                if not isinstance(option, dict):
                    normalized_options.append(option)
                    continue
                next_option = dict(option)
                for key in ("label", "value"):
                    normalized = _stringify_ask_user_scalar(next_option.get(key))
                    if normalized is not None:
                        next_option[key] = normalized
                normalized_options.append(next_option)
            next_question["options"] = normalized_options
        normalized_questions.append(next_question)
    clean_input["questions"] = normalized_questions
    return clean_input


def _prepare_tool_call(
    context: QueryContext,
    tool_call: Any,
    *,
    rationale_fallback: str | None = None,
) -> _PreparedToolCall:
    tool = context.tool_registry.get(tool_call.name)
    raw_input = tool_call.input if isinstance(tool_call.input, dict) else {}
    if tool_call.name == "ask_user_question":
        raw_input = _normalize_ask_user_question_input(raw_input)
    clean_input, rationale, display_name, start_message = _split_tool_display_context(tool, raw_input)
    if rationale is None and isinstance(rationale_fallback, str) and rationale_fallback.strip():
        rationale = rationale_fallback.strip()[:800]
    if tool is not None:
        tool_call.input = clean_input
    return _PreparedToolCall(
        tool_name=tool_call.name,
        tool_use_id=tool_call.id,
        tool_input=clean_input,
        rationale=rationale,
        display_name=display_name,
        start_message=start_message,
    )


def _clean_tool_input_for_execution(
    context: QueryContext,
    tool_name: str,
    tool_input: dict[str, object],
) -> dict[str, object]:
    if tool_name == "ask_user_question":
        return _normalize_ask_user_question_input(dict(tool_input))
    tool = context.tool_registry.get(tool_name)
    clean_input, _, _, _ = _split_tool_display_context(tool, dict(tool_input))
    return clean_input


def _extract_completion_token_limit(exc: Exception) -> int | None:
    """Parse provider errors such as "supports at most 128000 completion tokens"."""
    text = str(exc).lower().replace(",", "")
    patterns = (
        r"supports at most\s+(\d+)\s+completion tokens",
        r"at most\s+(\d+)\s+completion tokens",
        r"max(?:imum)?(?:_completion)?[_\s-]tokens.*?(?:<=|less than or equal to|at most)\s+(\d+)",
    )
    for pattern in patterns:
        match = re.search(pattern, text)
        if match:
            try:
                return max(1, int(match.group(1)))
            except ValueError:
                return None
    return None


def _is_completion_token_limit_error(exc: Exception) -> bool:
    text = str(exc).lower()
    return (
        ("max_tokens" in text or "max_completion_tokens" in text)
        and ("too large" in text or "at most" in text or "completion tokens" in text)
    )


class MaxTurnsExceeded(RuntimeError):
    """Raised when the agent exceeds the configured max_turns for one user prompt."""

    def __init__(self, max_turns: int) -> None:
        super().__init__(f"Exceeded maximum turn limit ({max_turns})")
        self.max_turns = max_turns


class QueryCancelled(RuntimeError):
    """Raised when a query cancellation token is tripped."""


@dataclass
class QueryContext:
    """Context shared across a query run."""

    api_client: SupportsStreamingMessages
    tool_registry: ToolRegistry
    permission_checker: PermissionChecker
    cwd: Path
    model: str
    system_prompt: str
    max_tokens: int
    effort: str | None = None
    context_window_tokens: int | None = None
    auto_compact_threshold_tokens: int | None = None
    permission_prompt: PermissionPrompt | None = None
    ask_user_prompt: AskUserPrompt | None = None
    max_turns: int | None = 200
    hook_executor: HookExecutor | None = None
    tool_metadata: dict[str, object] | None = None
    cancellation_token: CancellationToken | None = None
    inbox: AgentInbox | None = None
    steer_poller: Callable[[], Awaitable[list[str]] | list[str]] | None = None
    max_parallel_tool_calls: int = 8
    auto_drain_subagents: bool = True
    wrap_up_before_max_turns: int = 0


def _append_capped_unique(bucket: list[Any], value: Any, *, limit: int) -> None:
    if value in bucket:
        bucket.remove(value)
    bucket.append(value)
    if len(bucket) > limit:
        del bucket[:-limit]


def _task_focus_state(tool_metadata: dict[str, object] | None) -> dict[str, object]:
    if tool_metadata is None:
        return {}
    value = tool_metadata.setdefault(
        "task_focus_state",
        {
            "goal": "",
            "recent_goals": [],
            "active_artifacts": [],
            "verified_state": [],
            "next_step": "",
        },
    )
    if isinstance(value, dict):
        value.setdefault("goal", "")
        value.setdefault("recent_goals", [])
        value.setdefault("active_artifacts", [])
        value.setdefault("verified_state", [])
        value.setdefault("next_step", "")
        return value
    replacement = {
        "goal": "",
        "recent_goals": [],
        "active_artifacts": [],
        "verified_state": [],
        "next_step": "",
    }
    tool_metadata["task_focus_state"] = replacement
    return replacement


def _summarize_focus_text(text: str) -> str:
    normalized = " ".join(text.split())
    if not normalized:
        return ""
    return normalized[:240]


def remember_user_goal(
    tool_metadata: dict[str, object] | None,
    prompt: str,
) -> None:
    state = _task_focus_state(tool_metadata)
    summary = _summarize_focus_text(prompt)
    if not summary:
        return
    recent_goals = state.setdefault("recent_goals", [])
    if isinstance(recent_goals, list):
        _append_capped_unique(recent_goals, summary, limit=MAX_TRACKED_USER_GOALS)
    state["goal"] = summary


def _remember_active_artifact(
    tool_metadata: dict[str, object] | None,
    artifact: str,
) -> None:
    normalized = artifact.strip()
    if not normalized:
        return
    state = _task_focus_state(tool_metadata)
    artifacts = state.setdefault("active_artifacts", [])
    if isinstance(artifacts, list):
        _append_capped_unique(artifacts, normalized[:240], limit=MAX_TRACKED_ACTIVE_ARTIFACTS)


def _remember_verified_work(
    tool_metadata: dict[str, object] | None,
    entry: str,
) -> None:
    normalized = entry.strip()
    if not normalized:
        return
    bucket = _tool_metadata_bucket(tool_metadata, "recent_verified_work")
    _append_capped_unique(bucket, normalized[:320], limit=MAX_TRACKED_VERIFIED_WORK)
    state = _task_focus_state(tool_metadata)
    verified_state = state.setdefault("verified_state", [])
    if isinstance(verified_state, list):
        _append_capped_unique(verified_state, normalized[:320], limit=MAX_TRACKED_VERIFIED_WORK)


def _tool_metadata_bucket(
    tool_metadata: dict[str, object] | None,
    key: str,
) -> list[Any]:
    if tool_metadata is None:
        return []
    value = tool_metadata.setdefault(key, [])
    if isinstance(value, list):
        return value
    replacement: list[Any] = []
    tool_metadata[key] = replacement
    return replacement


def _remember_read_file(
    tool_metadata: dict[str, object] | None,
    *,
    path: str,
    offset: int,
    limit: int,
    output: str,
) -> None:
    bucket = _tool_metadata_bucket(tool_metadata, "read_file_state")
    preview_lines = [line.strip() for line in output.splitlines()[:6] if line.strip()]
    entry = {
        "path": path,
        "span": f"lines {offset + 1}-{offset + limit}",
        "preview": " | ".join(preview_lines)[:320],
        "timestamp": time.time(),
    }
    if isinstance(bucket, list):
        bucket[:] = [
            existing
            for existing in bucket
            if not isinstance(existing, dict) or str(existing.get("path") or "") != path
        ]
        bucket.append(entry)
        if len(bucket) > MAX_TRACKED_READ_FILES:
            del bucket[:-MAX_TRACKED_READ_FILES]


def _remember_skill_invocation(
    tool_metadata: dict[str, object] | None,
    *,
    skill_name: str,
) -> None:
    bucket = _tool_metadata_bucket(tool_metadata, "invoked_skills")
    normalized = skill_name.strip()
    if not normalized:
        return
    if normalized in bucket:
        bucket.remove(normalized)
    bucket.append(normalized)
    if len(bucket) > MAX_TRACKED_SKILLS:
        del bucket[:-MAX_TRACKED_SKILLS]


def _remember_invoked_tools(
    tool_metadata: dict[str, object] | None,
    tool_names: list[str] | tuple[str, ...],
) -> None:
    """Activate deferred tool schemas for the following model steps."""
    bucket = _tool_metadata_bucket(tool_metadata, "invoked_tools")
    for raw in tool_names:
        name = str(raw or "").strip().lower()
        if not name:
            continue
        if name in bucket:
            bucket.remove(name)
        bucket.append(name)
    if len(bucket) > MAX_TRACKED_INVOKED_TOOLS:
        del bucket[:-MAX_TRACKED_INVOKED_TOOLS]


def _remember_async_agent_activity(
    tool_metadata: dict[str, object] | None,
    *,
    tool_name: str,
    tool_input: dict[str, object],
    output: str,
) -> None:
    bucket = _tool_metadata_bucket(tool_metadata, "async_agent_state")
    if tool_name == "agent":
        description = str(tool_input.get("description") or tool_input.get("prompt") or "").strip()
        summary = f"Spawned async agent. {description}".strip()
        if output.strip():
            summary = f"{summary} [{output.strip()[:180]}]".strip()
    elif tool_name == "send_message":
        target = str(tool_input.get("task_id") or "").strip()
        summary = f"Sent follow-up message to async agent {target}".strip()
    else:
        summary = output.strip()[:220] or f"Async agent activity via {tool_name}"
    bucket.append(summary)
    if len(bucket) > MAX_TRACKED_ASYNC_AGENT_EVENTS:
        del bucket[:-MAX_TRACKED_ASYNC_AGENT_EVENTS]


def _parse_spawned_agent_identity(
    output: str,
    metadata: dict[str, object] | None = None,
) -> tuple[str, str] | None:
    if isinstance(metadata, dict):
        agent_id = str(metadata.get("agent_id") or "").strip()
        task_id = str(metadata.get("task_id") or "").strip()
        if agent_id and task_id:
            return agent_id, task_id
    match = re.search(r"Spawned agent (.+?) \(task_id=(\S+?)(?:[,)]|$)", output.strip())
    if match is None:
        return None
    return match.group(1).strip(), match.group(2).strip()


def _remember_async_agent_task(
    tool_metadata: dict[str, object] | None,
    *,
    tool_name: str,
    tool_input: dict[str, object],
    output: str,
    result_metadata: dict[str, object] | None = None,
) -> None:
    if tool_name != "agent":
        return
    identity = _parse_spawned_agent_identity(output, result_metadata)
    if identity is None:
        return
    agent_id, task_id = identity
    bucket = _tool_metadata_bucket(tool_metadata, "async_agent_tasks")
    description = str(tool_input.get("description") or tool_input.get("prompt") or "").strip()
    entry = {
        "agent_id": agent_id,
        "task_id": task_id,
        "description": description[:240],
        "status": "spawned",
        "notification_sent": False,
        "spawned_at": time.time(),
    }
    bucket[:] = [
        existing
        for existing in bucket
        if not isinstance(existing, dict) or str(existing.get("task_id") or "") != task_id
    ]
    bucket.append(entry)
    if len(bucket) > MAX_TRACKED_ASYNC_AGENT_TASKS:
        del bucket[:-MAX_TRACKED_ASYNC_AGENT_TASKS]


def _remember_work_log(
    tool_metadata: dict[str, object] | None,
    *,
    entry: str,
) -> None:
    bucket = _tool_metadata_bucket(tool_metadata, "recent_work_log")
    normalized = entry.strip()
    if not normalized:
        return
    bucket.append(normalized[:320])
    if len(bucket) > MAX_TRACKED_WORK_LOG:
        del bucket[:-MAX_TRACKED_WORK_LOG]


def _update_plan_mode(tool_metadata: dict[str, object] | None, mode: str) -> None:
    if tool_metadata is None:
        return
    tool_metadata["permission_mode"] = mode


_TOOL_CARRYOVER_HANDLERS: dict[str, Callable[..., None]] = {}


def register_tool_carryover_handler(tool_name: str, handler: Callable[..., None]) -> None:
    """Register a custom post-execute carryover handler for *tool_name*."""
    _TOOL_CARRYOVER_HANDLERS[tool_name.strip().lower()] = handler


def _record_tool_carryover(
    context: QueryContext,
    *,
    tool_name: str,
    tool_input: dict[str, object],
    tool_output: str,
    tool_result_metadata: dict[str, object] | None,
    is_error: bool,
    resolved_file_path: str | None,
) -> None:
    if is_error:
        return
    custom_handler = _TOOL_CARRYOVER_HANDLERS.get(tool_name.strip().lower())
    if custom_handler is not None:
        custom_handler(
            context,
            tool_name=tool_name,
            tool_input=tool_input,
            tool_output=tool_output,
            tool_result_metadata=tool_result_metadata,
            resolved_file_path=resolved_file_path,
        )
    if resolved_file_path is not None:
        _remember_active_artifact(context.tool_metadata, resolved_file_path)
        if tool_name in {"write_file", "edit_file", "apply_patch"} and (
            "SKILL.md" in resolved_file_path or "/skills/" in resolved_file_path.replace("\\", "/")
        ):
            try:
                from openharness.skills.loader import invalidate_skill_cache

                invalidate_skill_cache()
            except Exception:
                pass
    if tool_name == "read_file" and resolved_file_path is not None:
        offset = int(tool_input.get("offset") or 0)
        limit = int(tool_input.get("limit") or 200)
        _remember_read_file(
            context.tool_metadata,
            path=resolved_file_path,
            offset=offset,
            limit=limit,
            output=tool_output,
        )
        _remember_verified_work(
            context.tool_metadata,
            f"Inspected file {resolved_file_path} (lines {offset + 1}-{offset + limit})",
        )
    elif tool_name == "skill":
        _remember_skill_invocation(
            context.tool_metadata,
            skill_name=str(tool_input.get("name") or ""),
        )
        skill_name = str(tool_input.get("name") or "").strip()
        if skill_name:
            _remember_active_artifact(context.tool_metadata, f"skill:{skill_name}")
            _remember_verified_work(context.tool_metadata, f"Loaded skill {skill_name}")
        # Auto-activate deferred tool names only when explicitly code-quoted in the loaded
        # skill (e.g. `ask_user_form`), avoiding false positives on prose words like "brief".
        mentioned_deferred = [
            deferred_name
            for deferred_name in DEFERRED_TOOL_SCHEMA_NAMES
            if re.search(rf"`{re.escape(deferred_name)}`", tool_output or "")
        ]
        if mentioned_deferred:
            _remember_invoked_tools(context.tool_metadata, mentioned_deferred)
    elif tool_name == "tool_search":
        activated = (tool_result_metadata or {}).get("activated_tools")
        if isinstance(activated, list):
            _remember_invoked_tools(context.tool_metadata, [str(item) for item in activated])
    elif tool_name in {"agent", "send_message"}:
        if tool_name == "agent":
            _remember_invoked_tools(context.tool_metadata, SUBAGENT_CONTROL_TOOL_NAMES)
        _remember_async_agent_activity(
            context.tool_metadata,
            tool_name=tool_name,
            tool_input=tool_input,
            output=tool_output,
        )
        _remember_async_agent_task(
            context.tool_metadata,
            tool_name=tool_name,
            tool_input=tool_input,
            output=tool_output,
            result_metadata=tool_result_metadata,
        )
        description = str(tool_input.get("description") or tool_input.get("prompt") or tool_name).strip()
        _remember_verified_work(
            context.tool_metadata,
            f"Confirmed async-agent activity via {tool_name}: {description[:180]}",
        )
    elif tool_name == "enter_plan_mode":
        _update_plan_mode(context.tool_metadata, "plan")
    elif tool_name == "exit_plan_mode":
        _update_plan_mode(context.tool_metadata, "default")
    elif tool_name == "web_fetch":
        url = str(tool_input.get("url") or "").strip()
        if url:
            _remember_active_artifact(context.tool_metadata, url)
            _remember_verified_work(context.tool_metadata, f"Fetched remote content from {url}")
    elif tool_name == "web_search":
        query = str(tool_input.get("query") or "").strip()
        if query:
            _remember_verified_work(context.tool_metadata, f"Ran web search for {query[:180]}")
    elif tool_name == "glob":
        pattern = str(tool_input.get("pattern") or "").strip()
        if pattern:
            _remember_verified_work(context.tool_metadata, f"Expanded glob pattern {pattern[:180]}")
    elif tool_name == "grep":
        pattern = str(tool_input.get("pattern") or "").strip()
        if pattern:
            _remember_verified_work(context.tool_metadata, f"Checked repository matches for grep pattern {pattern[:180]}")
    elif tool_name == "bash":
        command = str(tool_input.get("command") or "").strip()
        summary = tool_output.splitlines()[0].strip() if tool_output.strip() else "no output"
        _remember_verified_work(
            context.tool_metadata,
            f"Ran bash command {command[:160]} [{summary[:120]}]",
        )
    if tool_name == "read_file" and resolved_file_path is not None:
        _remember_work_log(
            context.tool_metadata,
            entry=f"Read file {resolved_file_path}",
        )
    elif tool_name == "bash":
        command = str(tool_input.get("command") or "").strip()
        summary = tool_output.splitlines()[0].strip() if tool_output.strip() else "no output"
        _remember_work_log(
            context.tool_metadata,
            entry=f"Ran bash: {command[:160]} [{summary[:120]}]",
        )
    elif tool_name == "grep":
        pattern = str(tool_input.get("pattern") or "").strip()
        _remember_work_log(
            context.tool_metadata,
            entry=f"Searched with grep pattern={pattern[:160]}",
        )
    elif tool_name == "skill":
        _remember_work_log(
            context.tool_metadata,
            entry=f"Loaded skill {str(tool_input.get('name') or '').strip()}",
        )
    elif tool_name in {"agent", "send_message"}:
        _remember_work_log(
            context.tool_metadata,
            entry=f"Async agent action via {tool_name}",
        )
    elif tool_name == "enter_plan_mode":
        _remember_work_log(context.tool_metadata, entry="Entered plan mode")
    elif tool_name == "exit_plan_mode":
        _remember_work_log(context.tool_metadata, entry="Exited plan mode")


def _tool_artifact_dir(workspace_dir: Path | None = None) -> Path:
    if workspace_dir is not None:
        try:
            artifact_dir = workspace_dir.resolve() / ".openharness" / "tool_artifacts"
            artifact_dir.mkdir(parents=True, exist_ok=True)
            return artifact_dir
        except OSError:
            pass
    artifact_dir = get_data_dir() / "tool_artifacts"
    artifact_dir.mkdir(parents=True, exist_ok=True)
    return artifact_dir


def _safe_tool_artifact_name(tool_name: str) -> str:
    normalized = re.sub(r"[^A-Za-z0-9_.-]+", "_", tool_name.strip())
    return (normalized or "tool")[:80]


def _offload_tool_output_if_needed(
    *,
    tool_name: str,
    tool_use_id: str,
    output: str,
    workspace_dir: Path | None = None,
    expose_artifact_path: bool = True,
    sandbox_workspace_dir: str | None = None,
    images: list[ImageBlock] | None = None,
) -> tuple[str, Path | None]:
    del images
    inline_limit = tool_output_inline_chars()
    inline_token_limit = tool_output_inline_tokens()
    if not should_offload_tool_output(
        tool_name,
        output,
        max_inline_chars=inline_limit,
        max_inline_tokens=inline_token_limit,
    ):
        return output, None

    artifact_path = (
        _tool_artifact_dir(workspace_dir)
        / f"{time.strftime('%Y%m%d-%H%M%S')}-{_safe_tool_artifact_name(tool_name)}-{uuid4().hex[:12]}.txt"
    )
    artifact_path.write_text(output, encoding="utf-8", errors="replace")
    preview = retain_tool_output_preview(
        output,
        tool_output_preview_chars(),
        max_tokens=tool_output_preview_tokens(),
    )
    omitted = max(0, len(output) - len(preview))
    inline = (
        "[Tool output truncated]\n"
        f"Tool: {tool_name}\n"
        f"Tool use id: {tool_use_id}\n"
        f"Original size: {len(output)} chars\n"
        f"Inline preview: {len(preview)} chars (head + tail)"
    )
    displayed_path: str | None = None
    if expose_artifact_path:
        displayed_path = str(artifact_path)
    elif sandbox_workspace_dir and str(sandbox_workspace_dir).strip().startswith("/"):
        displayed_path = (
            f"{str(sandbox_workspace_dir).strip().rstrip('/')}/.openharness/tool_artifacts/{artifact_path.name}"
        )
    if displayed_path:
        inline = inline.replace(
            f"Inline preview: {len(preview)} chars (head + tail)",
            f"Full output saved to: {displayed_path}\n"
            "Retrieval hint: Use read_file (with offset and limit) or grep on the saved path to inspect omitted sections.\n"
            f"Inline preview: {len(preview)} chars (head + tail)",
        )
    if omitted:
        inline += f" ({omitted} chars omitted)"
    if preview:
        inline += f"\n\nPreview:\n{preview}"
    return inline, artifact_path


_REPEAT_TOOL_PREVIEW_LIMIT = 500
_REPEAT_TOOL_THRESHOLDS = (3, 5, 8)


DEFAULT_EXCLUDED_REPEAT_TOOLS: frozenset[str] = frozenset(
    {"todo_write", "task_board", "plan_enter", "plan_exit", "ask_user_question", "goal"}
)


class RepeatToolTracker:
    """Detect consecutive identical tool invocations and emit escalation reminders."""

    def __init__(
        self,
        *,
        thresholds: tuple[int, ...] = _REPEAT_TOOL_THRESHOLDS,
        exclude: set[str] | frozenset[str] | None = None,
        include: set[str] | frozenset[str] | None = None,
    ) -> None:
        self._thresholds = thresholds
        self._exclude = (
            {item.strip().lower() for item in exclude}
            if exclude is not None
            else set(DEFAULT_EXCLUDED_REPEAT_TOOLS)
        )
        self._include = {item.strip().lower() for item in include} if include is not None else None
        self._last_key: tuple[str, str] | None = None
        self._streak = 0
        self._error_streaks: dict[str, int] = {}
        self._error_thresholds: tuple[int, ...] = (3, 5)

    @property
    def streak(self) -> int:
        return self._streak

    def reset(self) -> None:
        """Reset repeat tracking (e.g., when a new user steer/prompt arrives)."""
        self._last_key = None
        self._streak = 0
        self._error_streaks.clear()

    def record_call(self, tool_name: str, tool_input: dict[str, Any] | Any) -> str | None:
        normalized_name = (tool_name or "").strip().lower()
        if normalized_name in self._exclude:
            # Transparent bookkeeping call: neither increments nor resets the active streak
            return None
        if self._include is not None and normalized_name not in self._include:
            return None
        try:
            canonical_args = json.dumps(
                tool_input if tool_input is not None else {},
                sort_keys=True,
                ensure_ascii=False,
                separators=(",", ":"),
                default=str,
            )
        except TypeError:
            canonical_args = repr(tool_input)

        key = (tool_name, canonical_args)
        if key == self._last_key:
            self._streak += 1
        else:
            self._last_key = key
            self._streak = 1

        if self._streak < self._thresholds[0]:
            return None
        should_notify = (
            self._streak in self._thresholds
            or (self._streak > self._thresholds[-1] and (self._streak - self._thresholds[-1]) % 4 == 0)
        )
        if not should_notify:
            return None

        if self._streak <= self._thresholds[0]:
            return (
                f"[Repeat Tool Notice] Tool '{tool_name}' was called with identical arguments "
                f"{self._streak} consecutive times. Avoid repeating the exact same call; review the "
                "prior result, adjust parameters, or explain the blocker."
            )

        preview = canonical_args[:_REPEAT_TOOL_PREVIEW_LIMIT]
        if len(canonical_args) > _REPEAT_TOOL_PREVIEW_LIMIT:
            preview += "..."
        return (
            f"[Repeat Tool Warning] Tool '{tool_name}' has been called with identical arguments "
            f"{self._streak} consecutive times (args={preview}). Stop repeating this call; "
            "switch strategy, change inputs, or report why you are blocked."
        )

    def record_batch(self, calls: list[tuple[str, Any]]) -> str | None:
        reminder: str | None = None
        for tool_name, tool_input in calls:
            msg = self.record_call(tool_name, tool_input)
            if msg is not None:
                reminder = msg
        return reminder

    def record_results(self, results: list[tuple[str, bool, str]]) -> str | None:
        """Track consecutive tool failures per tool and emit strategy-change warnings."""
        warning: str | None = None
        for tool_name, is_error, output in results:
            normalized_name = (tool_name or "").strip().lower()
            if normalized_name in self._exclude:
                continue
            if self._include is not None and normalized_name not in self._include:
                continue
            if not is_error:
                self._error_streaks[normalized_name] = 0
                continue
            streak = self._error_streaks.get(normalized_name, 0) + 1
            self._error_streaks[normalized_name] = streak
            should_notify = (
                streak in self._error_thresholds
                or (streak > self._error_thresholds[-1] and (streak - self._error_thresholds[-1]) % 3 == 0)
            )
            if should_notify:
                preview = " ".join(str(output or "").split())[:240]
                warning = (
                    f"[Consecutive Tool Failure Warning] Tool '{tool_name}' has failed {streak} "
                    f"consecutive times (latest error: {preview}). Stop retrying the same approach; "
                    "change parameters, use a different tool/fallback, or conclude with the blocker."
                )
        return warning


def _has_root_subagent_runtime(context: QueryContext) -> bool:
    metadata = context.tool_metadata if isinstance(context.tool_metadata, dict) else None
    if metadata is None or metadata.get("subagent_id"):
        return False
    return metadata.get("subagent_runtime") is not None


def _drain_subagent_events(context: QueryContext) -> list[AgentProgressEvent]:
    if not _has_root_subagent_runtime(context):
        return []
    runtime = (context.tool_metadata or {}).get("subagent_runtime")
    if runtime is not None and hasattr(runtime, "drain_events"):
        return list(runtime.drain_events())
    return []


def _snapshot_completed_messages(
    messages: list[ConversationMessage],
) -> list[ConversationMessage]:
    """Deep-copy completed conversation turns safe for forked subagent inheritance."""
    trimmed = list(messages)
    while trimmed and trimmed[-1].role == "assistant" and trimmed[-1].tool_uses:
        trimmed.pop()
    return [msg.model_copy(deep=True) for msg in trimmed]


async def _poll_external_steers(context: QueryContext, inbox: AgentInbox) -> None:
    poller = context.steer_poller
    if poller is None:
        return
    try:
        items = poller()
        if inspect.isawaitable(items):
            items = await items
        for item in items or []:
            text = str(item or "").strip()
            if text:
                await inbox.steer(text, source="user")
    except Exception:
        log.debug("steer_poller failed", exc_info=True)


def _format_inbox_message_text(msg: InboxMessage) -> str:
    text = msg.content if isinstance(msg.content, str) else str(msg.content)
    stripped = text.lstrip()
    if (
        msg.source.startswith("subagent:")
        or stripped.startswith("<task-notification>")
        or stripped.startswith("[Message from ")
    ):
        return text
    return f"[User Steer]\n{text}"


def _append_inbox_to_messages(
    messages: list[ConversationMessage],
    claimed: list[InboxMessage],
) -> None:
    if not claimed:
        return
    combined = "\n\n".join(_format_inbox_message_text(msg) for msg in claimed)
    if messages and messages[-1].role == "user":
        messages[-1] = messages[-1].model_copy(
            update={"content": [*messages[-1].content, TextBlock(text=combined)]}
        )
    else:
        messages.append(ConversationMessage.from_user_text(combined))


async def run_query(
    context: QueryContext,
    messages: list[ConversationMessage],
) -> AsyncIterator[tuple[StreamEvent, UsageSnapshot | None]]:
    """Run the conversation loop until the model stops requesting tools.

    Auto-compaction is checked at the start of each turn.  When the
    estimated token count exceeds the model's auto-compact threshold,
    the engine first tries a cheap microcompact (clearing old tool result
    content) and, if that is not enough, performs a full LLM-based
    summarization of older messages.
    """
    from openharness.services.compact import (
        AutoCompactState,
        auto_compact_if_needed,
    )

    inbox = context.inbox or AgentInbox()
    compact_state = AutoCompactState()
    consecutive_reactive_compacts = 0
    max_reactive_compacts_per_turn = 2
    consecutive_empty_responses = 0
    image_offload_attempts = 0
    repeat_tracker = RepeatToolTracker()
    last_compaction_result: tuple[list[ConversationMessage], bool] = (messages, False)
    effective_max_tokens = _bounded_completion_tokens(
        context.max_tokens,
        context.context_window_tokens,
        model=context.model,
    )
    reported_token_clamp = False

    async def _stream_compaction(
        *,
        trigger: str,
        force: bool = False,
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[tuple[StreamEvent, UsageSnapshot | None]]:
        nonlocal last_compaction_result
        progress_queue: asyncio.Queue[CompactProgressEvent] = asyncio.Queue()

        async def _progress(event: CompactProgressEvent) -> None:
            await progress_queue.put(event)

        task = asyncio.create_task(
            auto_compact_if_needed(
                messages,
                api_client=context.api_client,
                model=context.model,
                system_prompt=context.system_prompt,
                tools=tools,
                state=compact_state,
                progress_callback=_progress,
                force=force,
                trigger=trigger,
                hook_executor=context.hook_executor,
                carryover_metadata=context.tool_metadata,
                context_window_tokens=context.context_window_tokens,
                auto_compact_threshold_tokens=context.auto_compact_threshold_tokens,
                max_output_tokens=effective_max_tokens,
            )
        )
        while True:
            try:
                event = await asyncio.wait_for(progress_queue.get(), timeout=0.05)
                yield event, None
            except asyncio.TimeoutError:
                if task.done():
                    break
                continue
        while not progress_queue.empty():
            yield progress_queue.get_nowait(), None
        last_compaction_result = await task
        return

    turn_count = 0
    while context.max_turns is None or turn_count < context.max_turns:
        turn_count += 1
        turn_trace = _RunTimingTrace(turn_id=f"turn_{uuid4().hex[:12]}", turn_index=turn_count)
        yield _progress_event(
            "turn_start",
            "",
            status="info",
            workspace=str((context.tool_metadata or {}).get("workspace_backend") or ""),
            metadata={"message_count": len(messages)},
            timing=turn_trace,
        ), None
        if _query_cancelled(context):
            yield _progress_event(
                "turn_aborted",
                "",
                status="error",
                workspace=str((context.tool_metadata or {}).get("workspace_backend") or ""),
                metadata={"reason": _query_cancel_reason(context)},
                timing=turn_trace,
            ), None
            return
        await _poll_external_steers(context, inbox)
        for sub_evt in _drain_subagent_events(context):
            yield sub_evt, None
        claimed_steers = inbox.claim_next_step()
        if claimed_steers:
            repeat_tracker.reset()
            _append_inbox_to_messages(messages, claimed_steers)
            for steered_msg in claimed_steers:
                if steered_msg.source == "user":
                    steer_text = (
                        steered_msg.content
                        if isinstance(steered_msg.content, str)
                        else str(steered_msg.content)
                    )
                    yield _progress_event(
                        "steer_applied",
                        f"已注入实时转向指令：{steer_text[:120]}",
                        status="info",
                        workspace=str((context.tool_metadata or {}).get("workspace_backend") or ""),
                        metadata={"message_id": steered_msg.id, "content": steer_text},
                        timing=turn_trace,
                    ), None
        if effective_max_tokens != context.max_tokens and not reported_token_clamp:
            reported_token_clamp = True
            yield StatusEvent(
                message=(
                    "Requested max_tokens="
                    f"{context.max_tokens} exceeds the safe per-request output cap; "
                    f"using {effective_max_tokens}."
                )
            ), None
        active_tool_schemas = _tool_schemas_for_context(context)
        if context.max_turns is not None and context.wrap_up_before_max_turns > 0:
            remaining_turns = context.max_turns - turn_count
            if remaining_turns == 0:
                active_tool_schemas = []
                messages.append(
                    ConversationMessage.from_user_text(
                        "[Final Turn Notice] This is your final turn and tools are now disabled. "
                        "Immediately write your complete findings and conclusions based on the information gathered so far, "
                        "clearly noting any gaps."
                    )
                )
            elif remaining_turns == context.wrap_up_before_max_turns:
                messages.append(
                    ConversationMessage.from_user_text(
                        f"[Budget Notice] You have {remaining_turns} turns remaining before your turn limit. "
                        "Stop exploratory tool calls and prepare your structured final summary now."
                    )
                )
        # --- auto-compact check before calling the model ---------------
        async for event, usage in _stream_compaction(trigger="auto", tools=active_tool_schemas):
            yield event, usage
        compacted_messages, was_compacted = last_compaction_result
        if compacted_messages is not messages:
            messages[:] = compacted_messages
        if was_compacted and isinstance(context.tool_metadata, dict):
            tracker = context.tool_metadata.get("prompt_context_tracker")
            if tracker is not None and hasattr(tracker, "notify_compacted"):
                tracker.notify_compacted()
        if isinstance(context.tool_metadata, dict):
            tracker = context.tool_metadata.get("prompt_context_tracker")
            dyn_snapshot = context.tool_metadata.get("dynamic_prompt_context_snapshot")
            if tracker is not None and dyn_snapshot is not None and hasattr(tracker, "consume_if_changed"):
                incremental_ctx = tracker.consume_if_changed(dyn_snapshot)
                if incremental_ctx:
                    messages.append(ConversationMessage.from_user_text(incremental_ctx))
        if context.hook_executor is not None:
            pre_step = await context.hook_executor.execute(
                HookEvent.PRE_STEP,
                {
                    "event": HookEvent.PRE_STEP.value,
                    "turn_index": turn_count,
                    "model": context.model,
                    "message_count": len(messages),
                },
            )
            if pre_step.blocked:
                yield ErrorEvent(message=pre_step.reason or "pre_step hook blocked turn"), None
                return
        # ---------------------------------------------------------------

        is_e2b_ws = str((context.tool_metadata or {}).get("workspace_backend") or "").lower() == "e2b"
        raw_max_images = (context.tool_metadata or {}).get("max_inline_images")
        if isinstance(raw_max_images, (int, float)) and int(raw_max_images) > 0:
            max_inline_images = int(raw_max_images)
            if count_inline_images(messages) > max_inline_images:
                preflight_offloaded = offload_oldest_images(
                    messages,
                    keep_recent_images=max_inline_images,
                    workspace_dir=_concrete_path(context.cwd),
                    expose_paths=not is_e2b_ws,
                )
                if preflight_offloaded > 0:
                    yield StatusEvent(
                        message=(
                            f"Offloaded {preflight_offloaded} older inline image(s) "
                            f"to stay within limit ({max_inline_images})."
                        )
                    ), None

        model_result: ModelTurnComplete | None = None
        try:
            async for item in stream_model_turn(
                context=context,
                messages=messages,
                effective_max_tokens=effective_max_tokens,
                tool_schemas=active_tool_schemas,
                heartbeat_seconds=AGENT_PROGRESS_HEARTBEAT_SECONDS,
                timing=turn_trace,
            ):
                if isinstance(item, ModelTurnComplete):
                    model_result = item
                    continue
                for sub_evt in _drain_subagent_events(context):
                    yield sub_evt, None
                yield item
            for sub_evt in _drain_subagent_events(context):
                yield sub_evt, None
        except Exception as exc:
            error_msg = str(exc)
            failure_detail = _safe_request_failure_detail(exc)
            if context.hook_executor is not None:
                await context.hook_executor.execute(
                    HookEvent.REQUEST_ERROR,
                    {
                        "event": HookEvent.REQUEST_ERROR.value,
                        "turn_index": turn_count,
                        "model": context.model,
                        "error": error_msg,
                    },
                )
            if _is_completion_token_limit_error(exc):
                supported_limit = _extract_completion_token_limit(exc)
                if supported_limit is not None and effective_max_tokens > supported_limit:
                    previous_max_tokens = effective_max_tokens
                    effective_max_tokens = supported_limit
                    yield StatusEvent(
                        message=(
                            f"Model rejected max_tokens={previous_max_tokens}; "
                            f"retrying with provider limit {effective_max_tokens}."
                        )
                    ), None
                    turn_count = max(0, turn_count - 1)
                    continue
            if image_offload_attempts < MAX_IMAGE_OFFLOAD_RETRIES and is_image_limit_error(exc):
                inline_count = count_inline_images(messages)
                if inline_count > 0:
                    reported_cap = extract_image_limit_from_error(exc)
                    if reported_cap is not None and inline_count > reported_cap:
                        offload_batch = max(1, inline_count - reported_cap)
                    else:
                        offload_batch = max(1, inline_count // 3)
                    offloaded_count = offload_oldest_images(
                        messages,
                        count=offload_batch,
                        workspace_dir=_concrete_path(context.cwd),
                        expose_paths=not is_e2b_ws,
                    )
                    if offloaded_count > 0:
                        image_offload_attempts += 1
                        yield StatusEvent(
                            message=(
                                f"Provider rejected multimodal payload ({inline_count} image(s)); "
                                f"offloaded {offloaded_count} older image(s) and retrying."
                            )
                        ), None
                        turn_count = max(0, turn_count - 1)
                        continue
            if consecutive_reactive_compacts < max_reactive_compacts_per_turn and _is_prompt_too_long_error(exc):
                consecutive_reactive_compacts += 1
                yield StatusEvent(message=REACTIVE_COMPACT_STATUS_MESSAGE), None
                async for event, usage in _stream_compaction(
                    trigger="reactive",
                    force=True,
                    tools=active_tool_schemas,
                ):
                    yield event, usage
                compacted_messages, was_compacted = last_compaction_result
                if compacted_messages is not messages:
                    messages[:] = compacted_messages
                if was_compacted:
                    if isinstance(context.tool_metadata, dict):
                        tracker = context.tool_metadata.get("prompt_context_tracker")
                        if tracker is not None and hasattr(tracker, "notify_compacted"):
                            tracker.notify_compacted()
                    turn_count = max(0, turn_count - 1)
                    continue
            if "connect" in error_msg.lower() or "timeout" in error_msg.lower() or "network" in error_msg.lower():
                yield ErrorEvent(
                    message=f"Network error: {error_msg}. Check your internet connection and try again.",
                    detail=failure_detail,
                ), None
            else:
                yield ErrorEvent(message=f"API error: {error_msg}", detail=failure_detail), None
            turn_metadata: dict[str, Any] = {"reason": error_msg, "stage": "model_request"}
            if failure_detail:
                turn_metadata["provider_error_detail"] = failure_detail
            yield _progress_event(
                "turn_aborted",
                "",
                status="error",
                workspace=str((context.tool_metadata or {}).get("workspace_backend") or ""),
                metadata=turn_metadata,
                timing=turn_trace,
            ), None
            return

        if model_result is None:
            if _query_cancelled(context):
                return
            raise RuntimeError("Model stream finished without a final message")
        consecutive_reactive_compacts = 0
        final_message = model_result.message
        usage = model_result.usage

        
        coordinator_context_message: ConversationMessage | None = None
        
        # === 升级版：多格式全兼容提取文本 ===
        sys_prompt = context.system_prompt
        if isinstance(sys_prompt, list):
            extracted_prompts = []
            for item in sys_prompt:
                if isinstance(item, str):
                    extracted_prompts.append(item)
                elif isinstance(item, dict):
                    # 兼容不同大模型客户端常见的字典键名：text 或 content
                    text_val = item.get("text") or item.get("content") or ""
                    if text_val:
                        extracted_prompts.append(text_val)
            sys_prompt = "\n".join(extracted_prompts)
        elif isinstance(sys_prompt, dict):
            sys_prompt = sys_prompt.get("text") or sys_prompt.get("content") or ""
        # ==================================
            
        if sys_prompt.startswith("You are a **coordinator**."):
            if messages and messages[-1].role == "user" and messages[-1].text.startswith("# Coordinator User Context"):
                coordinator_context_message = messages.pop()

        if final_message.role == "assistant" and final_message.is_effectively_empty():
            if consecutive_empty_responses < EMPTY_RESPONSE_MAX_RETRIES and not _query_cancelled(context):
                consecutive_empty_responses += 1
                delay = EMPTY_RESPONSE_RETRY_BASE_DELAY_SECONDS * consecutive_empty_responses
                log.warning(
                    "dropping empty assistant message from provider response; retrying (%d/%d)",
                    consecutive_empty_responses,
                    EMPTY_RESPONSE_MAX_RETRIES,
                )
                yield StatusEvent(
                    message=(
                        f"Model returned an empty response; retrying "
                        f"({consecutive_empty_responses}/{EMPTY_RESPONSE_MAX_RETRIES})..."
                    ),
                    kind="model_retrying",
                    attempt=consecutive_empty_responses,
                    max_attempts=EMPTY_RESPONSE_MAX_RETRIES,
                    delay_seconds=delay,
                ), None
                if delay > 0:
                    if context.cancellation_token is not None:
                        try:
                            await asyncio.wait_for(context.cancellation_token.wait(), timeout=delay)
                        except asyncio.TimeoutError:
                            pass
                    else:
                        await asyncio.sleep(delay)
                if _query_cancelled(context):
                    yield _progress_event(
                        "turn_aborted",
                        "",
                        status="error",
                        workspace=str((context.tool_metadata or {}).get("workspace_backend") or ""),
                        metadata={"reason": _query_cancel_reason(context), "stage": "empty_response_retry"},
                        timing=turn_trace,
                    ), None
                    return
                turn_count = max(0, turn_count - 1)
                continue

            log.warning("dropping empty assistant message from provider response")
            yield ErrorEvent(
                message=(
                    "Model returned an empty assistant message. "
                    "The turn was ignored to keep the session healthy."
                )
            ), usage
            yield _progress_event(
                "turn_aborted",
                "",
                status="error",
                workspace=str((context.tool_metadata or {}).get("workspace_backend") or ""),
                metadata={"reason": "empty_assistant_message"},
                timing=turn_trace,
            ), None
            return
        consecutive_empty_responses = 0

        if not final_message.tool_uses:
            yield _progress_event(
                "turn_complete",
                "",
                status="success",
                workspace=str((context.tool_metadata or {}).get("workspace_backend") or ""),
                metadata={"tool_call_count": 0, "usage": usage.model_dump()},
                timing=turn_trace,
            ), None

        completed_messages_snapshot = (
            _snapshot_completed_messages(messages) if final_message.tool_uses else []
        )
        messages.append(final_message)
        yield AssistantTurnComplete(message=final_message, usage=usage), usage

        if coordinator_context_message is not None:
            messages.append(coordinator_context_message)

        if not final_message.tool_uses:
            await _poll_external_steers(context, inbox)
            for sub_evt in _drain_subagent_events(context):
                yield sub_evt, None
            if inbox.has_next_step():
                continue

            subagent_runtime = (
                (context.tool_metadata or {}).get("subagent_runtime")
                if isinstance(context.tool_metadata, dict)
                else None
            )
            caller_id = str((context.tool_metadata or {}).get("subagent_id") or "lead")
            if (
                context.auto_drain_subagents
                and subagent_runtime is not None
                and hasattr(subagent_runtime, "has_running")
                and subagent_runtime.has_running(parent_id=caller_id)
            ):
                if not (context.tool_metadata or {}).get("subagent_id"):
                    yield _progress_event(
                        "subagent_wait",
                        "正在等待异步子智能体完成任务...",
                        status="running",
                        workspace=str((context.tool_metadata or {}).get("workspace_backend") or ""),
                        metadata={"running_agents": subagent_runtime.running_ids(parent_id=caller_id)},
                        timing=turn_trace,
                    ), None
                while (
                    subagent_runtime.has_running(parent_id=caller_id)
                    and not _query_cancelled(context)
                    and not inbox.has_next_step()
                ):
                    await subagent_runtime.wait_for_agents(
                        parent_id=caller_id,
                        caller_inbox=inbox,
                        timeout_seconds=0.25,
                        cancellation_token=context.cancellation_token,
                    )
                    await _poll_external_steers(context, inbox)
                    for sub_evt in _drain_subagent_events(context):
                        yield sub_evt, None
                for sub_evt in _drain_subagent_events(context):
                    yield sub_evt, None
                if _query_cancelled(context):
                    yield _progress_event(
                        "turn_aborted",
                        "",
                        status="error",
                        workspace=str((context.tool_metadata or {}).get("workspace_backend") or ""),
                        metadata={"reason": _query_cancel_reason(context), "stage": "subagent_wait"},
                        timing=turn_trace,
                    ), None
                    return
                if inbox.has_next_step():
                    continue

            if isinstance(context.tool_metadata, dict):
                goal_service = context.tool_metadata.get("goal_service")
                if goal_service is not None and hasattr(goal_service, "claim_continuation_prompt"):
                    continuation_prompt = goal_service.claim_continuation_prompt()
                    if continuation_prompt:
                        messages.append(ConversationMessage.from_user_text(continuation_prompt))
                        continue

            if context.hook_executor is not None:
                await context.hook_executor.execute(
                    HookEvent.STOP,
                    {
                        "event": HookEvent.STOP.value,
                        "stop_reason": "tool_uses_empty",
                    },
                )
            return

        tool_calls = final_message.tool_uses
        tool_rationale_fallback = final_message.text.strip()
        if _query_cancelled(context):
            yield _progress_event(
                "turn_aborted",
                "",
                status="error",
                workspace=str((context.tool_metadata or {}).get("workspace_backend") or ""),
                metadata={"reason": _query_cancel_reason(context), "stage": "before_tools"},
                timing=turn_trace,
            ), None
            return

        if isinstance(context.tool_metadata, dict):
            context.tool_metadata["parent_completed_messages"] = completed_messages_snapshot

        if len(tool_calls) == 1:
            # Single tool: sequential (stream events immediately)
            tc = tool_calls[0]
            prepared = _prepare_tool_call(context, tc, rationale_fallback=tool_rationale_fallback)
            result: ToolResultBlock | None = None
            yield ToolExecutionStarted(
                tool_name=prepared.tool_name,
                tool_input=prepared.tool_input,
                tool_use_id=prepared.tool_use_id,
                rationale=prepared.rationale,
                display_name=prepared.display_name,
                start_message=prepared.start_message,
            ), None
            yield _progress_event(
                "tool_start",
                prepared.start_message or f"正在执行工具 {prepared.tool_name}...",
                tool_name=prepared.tool_name,
                tool_use_id=prepared.tool_use_id,
                workspace=str((context.tool_metadata or {}).get("workspace_backend") or ""),
                metadata={
                    key: value
                    for key, value in {
                        "rationale": prepared.rationale,
                        "display_name": prepared.display_name,
                    }.items()
                    if value
                },
                timing=turn_trace,
            ), None
            try:
                if _has_root_subagent_runtime(context):
                    single_queue: asyncio.Queue[
                        tuple[AgentProgressEvent | None, ToolResultBlock | BaseException | None]
                    ] = asyncio.Queue()

                    async def _run_single() -> None:
                        try:
                            async for progress_event, res in _run_tool_with_progress(
                                context,
                                prepared.tool_name,
                                prepared.tool_use_id,
                                prepared.tool_input,
                                timing=turn_trace,
                            ):
                                await single_queue.put((progress_event, res))
                        except BaseException as exc:
                            await single_queue.put((None, exc))

                    single_task = asyncio.create_task(_run_single())
                    while result is None:
                        for sub_evt in _drain_subagent_events(context):
                            yield sub_evt, None
                        try:
                            progress_event, item = await asyncio.wait_for(single_queue.get(), timeout=0.2)
                        except asyncio.TimeoutError:
                            if single_task.done() and single_queue.empty():
                                break
                            continue
                        if progress_event is not None:
                            yield progress_event, None
                        if isinstance(item, BaseException):
                            raise item
                        if item is not None:
                            result = item
                    await asyncio.gather(single_task, return_exceptions=True)
                    while result is None and not single_queue.empty():
                        progress_event, item = single_queue.get_nowait()
                        if progress_event is not None:
                            yield progress_event, None
                        if isinstance(item, BaseException):
                            raise item
                        if item is not None:
                            result = item
                    for sub_evt in _drain_subagent_events(context):
                        yield sub_evt, None
                else:
                    async for progress_event, result in _run_tool_with_progress(
                        context,
                        prepared.tool_name,
                        prepared.tool_use_id,
                        prepared.tool_input,
                        timing=turn_trace,
                    ):
                        if progress_event is not None:
                            yield progress_event, None
            except AskUserInteractionPaused:
                raise
            except QueryCancelled as exc:
                yield _progress_event(
                    "turn_aborted",
                    "",
                    status="error",
                    workspace=str((context.tool_metadata or {}).get("workspace_backend") or ""),
                    metadata={"reason": str(exc) or _query_cancel_reason(context), "stage": "tool_execution"},
                    timing=turn_trace,
                ), None
                return
            except Exception as exc:
                log.exception("tool execution raised: name=%s id=%s", prepared.tool_name, prepared.tool_use_id)
                result = ToolResultBlock(
                    tool_use_id=prepared.tool_use_id,
                    content=f"Tool {prepared.tool_name} failed: {type(exc).__name__}: {exc}",
                    is_error=True,
                )
            if result is None:
                result = ToolResultBlock(
                    tool_use_id=prepared.tool_use_id,
                    content=f"Tool {prepared.tool_name} failed: missing execution result",
                    is_error=True,
                )
            yield ToolExecutionCompleted(
                tool_name=prepared.tool_name,
                output=result.content,
                is_error=result.is_error,
                metadata=result.result_metadata,
                tool_use_id=prepared.tool_use_id,
            ), None
            yield _progress_event(
                "tool_complete",
                f"工具 {prepared.tool_name} 执行{'失败' if result.is_error else '完成'}",
                status="error" if result.is_error else "success",
                tool_name=prepared.tool_name,
                tool_use_id=prepared.tool_use_id,
                workspace=str((result.result_metadata or {}).get("workspace") or (context.tool_metadata or {}).get("workspace_backend") or ""),
                metadata=result.result_metadata,
                timing=turn_trace,
            ), None
            tool_results = [result]
        else:
            # Multiple tools: execute concurrently, emit events after
            prepared_calls = [
                _prepare_tool_call(context, tc, rationale_fallback=tool_rationale_fallback)
                for tc in tool_calls
            ]
            for prepared in prepared_calls:
                yield ToolExecutionStarted(
                    tool_name=prepared.tool_name,
                    tool_input=prepared.tool_input,
                    tool_use_id=prepared.tool_use_id,
                    rationale=prepared.rationale,
                    display_name=prepared.display_name,
                    start_message=prepared.start_message,
                ), None
                yield _progress_event(
                    "tool_start",
                    prepared.start_message or f"正在执行工具 {prepared.tool_name}...",
                    tool_name=prepared.tool_name,
                    tool_use_id=prepared.tool_use_id,
                    workspace=str((context.tool_metadata or {}).get("workspace_backend") or ""),
                    metadata={
                        key: value
                        for key, value in {
                            "rationale": prepared.rationale,
                            "display_name": prepared.display_name,
                        }.items()
                        if value
                    },
                    timing=turn_trace,
                ), None

            # Partition consecutive concurrency-safe tools into a bounded rolling parallel
            # pool, and serialize grouped / non-concurrency-safe calls as exclusive barriers.
            batches: list[tuple[bool, list[tuple[_PreparedToolCall, str | None]]]] = []
            for prepared in prepared_calls:
                group = _tool_execution_group(context, prepared.tool_name, prepared.tool_input)
                safe = group is None and _is_tool_call_concurrency_safe(
                    context, prepared, group=group
                )
                if safe and batches and batches[-1][0]:
                    batches[-1][1].append((prepared, group))
                else:
                    batches.append((safe, [(prepared, group)]))

            max_parallel = max(1, int(getattr(context, "max_parallel_tool_calls", 8) or 8))
            raw_results_by_id: dict[str, ToolResultBlock | BaseException] = {}
            execution_group_locks: dict[str, asyncio.Lock] = {}

            for is_parallel_batch, batch_items in batches:
                if is_parallel_batch:
                    result_queue: asyncio.Queue[
                        tuple[_PreparedToolCall, AgentProgressEvent | None, ToolResultBlock | BaseException | None]
                    ] = asyncio.Queue()
                    semaphore = asyncio.Semaphore(max_parallel)

                    async def _run_parallel(prepared: _PreparedToolCall) -> None:
                        async with semaphore:
                            try:
                                async for progress_event, result in _run_tool_with_progress(
                                    context,
                                    prepared.tool_name,
                                    prepared.tool_use_id,
                                    prepared.tool_input,
                                    timing=turn_trace,
                                ):
                                    await result_queue.put((prepared, progress_event, result))
                            except BaseException as exc:
                                await result_queue.put((prepared, None, exc))

                    tasks = [
                        asyncio.create_task(_run_parallel(prepared))
                        for prepared, _ in batch_items
                    ]
                    batch_done_count = 0
                    while batch_done_count < len(batch_items):
                        for sub_evt in _drain_subagent_events(context):
                            yield sub_evt, None
                        try:
                            prepared, progress_event, result = await asyncio.wait_for(
                                result_queue.get(), timeout=0.2
                            )
                        except asyncio.TimeoutError:
                            if all(t.done() for t in tasks) and result_queue.empty():
                                break
                            continue
                        if progress_event is not None:
                            yield progress_event, None
                        if result is not None:
                            if isinstance(result, QueryCancelled):
                                for running_task in tasks:
                                    if not running_task.done():
                                        running_task.cancel()
                                await asyncio.gather(*tasks, return_exceptions=True)
                                yield _progress_event(
                                    "turn_aborted",
                                    "",
                                    status="error",
                                    workspace=str((context.tool_metadata or {}).get("workspace_backend") or ""),
                                    metadata={"reason": str(result) or _query_cancel_reason(context), "stage": "tool_execution"},
                                    timing=turn_trace,
                                ), None
                                return
                            if prepared.tool_use_id not in raw_results_by_id:
                                batch_done_count += 1
                            raw_results_by_id[prepared.tool_use_id] = result
                    await asyncio.gather(*tasks, return_exceptions=True)
                else:
                    for prepared, group in batch_items:
                        queued_at = time.monotonic()
                        lock = execution_group_locks.setdefault(group, asyncio.Lock()) if group else None
                        exclusive_queue: asyncio.Queue[
                            tuple[_PreparedToolCall, AgentProgressEvent | None, ToolResultBlock | BaseException | None]
                        ] = asyncio.Queue()

                        async def _run_exclusive(
                            p: _PreparedToolCall = prepared,
                            g: str | None = group,
                            lk: asyncio.Lock | None = lock,
                            q_at: float = queued_at,
                            q_out: asyncio.Queue[
                                tuple[_PreparedToolCall, AgentProgressEvent | None, ToolResultBlock | BaseException | None]
                            ] = exclusive_queue,
                        ) -> None:
                            try:
                                if lk is not None:
                                    async with lk:
                                        queued_ms = _elapsed_ms(q_at)
                                        await q_out.put(
                                            (
                                                p,
                                                _progress_event(
                                                    "tool_dispatch",
                                                    "",
                                                    status="info",
                                                    tool_name=p.tool_name,
                                                    tool_use_id=p.tool_use_id,
                                                    workspace=str((context.tool_metadata or {}).get("workspace_backend") or ""),
                                                    metadata={"execution_group": g, "queued_ms": queued_ms},
                                                    timing=turn_trace,
                                                ),
                                                None,
                                            )
                                        )
                                        async for progress_event, result in _run_tool_with_progress(
                                            context,
                                            p.tool_name,
                                            p.tool_use_id,
                                            p.tool_input,
                                            timing=turn_trace,
                                        ):
                                            await q_out.put((p, progress_event, result))
                                else:
                                    async for progress_event, result in _run_tool_with_progress(
                                        context,
                                        p.tool_name,
                                        p.tool_use_id,
                                        p.tool_input,
                                        timing=turn_trace,
                                    ):
                                        await q_out.put((p, progress_event, result))
                            except BaseException as exc:
                                await q_out.put((p, None, exc))

                        exclusive_task = asyncio.create_task(_run_exclusive())
                        while prepared.tool_use_id not in raw_results_by_id:
                            for sub_evt in _drain_subagent_events(context):
                                yield sub_evt, None
                            try:
                                p, progress_event, result = await asyncio.wait_for(
                                    exclusive_queue.get(), timeout=0.2
                                )
                            except asyncio.TimeoutError:
                                if exclusive_task.done() and exclusive_queue.empty():
                                    break
                                continue
                            if progress_event is not None:
                                yield progress_event, None
                            if result is not None:
                                if isinstance(result, QueryCancelled):
                                    if not exclusive_task.done():
                                        exclusive_task.cancel()
                                    await asyncio.gather(exclusive_task, return_exceptions=True)
                                    yield _progress_event(
                                        "turn_aborted",
                                        "",
                                        status="error",
                                        workspace=str((context.tool_metadata or {}).get("workspace_backend") or ""),
                                        metadata={"reason": str(result) or _query_cancel_reason(context), "stage": "tool_execution"},
                                        timing=turn_trace,
                                    ), None
                                    return
                                raw_results_by_id[p.tool_use_id] = result
                        await asyncio.gather(exclusive_task, return_exceptions=True)

            for sub_evt in _drain_subagent_events(context):
                yield sub_evt, None
            cancellation = next(
                (result for result in raw_results_by_id.values() if isinstance(result, QueryCancelled)),
                None,
            )
            if cancellation is not None:
                yield _progress_event(
                    "turn_aborted",
                    "",
                    status="error",
                    workspace=str((context.tool_metadata or {}).get("workspace_backend") or ""),
                    metadata={"reason": str(cancellation) or _query_cancel_reason(context), "stage": "tool_execution"},
                    timing=turn_trace,
                ), None
                return
            tool_results = []
            completed_tool_events = []
            paused_interaction: AskUserInteractionPaused | None = None
            for prepared in prepared_calls:
                result = raw_results_by_id.get(prepared.tool_use_id)
                if isinstance(result, AskUserInteractionPaused):
                    paused_interaction = result
                    continue
                if isinstance(result, BaseException):
                    log.exception(
                        "tool execution raised: name=%s id=%s",
                        prepared.tool_name,
                        prepared.tool_use_id,
                        exc_info=result,
                    )
                    result = ToolResultBlock(
                        tool_use_id=prepared.tool_use_id,
                        content=f"Tool {prepared.tool_name} failed: {type(result).__name__}: {result}",
                        is_error=True,
                    )
                if result is None:
                    result = ToolResultBlock(
                        tool_use_id=prepared.tool_use_id,
                        content=f"Tool {prepared.tool_name} failed: missing execution result",
                        is_error=True,
                    )
                tool_results.append(result)
                completed_tool_events.append((prepared, result))

            for prepared, result in completed_tool_events:
                yield ToolExecutionCompleted(
                    tool_name=prepared.tool_name,
                    output=result.content,
                    is_error=result.is_error,
                    metadata=result.result_metadata,
                    tool_use_id=prepared.tool_use_id,
                ), None
                yield _progress_event(
                    "tool_complete",
                    f"工具 {prepared.tool_name} 执行{'失败' if result.is_error else '完成'}",
                    status="error" if result.is_error else "success",
                    tool_name=prepared.tool_name,
                    tool_use_id=prepared.tool_use_id,
                    workspace=str((result.result_metadata or {}).get("workspace") or (context.tool_metadata or {}).get("workspace_backend") or ""),
                    metadata=result.result_metadata,
                    timing=turn_trace,
                ), None
            if paused_interaction is not None:
                raise paused_interaction

        repeat_reminder = repeat_tracker.record_batch([(tc.name, tc.input) for tc in tool_calls])
        failure_reminder = repeat_tracker.record_results(
            [
                (tc.name, bool(tr.is_error), tr.content)
                for tc, tr in zip(tool_calls, tool_results)
            ]
        )
        extra_reminders = [msg for msg in (repeat_reminder, failure_reminder) if msg]
        if extra_reminders and tool_results:
            last_result_block = tool_results[-1]
            tool_results[-1] = last_result_block.model_copy(
                update={
                    "additional_contexts": [*last_result_block.additional_contexts, *extra_reminders],
                }
            )
        turn_content_blocks: list[Any] = list(tool_results)
        for tr_block in tool_results:
            for extra_ctx in getattr(tr_block, "additional_contexts", ()) or ():
                if extra_ctx and str(extra_ctx).strip():
                    turn_content_blocks.append(TextBlock(text=str(extra_ctx)))
        messages.append(ConversationMessage(role="user", content=turn_content_blocks))
        if isinstance(context.tool_metadata, dict):
            context.tool_metadata.pop("parent_completed_messages", None)

    if context.max_turns is not None:
        raise MaxTurnsExceeded(context.max_turns)
    raise RuntimeError("Query loop exited without a max_turns limit or final response")


async def _execute_tool_call(
    context: QueryContext,
    tool_name: str,
    tool_use_id: str,
    tool_input: dict[str, object],
    progress_callback: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    *,
    allow_media_split: bool = True,
    skip_inline_offload: bool = False,
) -> ToolResultBlock:
    tool_input = _clean_tool_input_for_execution(context, tool_name, tool_input)
    if allow_media_split and _is_media_generation_tool(tool_name):
        output_count = _media_output_count(tool_name, tool_input)
        if output_count > 1:
            return await _execute_media_generation_batch(
                context,
                tool_name,
                tool_use_id,
                tool_input,
                output_count=output_count,
                progress_callback=progress_callback,
            )

    pre_additional_contexts: list[str] = []
    if context.hook_executor is not None:
        pre_hooks = await context.hook_executor.execute(
            HookEvent.PRE_TOOL_USE,
            {"tool_name": tool_name, "tool_input": tool_input, "event": HookEvent.PRE_TOOL_USE.value},
        )
        if pre_hooks.blocked:
            return ToolResultBlock(
                tool_use_id=tool_use_id,
                content=pre_hooks.reason or f"pre_tool_use hook blocked {tool_name}",
                is_error=True,
                additional_contexts=list(pre_hooks.additional_contexts),
            )
        if pre_hooks.modified_input is not None:
            tool_input = _clean_tool_input_for_execution(context, tool_name, pre_hooks.modified_input)
        pre_additional_contexts.extend(pre_hooks.additional_contexts)

    log.debug("tool_call start: %s id=%s", tool_name, tool_use_id)

    tool = context.tool_registry.get(tool_name)
    if tool is None:
        log.warning("unknown tool: %s", tool_name)
        return ToolResultBlock(
            tool_use_id=tool_use_id,
            content=f"Unknown tool: {tool_name}",
            is_error=True,
        )

    if not _tool_available_for_context(tool_name, context):
        return ToolResultBlock(
            tool_use_id=tool_use_id,
            content=_tool_unavailable_message(tool_name, context),
            is_error=True,
        )

    try:
        parsed_input = tool.input_model.model_validate(tool_input)
    except ValidationError as exc:
        log.warning("invalid input for %s: %s", tool_name, exc)
        return ToolResultBlock(
            tool_use_id=tool_use_id,
            content=_format_tool_validation_error(tool_name, exc),
            is_error=True,
            result_metadata={"error_code": "invalid_canonical_request", "tool_name": tool_name},
        )
    except Exception as exc:
        log.warning("invalid input for %s: %s", tool_name, exc)
        return ToolResultBlock(
            tool_use_id=tool_use_id,
            content=f"invalid_canonical_request: {tool_name} input could not be validated.",
            is_error=True,
            result_metadata={"error_code": "invalid_canonical_request", "tool_name": tool_name},
        )

    # Normalize common tool inputs before permission checks so path rules apply
    # consistently across built-in tools that use `file_path`, `path`, or
    # directory-scoped roots such as `glob`/`grep`.
    _file_path = _resolve_permission_file_path(context.cwd, tool_input, parsed_input)
    _command = _extract_permission_command(tool_input, parsed_input)
    log.debug("permission check: %s read_only=%s path=%s cmd=%s",
              tool_name, tool.is_read_only(parsed_input), _file_path, _command and _command[:80])
    decision = context.permission_checker.evaluate(
        tool_name,
        is_read_only=tool.is_read_only(parsed_input),
        file_path=_file_path,
        command=_command,
    )
    if not decision.allowed:
        if decision.requires_confirmation and context.permission_prompt is not None:
            log.debug("permission prompt for %s: %s", tool_name, decision.reason)
            if context.hook_executor is not None:
                await context.hook_executor.execute(
                    HookEvent.NOTIFICATION,
                    {
                        "event": HookEvent.NOTIFICATION.value,
                        "notification_type": "permission_prompt",
                        "tool_name": tool_name,
                        "reason": decision.reason,
                    },
                )
            confirmed = await context.permission_prompt(tool_name, decision.reason)
            if not confirmed:
                log.debug("permission denied by user for %s", tool_name)
                return ToolResultBlock(
                    tool_use_id=tool_use_id,
                    content=decision.reason or f"Permission denied for {tool_name}",
                    is_error=True,
                )
        else:
            log.debug("permission blocked for %s: %s", tool_name, decision.reason)
            return ToolResultBlock(
                tool_use_id=tool_use_id,
                content=decision.reason or f"Permission denied for {tool_name}",
                is_error=True,
            )

    if _query_cancelled(context):
        raise QueryCancelled(_query_cancel_reason(context))

    tool_metadata = context.tool_metadata or {}
    existing_reservation = tool_metadata.get("media_billing_reservation")
    media_reservation: dict[str, Any] | None = existing_reservation if isinstance(existing_reservation, dict) else None
    media_billing_disabled = bool(tool_metadata.get("media_billing_disabled"))
    media_billing_defer_failure_release = bool(tool_metadata.get("media_billing_defer_failure_release"))
    hook = tool_metadata.get("hook")
    if _is_media_generation_tool(tool_name) and not media_billing_disabled and hook is not None and hasattr(hook, "reserve_media_tool_usage"):
        try:
            media_reservation = hook.reserve_media_tool_usage(tool_name, tool_input, tool_use_id, {})
        except Exception as exc:
            log.warning("media usage reservation failed: name=%s id=%s error=%s", tool_name, tool_use_id, exc)
            return ToolResultBlock(
                tool_use_id=tool_use_id,
                content=f"Media billing reservation failed: {exc}",
                is_error=True,
            )
        if str((media_reservation or {}).get("billing_status") or "") == "recorded":
            return ToolResultBlock(
                tool_use_id=tool_use_id,
                content="Media generation was already recorded for this tool_use_id; skipping duplicate provider call.",
                is_error=False,
                result_metadata={
                    "media_billing_status": "recorded",
                    "media_billing_resource_log_id": media_reservation.get("resource_log_id"),
                    "media_billing_request_id": media_reservation.get("billing_request_id"),
                },
            )

    log.debug("executing %s ...", tool_name)
    t0 = time.monotonic()
    media_execution_slot: dict[str, Any] | None = None
    try:
        if (
            _is_media_generation_tool(tool_name)
            and hook is not None
            and hasattr(hook, "acquire_media_execution_slot")
            and not hasattr(hook, "get_media_gateway_runtime_candidate")
        ):
            try:
                media_execution_slot = await _maybe_await(
                    hook.acquire_media_execution_slot(tool_name, tool_input, tool_use_id)
                )
            except Exception as exc:
                log.warning("media execution slot acquisition failed: name=%s id=%s error=%s", tool_name, tool_use_id, exc)
                release_metadata: dict[str, Any] = {}
                if media_reservation and hook is not None and hasattr(hook, "release_media_tool_usage"):
                    try:
                        released = hook.release_media_tool_usage(
                            media_reservation,
                            reason="media_execution_slot_failed",
                            tool_metadata={"error": str(exc)},
                        )
                        if isinstance(released, dict):
                            release_metadata.update(released)
                    except Exception as release_exc:
                        log.exception("media usage reservation release failed after slot acquisition error: name=%s id=%s", tool_name, tool_use_id)
                        return ToolResultBlock(
                            tool_use_id=tool_use_id,
                            content=f"Media billing release failed after concurrency limit error: {type(release_exc).__name__}: {release_exc}",
                            is_error=True,
                        )
                return ToolResultBlock(
                    tool_use_id=tool_use_id,
                    content=f"Media execution concurrency limit failed: {type(exc).__name__}: {exc}",
                    is_error=True,
                    result_metadata=release_metadata,
                )
        ptc_runner = None
        if tool_name == "run_code":
            async def _run_ptc_nested_tool(
                nested_name: str,
                nested_id: str,
                nested_args: dict[str, object],
            ) -> ToolResultBlock:
                return await _execute_tool_call(
                    context,
                    nested_name,
                    nested_id,
                    nested_args,
                    progress_callback=progress_callback,
                    allow_media_split=False,
                    skip_inline_offload=True,
                )

            ptc_runner = _run_ptc_nested_tool
        exec_context = ToolExecutionContext(
            cwd=_concrete_path(context.cwd),
            metadata={
                "tool_registry": context.tool_registry,
                "ask_user_prompt": context.ask_user_prompt,
                "tool_name": tool_name,
                "tool_use_id": tool_use_id,
                **tool_metadata,
                "media_billing_reservation": media_reservation,
                **({"ptc_tool_runner": ptc_runner} if ptc_runner is not None else {}),
            },
            hook_executor=context.hook_executor,
            progress_callback=progress_callback,
            cancellation_token=context.cancellation_token,
        )
        if context.hook_executor is not None:
            around_hooks = await context.hook_executor.execute(
                HookEvent.AROUND_TOOL_EXECUTE,
                {"tool_name": tool_name, "tool_input": tool_input, "event": HookEvent.AROUND_TOOL_EXECUTE.value},
            )
            if around_hooks.blocked:
                return ToolResultBlock(
                    tool_use_id=tool_use_id,
                    content=around_hooks.reason or f"around_tool_execute hook blocked {tool_name}",
                    is_error=True,
                    additional_contexts=[*pre_additional_contexts, *around_hooks.additional_contexts],
                )
            pre_additional_contexts.extend(around_hooks.additional_contexts)

        async def _invoke_tool(args: Any, ctx: ToolExecutionContext) -> ToolResult:
            return await tool.execute(args, ctx)

        call_chain = _invoke_tool
        for mw in reversed(getattr(context.tool_registry, "middlewares", ())):
            prev_fn = call_chain

            async def _wrapped(
                args: Any,
                ctx: ToolExecutionContext,
                _mw: Any = mw,
                _next: Any = prev_fn,
            ) -> ToolResult:
                return await _mw(tool, args, ctx, _next)

            call_chain = _wrapped

        effective_timeout_ms = getattr(tool, "timeout_ms", None)
        if effective_timeout_ms is None and isinstance(tool_metadata, dict):
            raw_default_timeout = tool_metadata.get("default_tool_timeout_ms")
            if isinstance(raw_default_timeout, (int, float)) and raw_default_timeout > 0:
                effective_timeout_ms = int(raw_default_timeout)

        if effective_timeout_ms is not None and effective_timeout_ms > 0:
            try:
                result = await asyncio.wait_for(
                    call_chain(parsed_input, exec_context),
                    timeout=effective_timeout_ms / 1000.0,
                )
            except asyncio.TimeoutError:
                result = ToolResult(
                    output=f"[TOOL_TIMEOUT] Tool '{tool_name}' timed out after {effective_timeout_ms}ms",
                    is_error=True,
                    metadata={"error_code": "TOOL_TIMEOUT", "timeout_ms": effective_timeout_ms},
                )
        else:
            result = await call_chain(parsed_input, exec_context)

        if hasattr(tool, "project_content") and callable(tool.project_content):
            result = tool.project_content(result, exec_context)
    except (QueryCancelled, asyncio.CancelledError):
        if media_reservation and hook is not None and hasattr(hook, "release_media_tool_usage"):
            try:
                await _maybe_await(
                    hook.release_media_tool_usage(
                        media_reservation,
                        reason="tool_cancelled",
                        tool_metadata={"cancel_reason": _query_cancel_reason(context)},
                    )
                )
            except Exception:
                log.exception("media usage reservation release failed after cancellation: name=%s id=%s", tool_name, tool_use_id)
        raise
    finally:
        if media_execution_slot and hook is not None and hasattr(hook, "release_media_execution_slot"):
            try:
                await _maybe_await(hook.release_media_execution_slot(media_execution_slot))
            except Exception:
                log.debug("media execution slot release failed", exc_info=True)
    elapsed = time.monotonic() - t0
    log.debug("executed %s in %.2fs err=%s output_len=%d",
              tool_name, elapsed, result.is_error, len(result.output or ""))
    result_metadata = dict(result.metadata or {})
    if media_reservation and hook is not None and not media_billing_defer_failure_release and not result_metadata.get("media_billing_status"):
        if result.is_error:
            try:
                result_metadata.update(
                    hook.release_media_tool_usage(
                        media_reservation,
                        reason="media_tool_failed",
                        tool_metadata={"error": result.output},
                    )
                )
            except Exception as exc:
                log.exception("media usage reservation release failed: name=%s id=%s", tool_name, tool_use_id)
                result = ToolResult(
                    output=f"Media billing release failed after provider error: {type(exc).__name__}: {exc}",
                    is_error=True,
                    metadata=result_metadata,
                )
        else:
            try:
                result_metadata.update(hook.commit_media_tool_usage(media_reservation, result_metadata))
            except Exception as exc:
                log.exception("media usage reservation commit failed: name=%s id=%s", tool_name, tool_use_id)
                result = ToolResult(
                    output=f"Media billing commit failed after provider success: {type(exc).__name__}: {exc}",
                    is_error=True,
                    metadata=result_metadata,
                )
    is_e2b_workspace = str((context.tool_metadata or {}).get("workspace_backend") or "").lower() == "e2b"
    sandbox_ws_dir = (
        str((context.tool_metadata or {}).get("primary_workspace") or "/home/user")
        if is_e2b_workspace
        else None
    )
    if hasattr(tool, "finalize_content") and callable(tool.finalize_content):
        result = tool.finalize_content(result, exec_context)
    result_metadata = dict(result.metadata or {})
    if skip_inline_offload:
        inline_output, artifact_path = result.output, None
    else:
        inline_output, artifact_path = _offload_tool_output_if_needed(
            tool_name=tool_name,
            tool_use_id=tool_use_id,
            output=result.output,
            workspace_dir=_concrete_path(context.cwd),
            expose_artifact_path=not is_e2b_workspace,
            sandbox_workspace_dir=sandbox_ws_dir,
            images=list(result.images or ()),
        )
    if artifact_path is not None:
        _remember_active_artifact(
            context.tool_metadata,
            f"{sandbox_ws_dir.rstrip('/')}/.openharness/tool_artifacts/{artifact_path.name}"
            if is_e2b_workspace and sandbox_ws_dir
            else str(artifact_path),
        )
    post_additional_contexts: list[str] = [
        *pre_additional_contexts,
        *list(getattr(result, "additional_contexts", ()) or ()),
    ]
    tool_result = ToolResultBlock(
        tool_use_id=tool_use_id,
        content=inline_output,
        is_error=result.is_error,
        images=list(result.images or ()),
        result_metadata=result_metadata,
        additional_contexts=post_additional_contexts,
    )
    _record_tool_carryover(
        context,
        tool_name=tool_name,
        tool_input=tool_input,
        tool_output=tool_result.content,
        tool_result_metadata=result_metadata,
        is_error=tool_result.is_error,
        resolved_file_path=_file_path,
    )
    if context.hook_executor is not None:
        post_hooks = await context.hook_executor.execute(
            HookEvent.POST_TOOL_USE,
            {
                "tool_name": tool_name,
                "tool_input": tool_input,
                "tool_output": tool_result.content,
                "tool_is_error": tool_result.is_error,
                "event": HookEvent.POST_TOOL_USE.value,
            },
        )
        if post_hooks.additional_contexts:
            tool_result = tool_result.model_copy(
                update={
                    "additional_contexts": [
                        *tool_result.additional_contexts,
                        *post_hooks.additional_contexts,
                    ]
                }
            )
    return tool_result


async def _run_tool_with_progress(
    context: QueryContext,
    tool_name: str,
    tool_use_id: str,
    tool_input: dict[str, object],
    *,
    timing: _RunTimingTrace | None = None,
):
    async for event, result in run_tool_with_progress(
        context,
        tool_name,
        tool_use_id,
        tool_input,
        execute_tool_call=_execute_tool_call,
        query_cancelled_error=QueryCancelled,
        heartbeat_seconds=AGENT_PROGRESS_HEARTBEAT_SECONDS,
        logger=log,
        timing=timing,
    ):
        yield event, result


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _is_media_generation_tool(tool_name: str) -> bool:
    return str(tool_name or "").lower() in {"generate_image", "generate_video", "generate_audio"}


def _media_kind_for_tool(tool_name: str) -> str:
    low = str(tool_name or "").lower()
    if low == "generate_video":
        return "video"
    if low == "generate_audio":
        return "audio"
    return "image"


def _media_output_count(tool_name: str, tool_input: dict[str, object]) -> int:
    kind = _media_kind_for_tool(tool_name)
    count = 1
    output = tool_input.get("output") if isinstance(tool_input.get("output"), dict) else {}
    try:
        count = max(count, int(output.get("count") or 0))
    except (TypeError, ValueError):
        pass
    if kind != "video":
        for key in ("outputCount", "output_count", "num_images", "num_videos", "count", "n", "batch_size", "batchSize"):
            try:
                count = max(count, int(tool_input.get(key) or 0))
            except (TypeError, ValueError):
                continue
    sequential_options = tool_input.get("sequential_image_generation_options")
    if isinstance(sequential_options, dict):
        try:
            count = max(count, int(sequential_options.get("max_images") or 0))
        except (TypeError, ValueError):
            pass
    return count


def _media_batch_concurrency(kind: str) -> int:
    env_name = "MEDIA_VIDEO_BATCH_CONCURRENCY" if kind == "video" else "MEDIA_IMAGE_BATCH_CONCURRENCY"
    default = 2 if kind == "video" else 3
    return _bounded_media_int(os.getenv(env_name), default=default, minimum=1, maximum=16)


def _bounded_media_int(raw: object, *, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(maximum, value))


def _image_subtask_variant(tool_input: dict[str, object], index: int) -> str:
    brief = tool_input.get("brief") if isinstance(tool_input.get("brief"), dict) else {}
    variants = brief.get("variants") if isinstance(brief, dict) else None
    if not isinstance(variants, list) or len(variants) < index:
        return ""
    return str(variants[index - 1] or "").strip()


def _image_subtask_prompt(prompt: object, *, index: int, output_count: int, variant: str) -> str:
    base_prompt = str(prompt or "").strip()
    slot_instruction = (
        f"This is image {index} of {output_count}. Generate exactly one standalone image for this slot. "
        "Do not create a collage, grid, contact sheet, split-screen, comparison layout, or multiple variants inside one image."
    )
    parts = [base_prompt, slot_instruction]
    if variant:
        parts.append(f"Variant for this image: {variant}")
    return "\n\n".join(part for part in parts if part)


def _media_subtask_input(
    tool_input: dict[str, object],
    *,
    index: int,
    kind: str,
    allowed_fields: set[str] | None = None,
    output_count: int | None = None,
) -> dict[str, object]:
    item = dict(tool_input)
    if kind != "video":
        for key in ("outputCount", "output_count", "count", "n", "num_images", "num_videos", "batch_size", "batchSize"):
            if key in tool_input and (allowed_fields is None or key in allowed_fields):
                item[key] = 1
            else:
                item.pop(key, None)
        item.pop("sequential_image_generation_options", None)
    output = dict(item.get("output") if isinstance(item.get("output"), dict) else {})
    output["count"] = 1
    item["output"] = output
    if kind != "video":
        item.pop("out", None)
        item.pop("out_dir", None)
        variant = _image_subtask_variant(tool_input, index)
        item["prompt"] = _image_subtask_prompt(
            item.get("prompt"),
            index=index,
            output_count=max(1, int(output_count or 1)),
            variant=variant,
        )
        brief = dict(item.get("brief") if isinstance(item.get("brief"), dict) else {})
        if variant:
            brief["variants"] = [variant]
        else:
            brief.pop("variants", None)
        item["brief"] = brief
        if "edit_policy" not in item or not isinstance(item.get("edit_policy"), dict):
            item["edit_policy"] = {}
        if "text_policy" not in item or not isinstance(item.get("text_policy"), dict):
            item["text_policy"] = {}
    return item


def _media_subtask_artifact_metadata(context: QueryContext, *, index: int, output_count: int) -> dict[str, object]:
    canvas_request = (context.tool_metadata or {}).get("canvas_request")
    if not isinstance(canvas_request, dict):
        return {"media_branch_index": index - 1, "media_output_count": output_count}
    target_node_ids = canvas_request.get("targetNodeIds") or canvas_request.get("target_node_ids")
    target_node_id = ""
    if isinstance(target_node_ids, list) and len(target_node_ids) >= index:
        target_node_id = str(target_node_ids[index - 1] or "")
    elif index == 1:
        target_node_id = str(canvas_request.get("targetNodeId") or canvas_request.get("target_node_id") or "")
    metadata: dict[str, object] = {
        "media_branch_index": index - 1,
        "media_output_count": output_count,
        "canvas_branch_index": index - 1,
        "canvas_output_count": output_count,
    }
    request_id = str(canvas_request.get("id") or "")
    if request_id:
        metadata["canvas_request_id"] = request_id
    kind = str(canvas_request.get("kind") or "")
    if kind:
        metadata["canvas_generation_kind"] = kind
    if target_node_id:
        metadata["canvas_target_node_id"] = target_node_id
    if isinstance(target_node_ids, list):
        metadata["canvas_target_node_ids"] = [str(item) for item in target_node_ids if str(item)]
    return metadata


async def _execute_media_generation_batch(
    context: QueryContext,
    tool_name: str,
    tool_use_id: str,
    tool_input: dict[str, object],
    *,
    output_count: int,
    progress_callback: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> ToolResultBlock:
    kind = _media_kind_for_tool(tool_name)
    concurrency = _media_batch_concurrency(kind)
    semaphore = asyncio.Semaphore(concurrency)
    hook = (context.tool_metadata or {}).get("hook")
    tool_lookup = getattr(context.tool_registry, "get", None)
    tool = tool_lookup(tool_name) if callable(tool_lookup) else None
    results: list[ToolResultBlock | None] = [None] * output_count

    async def run_one(index: int) -> None:
        sub_tool_use_id = f"{tool_use_id}:{kind}:{index}"
        sub_input = _media_subtask_input(
            tool_input,
            index=index,
            kind=kind,
            allowed_fields=_tool_input_fields(tool) if tool is not None else None,
            output_count=output_count,
        )
        artifact_metadata = _media_subtask_artifact_metadata(context, index=index, output_count=output_count)
        reservation: dict[str, Any] | None = None
        async with semaphore:
            if tool is not None:
                try:
                    tool.input_model.model_validate(sub_input)
                except ValidationError as exc:
                    results[index - 1] = ToolResultBlock(
                        tool_use_id=sub_tool_use_id,
                        content=_format_tool_validation_error(tool_name, exc),
                        is_error=True,
                        result_metadata={"error_code": "invalid_canonical_request", "tool_name": tool_name, **artifact_metadata},
                    )
                    return
            if progress_callback is not None:
                await progress_callback(
                    {
                        "phase": "media_subtask_start",
                        "status": "running",
                        "message": f"{'视频' if kind == 'video' else '图片'}生成 {index}/{output_count} 已开始。",
                        "tool_name": tool_name,
                        "tool_use_id": sub_tool_use_id,
                        "metadata": artifact_metadata,
                    }
                )
            if hook is not None and hasattr(hook, "reserve_media_tool_usage"):
                try:
                    reservation = hook.reserve_media_tool_usage(tool_name, sub_input, sub_tool_use_id, {"output_count": 1})
                except Exception as exc:
                    results[index - 1] = ToolResultBlock(
                        tool_use_id=sub_tool_use_id,
                        content=f"Media billing reservation failed: {type(exc).__name__}: {exc}",
                        is_error=True,
                        result_metadata={"media_billing_status": "failed", **artifact_metadata},
                    )
                    return
                if str((reservation or {}).get("billing_status") or "") == "recorded":
                    results[index - 1] = ToolResultBlock(
                        tool_use_id=sub_tool_use_id,
                        content="Media generation was already recorded for this subtask tool_use_id; skipping duplicate provider call.",
                        is_error=False,
                        result_metadata={"media_billing_status": "recorded", **artifact_metadata},
                    )
                    return
            last_result: ToolResultBlock | None = None
            max_attempts = 1 if hook is not None and hasattr(hook, "get_media_gateway_runtime_candidate") else 2
            for attempt in range(max_attempts):
                sub_metadata = {
                    **(context.tool_metadata or {}),
                    "media_billing_disabled": True,
                    "media_billing_reservation": reservation,
                    "media_billing_defer_failure_release": True,
                    "media_artifact_metadata": {
                        **artifact_metadata,
                        "media_retry_count": attempt,
                    },
                }
                sub_context = replace(context, tool_metadata=sub_metadata)
                last_result = await _execute_tool_call(
                    sub_context,
                    tool_name,
                    sub_tool_use_id,
                    sub_input,
                    progress_callback=progress_callback,
                    allow_media_split=False,
                )
                if not last_result.is_error:
                    break
                if not _is_retryable_media_error(last_result.content):
                    break
                if attempt + 1 < max_attempts and progress_callback is not None:
                    await progress_callback(
                        {
                            "phase": "media_subtask_retry",
                            "status": "running",
                            "message": f"{'视频' if kind == 'video' else '图片'}生成 {index}/{output_count} 失败，正在重试。",
                            "tool_name": tool_name,
                            "tool_use_id": sub_tool_use_id,
                            "metadata": artifact_metadata,
                        }
                    )
            if last_result is None:
                last_result = ToolResultBlock(
                    tool_use_id=sub_tool_use_id,
                    content=f"Tool {tool_name} failed: missing execution result",
                    is_error=True,
                    result_metadata=artifact_metadata,
                )
            if last_result.is_error:
                await _emit_canvas_subtask_error(hook, artifact_metadata, last_result.content)
            billing_metadata: dict[str, Any] = {}
            if reservation and hook is not None and not (last_result.result_metadata or {}).get("media_billing_status"):
                try:
                    if last_result.is_error:
                        billing_metadata = hook.release_media_tool_usage(
                            reservation,
                            reason="media_subtask_failed",
                            tool_metadata={"error": last_result.content},
                        )
                    else:
                        billing_metadata = hook.commit_media_tool_usage(reservation, last_result.result_metadata)
                except Exception as exc:
                    last_result = ToolResultBlock(
                        tool_use_id=sub_tool_use_id,
                        content=f"Media billing settlement failed: {type(exc).__name__}: {exc}",
                        is_error=True,
                        result_metadata={**last_result.result_metadata, **artifact_metadata},
                    )
            results[index - 1] = ToolResultBlock(
                tool_use_id=sub_tool_use_id,
                content=last_result.content,
                is_error=last_result.is_error,
                result_metadata={
                    **(last_result.result_metadata or {}),
                    **artifact_metadata,
                    **billing_metadata,
                },
            )

    await asyncio.gather(*(run_one(index) for index in range(1, output_count + 1)))
    completed = [item for item in results if item is not None]
    successes = [item for item in completed if not item.is_error]
    artifact_paths: list[str] = []
    for item in successes:
        paths = (item.result_metadata or {}).get("artifact_paths")
        if isinstance(paths, list):
            artifact_paths.extend(str(path) for path in paths if str(path).strip())
    content_lines = [
        f"{tool_name} media batch completed: {len(successes)}/{output_count} succeeded.",
        *[
            f"[{idx + 1}] {'failed' if item.is_error else 'succeeded'}: {item.content}"
            for idx, item in enumerate(completed)
        ],
    ]
    return ToolResultBlock(
        tool_use_id=tool_use_id,
        content="\n\n".join(content_lines),
        is_error=len(successes) == 0,
        result_metadata={
            "media_batch": True,
            "media_batch_kind": kind,
            "media_batch_output_count": output_count,
            "media_batch_success_count": len(successes),
            "media_batch_failure_count": output_count - len(successes),
            "media_billing_status": "recorded" if successes else "refunded",
            "artifact_paths": artifact_paths,
        },
    )


def _is_retryable_media_error(message: str) -> bool:
    text = str(message or "").lower()
    non_retryable_markers = (
        "usage_limit",
        "billing",
        "reservation",
        "commit",
        "refund",
        "auth",
        "unauthorized",
        "forbidden",
        "invalid input",
        "invalid parameter",
        "content policy",
        "safety",
        "moderation",
        "not supported",
        "unsupported",
        "pricing_not_configured",
        "media_model_pricing_not_configured",
    )
    if any(marker in text for marker in non_retryable_markers):
        return False
    retryable_markers = (
        "timeout",
        "timed out",
        "429",
        "rate limit",
        "rate_limited",
        "temporarily",
        "connection",
        "network",
        "5xx",
        " 500",
        " 502",
        " 503",
        " 504",
        "poll",
    )
    return any(marker in text for marker in retryable_markers)


async def _emit_canvas_subtask_error(hook: Any, metadata: dict[str, object], message: str) -> None:
    if hook is None or not hasattr(hook, "_emit"):
        return
    target_node_id = str(metadata.get("canvas_target_node_id") or "")
    if not target_node_id:
        return
    try:
        await hook._emit(
            "canvas_ops",
            {
                "ops": [
                    {
                        "type": "update_node",
                        "id": target_node_id,
                        "metadata": {
                            "status": "error",
                            "errorDetails": (message or "生成失败")[:1000],
                        },
                    }
                ],
                "request_id": metadata.get("canvas_request_id"),
                "message": "画布生成失败，已更新节点状态。",
            },
            save=False,
        )
    except Exception:
        log.debug("failed to emit canvas subtask error", exc_info=True)


def _resolve_permission_file_path(
    cwd: Path,
    raw_input: dict[str, object],
    parsed_input: object,
) -> str | None:
    for key in ("file_path", "path", "root"):
        value = raw_input.get(key)
        if isinstance(value, str) and value.strip():
            return str(normalize_host_path(cwd, value))

    for attr in ("file_path", "path", "root"):
        value = getattr(parsed_input, attr, None)
        if isinstance(value, str) and value.strip():
            return str(normalize_host_path(cwd, value))

    return None


def _extract_permission_command(
    raw_input: dict[str, object],
    parsed_input: object,
) -> str | None:
    value = raw_input.get("command")
    if isinstance(value, str) and value.strip():
        return value

    value = getattr(parsed_input, "command", None)
    if isinstance(value, str) and value.strip():
        return value

    return None
