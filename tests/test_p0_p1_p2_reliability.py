"""Targeted regression tests for P0/P1/P2 reliability and performance fixes."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

from openharness.api.client import ApiMessageCompleteEvent, ApiTextDeltaEvent
from openharness.api.usage import UsageSnapshot
from openharness.config.settings import PermissionSettings, Settings
from openharness.engine.messages import ConversationMessage, TextBlock, ToolUseBlock
from openharness.engine.query import QueryContext, run_query
import openharness.engine.query as query_module
from openharness.engine.stream_events import AssistantTurnComplete, ErrorEvent, StatusEvent, ToolExecutionCompleted
from openharness.permissions import PermissionChecker, PermissionMode
from openharness.sandbox.adapter import SandboxUnavailableError
from openharness.sandbox.e2b_backend import E2BSandboxSession
from openharness.tools import ToolRegistry
from openharness.tools.base import BaseTool, ToolExecutionContext, ToolResult
from openharness.tools.file_read_tool import FileReadTool, FileReadToolInput
from openharness.tools.sandbox_workspace import ensure_spilled_tool_outputs_in_sandbox
from openharness.tools.web_search_tool import WebSearchTool, WebSearchToolInput
from pydantic import BaseModel


class _DummyToolInput(BaseModel):
    value: str = "ok"


class _SlowOnceTool(BaseTool):
    name = "slow_once"
    description = "Simulates a tool whose result arrives right after a 0.2s wait timeout."
    input_model = _DummyToolInput

    async def execute(self, arguments: _DummyToolInput, context: ToolExecutionContext) -> ToolResult:
        del context
        await asyncio.sleep(0.05)
        return ToolResult(output=f"done:{arguments.value}")


@pytest.mark.asyncio
async def test_p0_spilled_tool_outputs_synced_once_across_fresh_metadata_copies(tmp_path: Path):
    spill_dir = tmp_path / ".openharness" / "tool_artifacts"
    spill_dir.mkdir(parents=True)
    (spill_dir / "20261209-144152-web_fetch-abc.txt").write_text("hello world", encoding="utf-8")

    class _FakeSession:
        sandbox_id = "sbx_123"

        def __init__(self) -> None:
            self.mkdir_calls = 0
            self.writes: list[tuple[str, bytes]] = []

        async def exec_command(self, cmd: str, **_kwargs):
            self.mkdir_calls += 1

            class _Proc:
                returncode = 0

                async def communicate(self):
                    return b"", b""

            return _Proc()

        async def write_file_binary(self, path: str, content: bytes) -> None:
            await asyncio.sleep(0.01)
            self.writes.append((path, content))

    session = _FakeSession()
    base_meta = {"host_workspace": str(tmp_path), "primary_workspace": "/home/user/tasks/t1"}

    # Simulate two concurrent tool calls and a third sequential call, each receiving a fresh metadata shallow copy.
    await asyncio.gather(
        ensure_spilled_tool_outputs_in_sandbox(ToolExecutionContext(cwd=tmp_path, metadata={**base_meta}), session),
        ensure_spilled_tool_outputs_in_sandbox(ToolExecutionContext(cwd=tmp_path, metadata={**base_meta}), session),
    )
    await ensure_spilled_tool_outputs_in_sandbox(ToolExecutionContext(cwd=tmp_path, metadata={**base_meta}), session)

    assert session.mkdir_calls == 1
    assert len(session.writes) == 1
    assert session.writes[0][0].endswith("/.openharness/tool_artifacts/20261209-144152-web_fetch-abc.txt")


@pytest.mark.asyncio
async def test_p0_single_queue_does_not_lose_result_on_wait_for_race(tmp_path: Path, monkeypatch):
    # Force single_queue.get() wait_for to time out right after single_task finishes
    orig_wait_for = asyncio.wait_for
    call_count = 0

    async def flaky_wait_for(aw, timeout=None):
        nonlocal call_count
        call_count += 1
        if call_count == 1 and timeout == 0.2:
            # Let the underlying task finish, then raise TimeoutError on wait_for as in a tick race
            await asyncio.sleep(0.06)
            aw.close()
            raise asyncio.TimeoutError()
        return await orig_wait_for(aw, timeout=timeout)

    monkeypatch.setattr(query_module.asyncio, "wait_for", flaky_wait_for)

    registry = ToolRegistry()
    registry.register(_SlowOnceTool())

    class _Client:
        def __init__(self) -> None:
            self.turn = 0

        async def stream_message(self, request):
            del request
            self.turn += 1
            if self.turn == 1:
                msg = ConversationMessage(
                    role="assistant",
                    content=[ToolUseBlock(id="t1", name="slow_once", input={"value": "ok"})],
                )
            else:
                msg = ConversationMessage(role="assistant", content=[TextBlock(text="all good")])
                yield ApiTextDeltaEvent(text="all good")
            yield ApiMessageCompleteEvent(
                message=msg,
                usage=UsageSnapshot(input_tokens=10, output_tokens=5),
                stop_reason="tool_use" if self.turn == 1 else "end_turn",
            )

    context = QueryContext(
        api_client=_Client(),
        tool_registry=registry,
        permission_checker=PermissionChecker(PermissionSettings(mode=PermissionMode.FULL_AUTO)),
        cwd=tmp_path,
        model="test-model",
        system_prompt="test",
        max_tokens=512,
    )
    events = [evt async for evt, _ in run_query(context, [ConversationMessage.from_user_text("go")])]
    completed = [e for e in events if isinstance(e, ToolExecutionCompleted)]
    assert len(completed) == 1
    assert completed[0].is_error is False
    assert completed[0].output == "done:ok"


@pytest.mark.asyncio
async def test_p0_file_read_image_offloads_and_returns_image(tmp_path: Path):
    # Minimal 1x1 PNG
    png_bytes = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc```\x00\x00"
        b"\x00\x04\x00\x01\xf6\x178U\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    img_path = tmp_path / "pixel.png"
    img_path.write_bytes(png_bytes)

    res = await FileReadTool().execute(FileReadToolInput(path="pixel.png"), ToolExecutionContext(cwd=tmp_path))
    assert res.is_error is False
    assert len(res.images) == 1


@pytest.mark.asyncio
async def test_p0_e2b_exec_command_passes_timeout_and_reconnects_on_unreachable(monkeypatch):
    async def _noop_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr("openharness.sandbox.e2b_backend.asyncio.sleep", _noop_sleep)

    session = E2BSandboxSession(settings=Settings(), sandbox_id="sbx_test")
    calls: list[dict] = []

    class _FakeResult:
        exit_code = 0
        stdout = "recovered ok"
        stderr = ""

    class _FakeCommands:
        def __init__(self, fail_first: bool) -> None:
            self.fail_first = fail_first

        def run(self, cmd: str, **kwargs):
            calls.append({"cmd": cmd, **kwargs})
            if self.fail_first and len(calls) == 1:
                raise RuntimeError("SandboxUnreachableException: envd port is not open (502 Bad Gateway)")
            return _FakeResult()

    fake_sbx_1 = SimpleNamespace(commands=_FakeCommands(fail_first=True))
    fake_sbx_2 = SimpleNamespace(commands=_FakeCommands(fail_first=False))
    session._sandbox = fake_sbx_1

    async def fake_resume():
        session._sandbox = fake_sbx_2

    monkeypatch.setattr(session, "resume", fake_resume)

    proc = await session.exec_command("echo hi", timeout=120.0)
    stdout, _ = await proc.communicate()
    assert proc.returncode == 0
    assert stdout == b"recovered ok"
    assert len(calls) == 2
    assert calls[0]["timeout"] == 120.0
    assert calls[1]["timeout"] == 120.0


@pytest.mark.asyncio
async def test_p0_empty_assistant_message_retries_and_succeeds(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(query_module, "EMPTY_RESPONSE_RETRY_BASE_DELAY_SECONDS", 0.0)

    class _FlakyClient:
        def __init__(self) -> None:
            self.calls = 0

        async def stream_message(self, request):
            del request
            self.calls += 1
            if self.calls <= 2:
                msg = ConversationMessage(role="assistant", content=[])
                stop = "end_turn"
            else:
                msg = ConversationMessage(role="assistant", content=[TextBlock(text="recovered answer")])
                yield ApiTextDeltaEvent(text="recovered answer")
                stop = "end_turn"
            yield ApiMessageCompleteEvent(
                message=msg,
                usage=UsageSnapshot(input_tokens=10, output_tokens=5),
                stop_reason=stop,
            )

    client = _FlakyClient()
    context = QueryContext(
        api_client=client,
        tool_registry=ToolRegistry(),
        permission_checker=PermissionChecker(PermissionSettings(mode=PermissionMode.FULL_AUTO)),
        cwd=tmp_path,
        model="test-model",
        system_prompt="test",
        max_tokens=512,
        max_turns=2,
    )
    events = [evt async for evt, _ in run_query(context, [ConversationMessage.from_user_text("hi")])]
    assert client.calls == 3
    assert any(isinstance(e, StatusEvent) and e.kind == "model_retrying" for e in events)
    assert any(isinstance(e, AssistantTurnComplete) and e.message.text == "recovered answer" for e in events)
    assert not any(isinstance(e, ErrorEvent) for e in events)


@pytest.mark.asyncio
async def test_p0_empty_assistant_message_fails_after_max_retries(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(query_module, "EMPTY_RESPONSE_RETRY_BASE_DELAY_SECONDS", 0.0)

    class _AlwaysEmptyClient:
        def __init__(self) -> None:
            self.calls = 0

        async def stream_message(self, request):
            del request
            self.calls += 1
            yield ApiMessageCompleteEvent(
                message=ConversationMessage(role="assistant", content=[]),
                usage=UsageSnapshot(input_tokens=0, output_tokens=0),
                stop_reason="end_turn",
            )

    client = _AlwaysEmptyClient()
    context = QueryContext(
        api_client=client,
        tool_registry=ToolRegistry(),
        permission_checker=PermissionChecker(PermissionSettings(mode=PermissionMode.FULL_AUTO)),
        cwd=tmp_path,
        model="test-model",
        system_prompt="test",
        max_tokens=512,
    )
    events = [evt async for evt, _ in run_query(context, [ConversationMessage.from_user_text("hi")])]
    assert client.calls == 3  # 1 initial + 2 retries
    assert any(isinstance(e, ErrorEvent) and "empty assistant message" in e.message for e in events)


@pytest.mark.asyncio
async def test_p0_web_search_zero_results_is_not_error(tmp_path: Path, monkeypatch):
    async def fake_fetch(url: str, **kwargs: object) -> httpx.Response:
        return httpx.Response(200, text="<html><body>No matches</body></html>", request=httpx.Request("GET", url))

    monkeypatch.setitem(WebSearchTool.execute.__globals__, "fetch_public_http_response", fake_fetch)

    res = await WebSearchTool().execute(
        WebSearchToolInput(query="xyznonexistentquery123", search_url="https://search.example.com/html"),
        ToolExecutionContext(cwd=tmp_path),
    )
    assert res.is_error is False
    assert "No search results found" in res.output


# ---------------------------------------------------------------------------
# P1 tests: WebSearch multi-provider/batch, WebFetch Playwright/cache, Subagent
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_web_search_tavily_primary_and_failover(tmp_path: Path, monkeypatch):
    from openharness.tools import web_search_tool

    async def fake_ensure_public(url: str) -> None:
        del url

    monkeypatch.setattr(web_search_tool, "ensure_public_http_url", fake_ensure_public)
    monkeypatch.delenv("OPENHARNESS_WEB_SEARCH_URL", raising=False)

    # 1. Tavily primary success
    class _TavilyOkClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url: str, json: dict):
            assert json["api_key"] == "tvly-secret-123"
            return httpx.Response(
                200,
                json={"results": [{"title": "Tavily Hit", "url": "https://tavily.test/1", "content": "great result"}]},
                request=httpx.Request("POST", url),
            )

    monkeypatch.setattr(web_search_tool.httpx, "AsyncClient", _TavilyOkClient)

    res = await WebSearchTool().execute(
        WebSearchToolInput(query="ai dubbing"),
        ToolExecutionContext(cwd=tmp_path, metadata={"web_search_config": {"tavily_api_key": "tvly-secret-123"}}),
    )
    assert res.is_error is False
    assert "Tavily Hit" in res.output

    # 2. Tavily 500 -> automatic fallback to HTML search without leaking api_key
    class _TavilyFailClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url: str, json: dict):
            return httpx.Response(500, text="server error", request=httpx.Request("POST", url))

    async def fake_html_fetch(url: str, **kwargs):
        del kwargs
        html = '<a class="result__a" href="https://fallback.test/2">Fallback Hit</a><div class="result__snippet">from html</div>'
        return httpx.Response(200, text=html, request=httpx.Request("GET", url))

    monkeypatch.setattr(web_search_tool.httpx, "AsyncClient", _TavilyFailClient)
    monkeypatch.setattr(web_search_tool, "fetch_public_http_response", fake_html_fetch)

    res2 = await WebSearchTool().execute(
        WebSearchToolInput(queries=["query one", "query two"]),
        ToolExecutionContext(cwd=tmp_path, metadata={"web_search_config": {"tavily_api_key": "tvly-secret-123"}}),
    )
    assert res2.is_error is False
    assert "Fallback Hit" in res2.output
    assert "tvly-secret-123" not in res2.output


@pytest.mark.asyncio
async def test_p1_web_fetch_playwright_fallback_and_thread_cache(tmp_path: Path, monkeypatch):
    from openharness.tools import web_fetch_tool

    web_fetch_tool._THREAD_FETCH_CACHE.clear()
    fetch_calls = 0

    async def fake_fetch(url: str, **kwargs):
        nonlocal fetch_calls
        del kwargs
        fetch_calls += 1
        resp = httpx.Response(403, request=httpx.Request("GET", url))
        raise httpx.HTTPStatusError("403 Forbidden", request=resp.request, response=resp)

    monkeypatch.setattr(web_fetch_tool, "fetch_public_http_response", fake_fetch)
    monkeypatch.setattr(web_fetch_tool, "_validate_url", lambda _url: (True, ""))

    exec_scripts: list[str] = []

    class _FakeProc:
        returncode = 0

        async def communicate(self):
            return b"<html><body><h1>Playwright Rendered</h1><p>Body content here</p></body></html>", b""

    class _FakeSession:
        is_running = True

        async def exec_command(self, script: str, **_kwargs):
            exec_scripts.append(script)
            return _FakeProc()

    async def fake_get_session(_ctx):
        return _FakeSession()

    monkeypatch.setattr("openharness.tools.sandbox_workspace.uses_e2b_task_workspace", lambda _ctx: True)
    monkeypatch.setattr("openharness.tools.sandbox_workspace.get_e2b_task_session", fake_get_session)

    from openharness.tools.web_fetch_tool import WebFetchTool, WebFetchToolInput

    ctx_a = ToolExecutionContext(cwd=tmp_path, metadata={"workspace_backend": "e2b", "thread_id": "thread_A"})
    r1 = await WebFetchTool().execute(WebFetchToolInput(url="https://example.com/pw"), ctx_a)
    r2 = await WebFetchTool().execute(WebFetchToolInput(url="https://example.com/pw"), ctx_a)
    assert r1.is_error is False
    assert "Playwright Rendered" in r1.output
    assert "sync_playwright" in exec_scripts[0]
    assert r2.metadata.get("cache_hit") is True
    assert fetch_calls == 1  # second call in same thread hit cache

    # Different thread must NOT hit thread_A's cache
    ctx_b = ToolExecutionContext(cwd=tmp_path, metadata={"workspace_backend": "e2b", "thread_id": "thread_B"})
    r3 = await WebFetchTool().execute(WebFetchToolInput(url="https://example.com/pw"), ctx_b)
    assert r3.metadata.get("cache_hit") is None
    assert fetch_calls == 2


@pytest.mark.asyncio
async def test_p1_subagent_wrap_up_before_max_turns_and_partial_recovery(tmp_path: Path):
    from openharness.coordinator.subagent_runtime import SubagentRuntime

    # 1. Wrap-up disables tools on the final turn so subagent completes gracefully instead of MaxTurnsExceeded
    class _LoopingTool(BaseTool):
        name = "glob"
        description = "probe"
        input_model = _DummyToolInput

        async def execute(self, arguments: _DummyToolInput, context: ToolExecutionContext) -> ToolResult:
            del arguments, context
            return ToolResult(output="step data")

    reg = ToolRegistry()
    reg.register(_LoopingTool())

    class _WrapClient:
        def __init__(self) -> None:
            self.seen_tool_counts: list[int] = []

        async def stream_message(self, request):
            self.seen_tool_counts.append(len(request.tools or []))
            if request.tools:
                msg = ConversationMessage(
                    role="assistant",
                    content=[
                        TextBlock(text="intermediate notes"),
                        ToolUseBlock(id=f"c_{len(self.seen_tool_counts)}", name="glob", input={"value": "x"}),
                    ],
                )
                stop = "tool_use"
            else:
                msg = ConversationMessage(role="assistant", content=[TextBlock(text="final wrapped summary")])
                yield ApiTextDeltaEvent(text="final wrapped summary")
                stop = "end_turn"
            yield ApiMessageCompleteEvent(
                message=msg,
                usage=UsageSnapshot(input_tokens=10, output_tokens=5),
                stop_reason=stop,
            )

    client = _WrapClient()
    ctx = QueryContext(
        api_client=client,
        tool_registry=reg,
        permission_checker=PermissionChecker(PermissionSettings(mode=PermissionMode.FULL_AUTO)),
        cwd=tmp_path,
        model="test-model",
        system_prompt="test",
        max_tokens=512,
        max_turns=3,
        wrap_up_before_max_turns=1,
    )
    events = [evt async for evt, _ in run_query(ctx, [ConversationMessage.from_user_text("work")])]
    assert client.seen_tool_counts == [1, 1, 0]
    finals = [e for e in events if isinstance(e, AssistantTurnComplete)]
    assert finals[-1].message.text == "final wrapped summary"

    # 2. SubagentRuntime recovers partial output on failure
    class _FailingAfterProgressClient:
        def __init__(self) -> None:
            self.calls = 0

        async def stream_message(self, request):
            del request
            self.calls += 1
            if self.calls == 1:
                msg = ConversationMessage(
                    role="assistant",
                    content=[
                        TextBlock(text="Valuable partial findings: Fish Audio S3 Pro costs $15/M bytes."),
                        ToolUseBlock(id="c_fail", name="glob", input={"value": "next"}),
                    ],
                )
                yield ApiMessageCompleteEvent(
                    message=msg,
                    usage=UsageSnapshot(input_tokens=10, output_tokens=5),
                    stop_reason="tool_use",
                )
            else:
                raise RuntimeError("boom after turn 1")

    rt = SubagentRuntime(
        api_client=_FailingAfterProgressClient(),
        tool_registry=reg,
        permission_checker=PermissionChecker(PermissionSettings(mode=PermissionMode.FULL_AUTO)),
        cwd=tmp_path,
        default_model="test-model",
        default_max_turns=6,
    )
    rec = await rt.spawn(prompt="research", description="test partial", name="worker-p1")
    await rt.wait_for_agents(agent_ids=[rec.agent_id], timeout_seconds=5.0)
    assert rec.status == "failed"
    assert rec.metadata.get("partial_output_recovered") is True
    assert "PARTIAL OUTPUT RECOVERED" in rec.output
    assert "Fish Audio S3 Pro costs $15/M bytes" in rec.output


# ---------------------------------------------------------------------------
# P2 tests: Failure streak guard, bash sleep guard, write-root guidance, run_code stdlib
# ---------------------------------------------------------------------------


def test_p2_repeat_tool_tracker_failure_streaks():
    from openharness.engine.query import RepeatToolTracker

    tracker = RepeatToolTracker()
    assert tracker.record_results([("web_search", True, "522 timeout")]) is None
    assert tracker.record_results([("web_search", True, "522 timeout")]) is None
    warn = tracker.record_results([("web_search", True, "522 timeout")])
    assert warn is not None
    assert "Consecutive Tool Failure Warning" in warn
    assert "3 consecutive times" in warn
    # Success resets the streak
    assert tracker.record_results([("web_search", False, "ok")]) is None
    assert tracker.record_results([("web_search", True, "err")]) is None


@pytest.mark.asyncio
async def test_p2_bash_blocks_sleep_when_subagent_running(tmp_path: Path):
    from openharness.tools.bash_tool import BashTool, BashToolInput

    class _ActiveRuntime:
        def has_running(self) -> bool:
            return True

    ctx = ToolExecutionContext(cwd=tmp_path, metadata={"subagent_runtime": _ActiveRuntime()})
    blocked = await BashTool().execute(BashToolInput(command="sleep 100; echo done"), ctx)
    assert blocked.is_error is True
    assert blocked.metadata.get("subagent_sleep_blocked") is True
    assert "wait_agent" in blocked.output

    # Short sleep inside normal command is NOT blocked
    ok = await BashTool().execute(BashToolInput(command="python -c \"print('ok')\""), ctx)
    assert ok.is_error is False


def test_p2_sandbox_write_root_error_includes_guidance(tmp_path: Path):
    from openharness.tools.sandbox_workspace import to_sandbox_path

    ctx = ToolExecutionContext(
        cwd=tmp_path,
        metadata={"primary_workspace": "/home/user/tasks/t1", "workspace_backend": "e2b"},
    )
    with pytest.raises(ValueError, match="Write inside /home/user/tasks/t1"):
        to_sandbox_path(ctx, "/home/user/other/file.md", for_write=True)


@pytest.mark.asyncio
async def test_p2_run_code_allows_safe_stdlib_and_blocks_urllib_request(tmp_path: Path):
    from openharness.engine.query import _execute_tool_call
    from openharness.tools import create_default_tool_registry

    registry = create_default_tool_registry()
    context = QueryContext(
        api_client=object(),
        tool_registry=registry,
        permission_checker=PermissionChecker(PermissionSettings(mode=PermissionMode.FULL_AUTO)),
        cwd=tmp_path,
        model="test-model",
        system_prompt="test",
        max_tokens=512,
    )

    good_script = """
import urllib.parse
from urllib.parse import quote, urlparse
from collections import Counter
from datetime import datetime, timezone
from statistics import mean
import html

q = quote("AI 配音")
qs = urllib.parse.urlencode({"a": 1})
host = urlparse("https://docs.fish.audio/llms.txt").netloc
c = Counter(["a", "b", "a"])
top = c.most_common(1)[0][0]
dt = datetime(2026, 12, 9, tzinfo=timezone.utc).isoformat()
avg = mean([10, 20])
esc = html.escape("<b>hi</b>")
return {"q": q, "qs": qs, "host": host, "a": c["a"], "top": top, "dt": dt, "avg": avg, "esc": esc}
"""
    ok = await _execute_tool_call(context, "run_code", "ptc_good", {"code": good_script})
    assert not ok.is_error
    assert "AI%20%E9%85%8D%E9%9F%B3" in ok.content
    assert "docs.fish.audio" in ok.content
    assert "2026-12-09" in ok.content
    assert "&lt;b&gt;hi&lt;/b&gt;" in ok.content

    for bad_script in (
        "import urllib.request\nprint(1)",
        "from urllib.request import urlopen\nprint(1)",
    ):
        bad = await _execute_tool_call(context, "run_code", "ptc_bad", {"code": bad_script})
        assert bad.is_error is True
        assert "not permitted" in bad.content.lower()


@pytest.mark.asyncio
async def test_native_web_search_runner_priority_cache_and_fallback(tmp_path: Path, monkeypatch):
    from openharness.tools import web_search_tool

    web_search_tool._THREAD_SEARCH_CACHE.clear()
    monkeypatch.delenv("OPENHARNESS_WEB_SEARCH_URL", raising=False)

    native_calls: list[tuple[str, int]] = []
    tavily_called = False

    async def fake_native_ok(query: str, max_results: int):
        native_calls.append((query, max_results))
        return {
            "provider": "gemini_grounding:googleapis",
            "answer": "Fish Audio S3 Pro costs $15 per million UTF-8 bytes.",
            "results": [
                {
                    "title": "Fish Audio Pricing",
                    "url": "https://docs.fish.audio/pricing",
                    "snippet": "S3 Pro pricing is $15/M UTF-8 bytes.",
                }
            ],
        }

    async def fail_if_tavily_called(*_args, **_kwargs):
        nonlocal tavily_called
        tavily_called = True
        raise AssertionError("Tavily should not be called when native runner succeeds")

    monkeypatch.setattr(web_search_tool, "_search_via_tavily", fail_if_tavily_called)

    ctx = ToolExecutionContext(
        cwd=tmp_path,
        metadata={
            "thread_id": "thread_native_1",
            "native_web_search_runner": fake_native_ok,
            "web_search_config": {"tavily_api_key": "tvly-unused"},
        },
    )
    res1 = await WebSearchTool().execute(WebSearchToolInput(query="Fish Audio pricing"), ctx)
    res2 = await WebSearchTool().execute(WebSearchToolInput(query="Fish Audio pricing"), ctx)

    assert res1.is_error is False
    assert "Summary:" in res1.output
    assert "Fish Audio S3 Pro costs $15" in res1.output
    assert "https://docs.fish.audio/pricing" in res1.output
    assert res1.metadata.get("search_provider") == "gemini_grounding:googleapis"
    assert tavily_called is False
    assert len(native_calls) == 1  # second call served from per-thread cache

    # Fallback: when native_runner raises, it falls back cleanly to HTML search
    async def broken_native(_query: str, _max_results: int):
        raise RuntimeError("upstream down")

    async def fake_html_fetch(url: str, **kwargs):
        del kwargs
        html = '<a class="result__a" href="https://fallback.example/doc">HTML Fallback</a><div class="result__snippet">ok</div>'
        return httpx.Response(200, text=html, request=httpx.Request("GET", url))

    monkeypatch.setattr(web_search_tool, "fetch_public_http_response", fake_html_fetch)
    ctx_fallback = ToolExecutionContext(
        cwd=tmp_path,
        metadata={
            "thread_id": "thread_native_2",
            "native_web_search_runner": broken_native,
        },
    )
    res_fb = await WebSearchTool().execute(WebSearchToolInput(query="Fish Audio pricing"), ctx_fallback)
    assert res_fb.is_error is False
    assert "HTML Fallback" in res_fb.output



