"""Web search tool with native model search priority, Tavily/HTML fallback, and batch queries."""

from __future__ import annotations

import asyncio
import html
import logging
import os
import re
import time
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

import httpx
from pydantic import BaseModel, Field

from openharness.tools.base import BaseTool, ToolExecutionContext, ToolResult
from openharness.utils.network_guard import (
    NetworkGuardError,
    ensure_public_http_url,
    fetch_public_http_response,
)

logger = logging.getLogger(__name__)

_BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_TAVILY_SEARCH_URL = "https://api.tavily.com/search"
_MAX_BATCH_QUERIES = 5
_TRANSIENT_HTML_STATUS_CODES = frozenset({502, 503, 504, 522})
_SEARCH_CACHE_TTL_SECONDS = 180.0
_SEARCH_CACHE_MAX_ENTRIES = 64
_THREAD_SEARCH_CACHE: dict[str, dict[tuple[str, int], tuple[float, dict[str, Any]]]] = {}


def _get_cached_search_payload(
    context: ToolExecutionContext | None,
    query: str,
    max_results: int,
) -> dict[str, Any] | None:
    thread_id = str((getattr(context, "metadata", None) or {}).get("thread_id") or "").strip()
    if not thread_id:
        return None
    bucket = _THREAD_SEARCH_CACHE.get(thread_id)
    if not bucket:
        return None
    key = (query.strip().lower(), max_results)
    entry = bucket.get(key)
    if entry is None:
        return None
    expires_at, payload = entry
    if time.monotonic() > expires_at:
        bucket.pop(key, None)
        return None
    return payload


def _store_cached_search_payload(
    context: ToolExecutionContext | None,
    query: str,
    max_results: int,
    payload: dict[str, Any],
) -> None:
    thread_id = str((getattr(context, "metadata", None) or {}).get("thread_id") or "").strip()
    if not thread_id:
        return
    bucket = _THREAD_SEARCH_CACHE.setdefault(thread_id, {})
    if len(bucket) >= _SEARCH_CACHE_MAX_ENTRIES:
        now = time.monotonic()
        expired = [k for k, (exp, _) in bucket.items() if now > exp]
        for k in expired:
            bucket.pop(k, None)
        while len(bucket) >= _SEARCH_CACHE_MAX_ENTRIES:
            bucket.pop(next(iter(bucket)))
    bucket[(query.strip().lower(), max_results)] = (time.monotonic() + _SEARCH_CACHE_TTL_SECONDS, payload)


class WebSearchToolInput(BaseModel):
    """Arguments for a web search."""

    query: str | None = Field(default=None, description="Search query")
    queries: list[str] | None = Field(
        default=None,
        description="Optional batch of up to 5 search queries executed concurrently",
    )
    max_results: int = Field(default=5, ge=1, le=10, description="Maximum number of results per query")
    search_url: str | None = Field(
        default=None,
        description="Optional override for the HTML search endpoint, useful for private search backends or testing.",
    )


def _normalize_queries(arguments: WebSearchToolInput) -> list[str]:
    raw_items: list[str] = []
    if arguments.query is not None and arguments.query.strip():
        raw_items.append(arguments.query.strip())
    if arguments.queries:
        for item in arguments.queries:
            cleaned = str(item or "").strip()
            if cleaned:
                raw_items.append(cleaned)
    deduped = list(dict.fromkeys(raw_items))
    return deduped[:_MAX_BATCH_QUERIES]


def _resolve_tavily_api_key(context: ToolExecutionContext | None) -> str:
    metadata = getattr(context, "metadata", None) or {}
    cfg = metadata.get("web_search_config")
    if isinstance(cfg, dict):
        key = str(cfg.get("tavily_api_key") or "").strip()
        if key:
            return key
    return str(os.environ.get("TAVILY_API_KEY") or "").strip()


async def _search_via_tavily(
    query: str,
    *,
    api_key: str,
    max_results: int,
) -> list[dict[str, str]]:
    await ensure_public_http_url(_TAVILY_SEARCH_URL)
    async with httpx.AsyncClient(timeout=20.0, trust_env=False) as client:
        response = await client.post(
            _TAVILY_SEARCH_URL,
            json={
                "api_key": api_key,
                "query": query,
                "max_results": max_results,
                "search_depth": "basic",
                "include_answer": False,
            },
        )
        response.raise_for_status()
    payload = response.json()
    raw_results = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(raw_results, list):
        return []
    parsed: list[dict[str, str]] = []
    for item in raw_results[:max_results]:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        url = str(item.get("url") or "").strip()
        snippet = re.sub(r"\s+", " ", str(item.get("content") or "")).strip()
        if title and url:
            parsed.append({"title": title, "url": url, "snippet": snippet[:500]})
    return parsed


async def _search_via_html(
    query: str,
    *,
    endpoint: str,
    max_results: int,
) -> list[dict[str, str]]:
    last_exc: Exception | None = None
    response: httpx.Response | None = None
    for attempt in range(2):
        try:
            response = await fetch_public_http_response(
                endpoint,
                params={"q": query},
                headers={"User-Agent": _BROWSER_USER_AGENT},
                timeout=20.0,
            )
            if response.status_code in _TRANSIENT_HTML_STATUS_CODES and attempt == 0:
                await asyncio.sleep(0.5)
                continue
            response.raise_for_status()
            last_exc = None
            break
        except (httpx.HTTPError, NetworkGuardError) as exc:
            last_exc = exc
            is_network_guard = isinstance(exc, NetworkGuardError)
            is_transient_http = isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in _TRANSIENT_HTML_STATUS_CODES
            is_timeout = isinstance(exc, httpx.TimeoutException)
            if not is_network_guard and attempt == 0 and (is_transient_http or is_timeout):
                await asyncio.sleep(0.5)
                continue
            raise
    if last_exc is not None or response is None:
        raise last_exc or RuntimeError("search request failed")
    return _parse_search_results(response.text, limit=max_results)


def _format_single_query_output(
    query: str,
    results: list[dict[str, str]],
    *,
    answer: str = "",
) -> str:
    clean_answer = str(answer or "").strip()
    if not results and not clean_answer:
        return f"No search results found for: {query}. Try broader or alternative keywords."
    lines = [f"Search results for: {query}"]
    if clean_answer:
        lines.append(f"Summary:\n{clean_answer[:1500]}")
    if results:
        if clean_answer:
            lines.append("Sources:")
        for index, result in enumerate(results, start=1):
            lines.append(f"{index}. {result['title']}")
            lines.append(f"   URL: {result['url']}")
            if result.get("snippet"):
                lines.append(f"   {result['snippet']}")
    return "\n".join(lines)


def _format_native_search_output(query: str, payload: dict[str, Any]) -> str:
    raw_results = payload.get("results") if isinstance(payload, dict) else None
    results: list[dict[str, str]] = []
    if isinstance(raw_results, list):
        for item in raw_results:
            if not isinstance(item, dict):
                continue
            url = str(item.get("url") or "").strip()
            if not url:
                continue
            title = str(item.get("title") or "").strip() or url
            snippet = str(item.get("snippet") or "").strip()
            results.append({"title": title, "url": url, "snippet": snippet})
    answer = str(payload.get("answer") or "").strip() if isinstance(payload, dict) else ""
    return _format_single_query_output(query, results, answer=answer)


class WebSearchTool(BaseTool):
    """Run a web search and return compact top results."""

    name = "web_search"
    description = (
        "Search the web using native model search with fallback and return compact top results "
        "(grounded summary, titles, URLs, snippets). "
        "Supports either a single `query` or a batch `queries` list (up to 5 queries concurrently)."
    )
    input_model = WebSearchToolInput

    def is_read_only(self, arguments: WebSearchToolInput) -> bool:
        del arguments
        return True

    async def execute(
        self,
        arguments: WebSearchToolInput,
        context: ToolExecutionContext,
    ) -> ToolResult:
        queries = _normalize_queries(arguments)
        if not queries:
            return ToolResult(output="web_search failed: query or queries must be non-empty", is_error=True)

        explicit_url = arguments.search_url
        env_url = os.environ.get("OPENHARNESS_WEB_SEARCH_URL")
        use_override_endpoint = bool(explicit_url or env_url)
        html_endpoint = explicit_url or env_url or "https://html.duckduckgo.com/html/"
        metadata = getattr(context, "metadata", None) or {}
        native_runner = None if use_override_endpoint else metadata.get("native_web_search_runner")
        tavily_key = "" if use_override_endpoint else _resolve_tavily_api_key(context)

        async def _run_one(query_text: str) -> tuple[str, dict[str, Any] | None, str | None]:
            if not explicit_url:
                cached = _get_cached_search_payload(context, query_text, arguments.max_results)
                if cached is not None:
                    return query_text, cached, None

            if callable(native_runner):
                try:
                    native_payload = await native_runner(query_text, arguments.max_results)
                    if isinstance(native_payload, dict) and (
                        native_payload.get("results") or str(native_payload.get("answer") or "").strip()
                    ):
                        if not explicit_url:
                            _store_cached_search_payload(context, query_text, arguments.max_results, native_payload)
                        return query_text, native_payload, None
                except Exception as exc:
                    logger.warning(
                        "Native web_search failed (%s); falling back to secondary search",
                        type(exc).__name__,
                    )

            if tavily_key:
                try:
                    tavily_results = await _search_via_tavily(
                        query_text,
                        api_key=tavily_key,
                        max_results=arguments.max_results,
                    )
                    payload = {"provider": "tavily", "results": tavily_results}
                    if not explicit_url:
                        _store_cached_search_payload(context, query_text, arguments.max_results, payload)
                    return query_text, payload, None
                except httpx.HTTPStatusError as exc:
                    logger.warning("Tavily web_search failed with HTTP %s; falling back to HTML search", exc.response.status_code)
                except (httpx.HTTPError, NetworkGuardError, ValueError) as exc:
                    logger.warning("Tavily web_search failed (%s); falling back to HTML search", type(exc).__name__)

            try:
                html_results = await _search_via_html(
                    query_text,
                    endpoint=html_endpoint,
                    max_results=arguments.max_results,
                )
                payload = {"provider": "html", "results": html_results}
                if not explicit_url and html_results:
                    _store_cached_search_payload(context, query_text, arguments.max_results, payload)
                return query_text, payload, None
            except (httpx.HTTPError, NetworkGuardError) as exc:
                return query_text, None, f"web_search failed: {exc}"

        if len(queries) == 1:
            q, payload, err = await _run_one(queries[0])
            if err is not None:
                return ToolResult(output=err, is_error=True)
            return ToolResult(
                output=_format_native_search_output(q, payload or {}),
                is_error=False,
                metadata={"search_provider": (payload or {}).get("provider", "html")},
            )

        sem = asyncio.Semaphore(4)

        async def _bounded_run(q_text: str):
            async with sem:
                return await _run_one(q_text)

        outcomes = await asyncio.gather(*(_bounded_run(q) for q in queries))
        sections: list[str] = []
        any_success = False
        providers: list[str] = []
        for q, payload, err in outcomes:
            if err is not None:
                sections.append(f"Query: {q}\nError: {err}")
            else:
                any_success = True
                p_name = str((payload or {}).get("provider") or "html")
                if p_name not in providers:
                    providers.append(p_name)
                sections.append(_format_native_search_output(q, payload or {}))
        return ToolResult(
            output="\n\n---\n\n".join(sections),
            is_error=not any_success,
            metadata={"search_providers": providers},
        )


def _parse_search_results(body: str, *, limit: int) -> list[dict[str, str]]:
    snippets = [
        _clean_html(match.group("snippet"))
        for match in re.finditer(
            r'<(?:a|div|span)[^>]+class="[^"]*(?:result__snippet|result-snippet)[^"]*"[^>]*>(?P<snippet>.*?)</(?:a|div|span)>',
            body,
            flags=re.IGNORECASE | re.DOTALL,
        )
    ]

    results: list[dict[str, str]] = []
    anchor_matches = re.finditer(
        r"<a(?P<attrs>[^>]+)>(?P<title>.*?)</a>",
        body,
        flags=re.IGNORECASE | re.DOTALL,
    )
    for index, match in enumerate(anchor_matches):
        attrs = match.group("attrs")
        class_match = re.search(r'class="(?P<class>[^"]+)"', attrs, flags=re.IGNORECASE)
        if class_match is None:
            continue
        class_names = class_match.group("class")
        if "result__a" not in class_names and "result-link" not in class_names:
            continue
        href_match = re.search(r'href="(?P<href>[^"]+)"', attrs, flags=re.IGNORECASE)
        if href_match is None:
            continue
        title = _clean_html(match.group("title"))
        url = _normalize_result_url(href_match.group("href"))
        snippet = snippets[index] if index < len(snippets) else ""
        if title and url:
            results.append({"title": title, "url": url, "snippet": snippet})
        if len(results) >= limit:
            break
    return results


def _normalize_result_url(raw_url: str) -> str:
    parsed = urlparse(raw_url)
    if parsed.netloc.endswith("duckduckgo.com") and parsed.path.startswith("/l/"):
        target = parse_qs(parsed.query).get("uddg", [""])[0]
        return unquote(target) if target else raw_url
    return raw_url


def _clean_html(fragment: str) -> str:
    text = re.sub(r"(?s)<[^>]+>", " ", fragment)
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text
