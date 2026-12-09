"""Anthropic API client wrapper with retry logic."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Callable, Protocol

from anthropic import APIError, APIStatusError, AsyncAnthropic

from openharness.api.errors import (
    AuthenticationFailure,
    OpenHarnessApiError,
    RateLimitFailure,
    RequestFailure,
)
from openharness.auth.external import (
    claude_attribution_header,
    claude_oauth_betas,
    claude_oauth_headers,
    get_claude_code_session_id,
)
from openharness.api.usage import UsageSnapshot
from openharness.engine.messages import ConversationMessage, assistant_message_from_api

log = logging.getLogger(__name__)

# Retry configuration
MAX_RETRIES = 10
CONSECUTIVE_529_THRESHOLD = 3
BASE_DELAY = 0.5
MAX_DELAY = 60.0
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 529}
OAUTH_BETA_HEADER = "oauth-2025-04-20"

# Watchdog configuration
STREAM_IDLE_TIMEOUT_MS = 120_000 # 提升至 120s
STREAM_STALL_THRESHOLD_MS = 30_000
HEARTBEAT_INTERVAL = 30.0


@dataclass(frozen=True)
class ApiMessageRequest:
    """Input parameters for a model invocation."""

    model: str
    messages: list[ConversationMessage]
    system_prompt: str | list[dict[str, Any]] | None = None
    max_tokens: int = 4096
    tools: list[dict[str, Any]] = field(default_factory=list)
    effort: str | None = None
    openai_web_search: dict[str, Any] | None = None


@dataclass(frozen=True)
class ApiTextDeltaEvent:
    """Incremental text produced by the model."""

    text: str


@dataclass(frozen=True)
class ApiReasoningDeltaEvent:
    """Incremental reasoning produced by the model (thinking process)."""

    text: str


@dataclass(frozen=True)
class ApiMessageCompleteEvent:
    """Terminal event containing the full assistant message."""

    message: ConversationMessage
    usage: UsageSnapshot
    stop_reason: str | None = None


@dataclass(frozen=True)
class ApiRetryEvent:
    """A recoverable upstream failure that will be retried automatically."""

    message: str
    attempt: int
    max_attempts: int
    delay_seconds: float


@dataclass(frozen=True)
class ApiToolCallStartedEvent:
    """A provider-hosted tool call has started."""

    tool_name: str
    tool_use_id: str | None = None
    tool_input: dict[str, Any] = field(default_factory=dict)
    status: str = "running"
    message: str = ""
    metadata: dict[str, Any] | None = None


@dataclass(frozen=True)
class ApiToolCallProgressEvent:
    """Progress from a provider-hosted tool call."""

    tool_name: str
    tool_use_id: str | None = None
    tool_input: dict[str, Any] = field(default_factory=dict)
    status: str = "running"
    message: str = ""
    metadata: dict[str, Any] | None = None


@dataclass(frozen=True)
class ApiToolCallCompletedEvent:
    """A provider-hosted tool call has completed."""

    tool_name: str
    tool_use_id: str | None = None
    tool_input: dict[str, Any] = field(default_factory=dict)
    status: str = "success"
    message: str = ""
    metadata: dict[str, Any] | None = None


ApiStreamEvent = (
    ApiTextDeltaEvent
    | ApiReasoningDeltaEvent
    | ApiMessageCompleteEvent
    | ApiRetryEvent
    | ApiToolCallStartedEvent
    | ApiToolCallProgressEvent
    | ApiToolCallCompletedEvent
)


class SupportsStreamingMessages(Protocol):
    """Protocol used by the query engine in tests and production."""

    async def stream_message(self, request: ApiMessageRequest) -> AsyncIterator[ApiStreamEvent]:
        """Yield streamed events for the request."""


def _is_retryable(exc: Exception) -> bool:
    """Check if an exception is retryable."""
    if isinstance(exc, APIStatusError):
        return exc.status_code in RETRYABLE_STATUS_CODES
    if isinstance(exc, APIError):
        return True  # Network errors are retryable
    if isinstance(exc, (ConnectionError, TimeoutError, OSError)):
        return True
    return False


def _get_retry_delay(attempt: int, exc: Exception | None = None) -> float:
    """Calculate delay with exponential backoff and jitter."""
    import random

    # Check for Retry-After header
    if isinstance(exc, APIStatusError):
        retry_after = getattr(exc, "headers", {})
        if hasattr(retry_after, "get"):
            val = retry_after.get("retry-after")
            if val:
                try:
                    return min(float(val), MAX_DELAY)
                except (ValueError, TypeError):
                    pass

    delay = min(BASE_DELAY * (2 ** attempt), MAX_DELAY)
    jitter = random.uniform(0, delay * 0.25)
    return delay + jitter


async def _smart_sleep(delay: float, attempt: int, max_attempts: int):
    """
    分段休眠并产出心跳 (Status/Retry Events)，防止 SaaS 容器回收。
    """
    remaining = delay
    while remaining > 0:
        chunk = min(remaining, HEARTBEAT_INTERVAL)
        await asyncio.sleep(chunk)
        remaining -= chunk
        if remaining > 0:
            log.debug(f"Still waiting for retry... (remaining {remaining:.1f}s)")


def _merge_consecutive_anthropic_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge consecutive same-role messages so Anthropic strict turn alternation holds."""
    merged: list[dict[str, Any]] = []
    for msg in messages:
        if not merged or merged[-1].get("role") != msg.get("role"):
            merged.append(
                {
                    "role": msg.get("role"),
                    "content": list(msg.get("content") or []),
                }
            )
            continue
        prev_content = merged[-1]["content"]
        curr_content = msg.get("content") or []
        if isinstance(prev_content, list) and isinstance(curr_content, list):
            prev_content.extend(curr_content)
        else:
            merged.append(msg)
    return merged


class AnthropicApiClient:
    """Thin wrapper around the Anthropic async SDK with retry logic."""

    def __init__(
        self,
        api_key: str | None = None,
        *,
        auth_token: str | None = None,
        base_url: str | None = None,
        claude_oauth: bool = False,
        auth_token_resolver: Callable[[], str] | None = None,
    ) -> None:
        self._api_key = api_key
        self._auth_token = auth_token
        self._base_url = base_url
        self._claude_oauth = claude_oauth
        self._auth_token_resolver = auth_token_resolver
        self._session_id = get_claude_code_session_id() if claude_oauth else ""
        self._client = self._create_client()

    def _create_client(self) -> AsyncAnthropic:
        kwargs: dict[str, Any] = {}
        if self._api_key:
            kwargs["api_key"] = self._api_key
        if self._auth_token:
            kwargs["auth_token"] = self._auth_token
            kwargs["default_headers"] = (
                claude_oauth_headers()
                if self._claude_oauth
                else {"anthropic-beta": OAUTH_BETA_HEADER}
            )
        if self._base_url:
            kwargs["base_url"] = self._base_url
        return AsyncAnthropic(**kwargs)

    def _refresh_client_auth(self) -> None:
        if not self._claude_oauth or self._auth_token_resolver is None:
            return
        next_token = self._auth_token_resolver()
        if next_token and next_token != self._auth_token:
            self._auth_token = next_token
            self._client = self._create_client()

    async def stream_message(self, request: ApiMessageRequest) -> AsyncIterator[ApiStreamEvent]:
        """Yield text deltas and the final assistant message with retry on transient errors."""
        last_error: Exception | None = None
        consecutive_529 = 0

        for attempt in range(MAX_RETRIES + 1):
            try:
                self._refresh_client_auth()
                async for event in self._stream_once(request):
                    yield event
                return  # Success
            except OpenHarnessApiError:
                raise  # Auth errors are not retried
            except Exception as exc:
                last_error = exc
                
                # 特殊处理 529 (Overload)
                status_code = getattr(exc, "status_code", None)
                if status_code == 529:
                    consecutive_529 += 1
                    if consecutive_529 >= CONSECUTIVE_529_THRESHOLD:
                        # 触发降级
                        from openharness.api.errors import FallbackTriggeredError
                        fallback_model = "claude-3-haiku-20240307" if "opus" in request.model.lower() else "claude-3-sonnet-20240229"
                        log.error(f"Consecutive 529 detected. Triggering fallback from {request.model} to {fallback_model}")
                        raise FallbackTriggeredError(request.model, fallback_model, "Consecutive 529 errors")

                if attempt >= MAX_RETRIES or not _is_retryable(exc):
                    if isinstance(exc, APIError):
                        raise _translate_api_error(exc) from exc
                    raise RequestFailure(str(exc)) from exc

                delay = _get_retry_delay(attempt, exc)
                status = status_code or "?"
                log.warning(
                    "API request failed (attempt %d/%d, status=%s), retrying in %.1fs: %s",
                    attempt + 1, MAX_RETRIES + 1, status, delay, exc,
                )
                yield ApiRetryEvent(
                    message=str(exc),
                    attempt=attempt + 1,
                    max_attempts=MAX_RETRIES + 1,
                    delay_seconds=delay,
                )
                await _smart_sleep(delay, attempt, MAX_RETRIES + 1)

        if last_error is not None:
            if isinstance(last_error, APIError):
                raise _translate_api_error(last_error) from last_error
            raise RequestFailure(str(last_error)) from last_error

    async def _stream_once(self, request: ApiMessageRequest) -> AsyncIterator[ApiStreamEvent]:
        """Single attempt at streaming a message."""
        params: dict[str, Any] = {
            "model": request.model,
            "messages": _merge_consecutive_anthropic_messages(
                [message.to_api_param() for message in request.messages]
            ),
            "max_tokens": request.max_tokens,
        }
        if request.system_prompt:
            if isinstance(request.system_prompt, list):
                params["system"] = request.system_prompt
            else:
                params["system"] = request.system_prompt
        if self._claude_oauth:
            attribution = claude_attribution_header()
            params["system"] = (
                f"{attribution}\n{params['system']}"
                if params.get("system")
                else attribution
            )
        if request.tools:
            params["tools"] = request.tools
        if self._claude_oauth:
            params["betas"] = claude_oauth_betas()
            params["metadata"] = {
                "user_id": json.dumps(
                    {
                        "device_id": "openharness",
                        "session_id": self._session_id,
                        "account_uuid": "",
                    },
                    separators=(",", ":"),
                )
            }
            params["extra_headers"] = {"x-client-request-id": str(uuid.uuid4())}
        else:
            extra_headers = params.setdefault("extra_headers", {})
            extra_headers.setdefault("anthropic-beta", "prompt-caching-2024-07-31")

        try:
            stream_api = self._client.beta.messages if self._claude_oauth else self._client.messages
            async with stream_api.stream(**params) as stream:
                last_event_time = asyncio.get_event_loop().time()
                
                # 使用 wrap 迭代器来注入 watchdog
                async def _watchdog_iterator():
                    nonlocal last_event_time
                    iterator = stream.__aiter__()
                    while True:
                        try:
                            # 等待下一个事件，带超时
                            event = await asyncio.wait_for(iterator.__anext__(), timeout=STREAM_IDLE_TIMEOUT_MS / 1000)
                            now = asyncio.get_event_loop().time()
                            gap = now - last_event_time
                            if gap > STREAM_STALL_THRESHOLD_MS / 1000:
                                log.warning(f"Streaming stall detected: {gap:.1f}s gap between events.")
                                # 这里可以产出特殊的 StallEvent 如果需要的话
                            last_event_time = now
                            yield event
                        except asyncio.TimeoutError:
                            log.error(f"Streaming idle timeout after {STREAM_IDLE_TIMEOUT_MS}ms. Aborting stream.")
                            raise TimeoutError("Streaming idle timeout")
                        except StopAsyncIteration:
                            break

                async for event in _watchdog_iterator():
                    if getattr(event, "type", None) != "content_block_delta":
                        continue
                    delta = getattr(event, "delta", None)
                    if getattr(delta, "type", None) != "text_delta":
                        continue
                    text = getattr(delta, "text", "")
                    if text:
                        yield ApiTextDeltaEvent(text=text)

                final_message = await stream.get_final_message()
        except APIError as exc:
            if isinstance(exc, APIStatusError) and exc.status_code in RETRYABLE_STATUS_CODES:
                raise  # Let retry logic handle it
            raise _translate_api_error(exc) from exc

        usage = getattr(final_message, "usage", None)
        yield ApiMessageCompleteEvent(
            message=assistant_message_from_api(final_message),
            usage=UsageSnapshot(
                input_tokens=int(getattr(usage, "input_tokens", 0) or 0),
                output_tokens=int(getattr(usage, "output_tokens", 0) or 0),
                # 兼容 Anthropic 格式
                cache_read_input_tokens=getattr(usage, "cache_read_input_tokens", None),
                cache_creation_input_tokens=getattr(usage, "cache_creation_input_tokens", None),
            ),
            stop_reason=getattr(final_message, "stop_reason", None),
        )


def _translate_api_error(exc: APIError) -> OpenHarnessApiError:
    name = exc.__class__.__name__
    if name in {"AuthenticationError", "PermissionDeniedError"}:
        return AuthenticationFailure(str(exc))
    if name == "RateLimitError":
        return RateLimitFailure(str(exc))
    return RequestFailure(str(exc))
