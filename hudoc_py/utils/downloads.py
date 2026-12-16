"""Shared request handling and bounded response readers for HUDOC and HUDOC-EXEC."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit

import aiohttp

from .. import config

logger = logging.getLogger(__name__)


class ResponseTooLargeError(ValueError):
    """Raised when a remote response exceeds its configured byte limit."""


def _declared_length(response: Any) -> int | None:
    value = getattr(response, "headers", {}).get("Content-Length")
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


async def read_limited(response: Any, *, max_bytes: int) -> bytes:
    """Read an aiohttp-like response without allowing unbounded buffering."""
    declared = _declared_length(response)
    if declared is not None and declared > max_bytes:
        raise ResponseTooLargeError(f"declared response size {declared} exceeds {max_bytes} bytes")

    stream = getattr(response, "content", None)
    iterator = getattr(stream, "iter_chunked", None)
    if callable(iterator):
        chunks: list[bytes] = []
        total = 0
        async for chunk in iterator(min(1024 * 1024, max_bytes + 1)):
            total += len(chunk)
            if total > max_bytes:
                raise ResponseTooLargeError(f"response exceeds {max_bytes} bytes")
            chunks.append(chunk)
        return b"".join(chunks)

    payload = await response.read()
    if len(payload) > max_bytes:
        raise ResponseTooLargeError(f"response exceeds {max_bytes} bytes")
    return payload


async def read_text_limited(response: Any, *, max_bytes: int) -> str:
    """Read bounded response bytes and decode with the declared encoding."""
    payload = await read_limited(response, max_bytes=max_bytes)
    get_encoding = getattr(response, "get_encoding", None)
    encoding = get_encoding() if callable(get_encoding) else "utf-8"
    return payload.decode(encoding or "utf-8", errors="replace")


@dataclass(frozen=True)
class DownloadResponse:
    """Network/derivation outcome retained for acquisition manifests."""

    status: Literal["downloaded", "derived", "missing", "error"]
    url: str | None
    payload: str | bytes | None = None
    http_status: int | None = None
    content_type: str | None = None
    attempts: int = 0
    retrieved_at: datetime | None = None
    error: str | None = None


def retry_delay(
    response: aiohttp.ClientResponse, attempt: int, default: float, challenge: bool
) -> float | None:
    """Allow an edge cooldown and honour Retry-After without an unbounded wait."""
    if not challenge and response.status not in config.HUDOC_TRANSIENT_STATUSES:
        return None
    if default > 0 and (challenge or response.status == 403):
        default = max(default, 5.0 * attempt)
    value = getattr(response, "headers", {}).get("Retry-After", "").strip()
    if not value:
        return default
    try:
        if value.isascii() and value.isdigit():
            seconds = float(value)
        else:
            seconds = (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds()
    except (ValueError, TypeError, OverflowError):
        return default
    # A long cooldown should end this request instead of retrying too soon.
    return None if seconds > 60 else max(default, seconds)


async def fetch_response(
    session: aiohttp.ClientSession,
    url: str,
    itemid: str,
    *,
    label: str,
    binary: bool,
    timeout: int,
    max_retries: int,
) -> DownloadResponse:
    """Download one document, keeping interstitials out of every output format."""
    for attempt in range(1, max_retries + 1):
        wait = float(attempt)
        retrieved_at = datetime.now(UTC)
        try:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
                outcome = DownloadResponse(
                    status="error",
                    url=url,
                    http_status=resp.status,
                    content_type=getattr(resp, "headers", {}).get("Content-Type"),
                    attempts=attempt,
                    retrieved_at=retrieved_at,
                )
                challenge = is_challenge(resp)
                if resp.status == 200 and not challenge:
                    payload = (
                        await read_limited(resp, max_bytes=config.HUDOC_MAX_BINARY_BYTES)
                        if binary
                        else await read_text_limited(resp, max_bytes=config.HUDOC_MAX_HTML_BYTES)
                    )
                    challenge = is_challenge(resp, payload)
                    if not challenge:
                        if not payload or (isinstance(payload, str) and not payload.strip()):
                            return replace(outcome, status="missing", error="empty_response_body")
                        return replace(outcome, status="downloaded", payload=payload)
                if resp.status == 204 and not challenge:
                    return replace(outcome, status="missing", error="no_content")
                delay = retry_delay(resp, attempt, wait, challenge)
                if attempt == max_retries or delay is None:
                    error = "cloudflare_challenge" if challenge else f"http_status_{resp.status}"
                    logger.error("Failed %s %s: %s", label, itemid, error)
                    return replace(outcome, error=error)
                if (
                    isinstance(session, _BrowserSession)
                    and attempt == max_retries - 1
                    and (challenge or resp.status == 403)
                ):
                    session.use_browser = True
                wait = delay
        except ResponseTooLargeError as exc:
            logger.error("Oversize %s %s: %s", label, itemid, exc)
            return replace(outcome, error=f"ResponseTooLarge: {exc}")
        except (aiohttp.ClientError, TimeoutError) as exc:
            if attempt == max_retries:
                logger.error("Exception fetching %s %s: %s", label, itemid, exc)
                return DownloadResponse(
                    status="error",
                    url=url,
                    attempts=attempt,
                    retrieved_at=retrieved_at,
                    error=f"{type(exc).__name__}: {exc}",
                )
        await asyncio.sleep(wait)
    raise ValueError("max_retries must be at least 1")


def is_challenge(
    response: aiohttp.ClientResponse | _BrowserResponse, payload: str | bytes = ""
) -> bool:
    """Recognise edge interstitials even when served with a successful status."""
    headers = getattr(response, "headers", {})
    if headers.get("cf-mitigated", "").lower() == "challenge":
        return True
    prefix = payload[:8192]
    if isinstance(prefix, bytes):
        prefix = prefix.decode("ascii", errors="ignore")
    prefix = prefix.lower()
    return any(
        marker in prefix
        for marker in (
            "<title>just a moment...",
            "<title>attention required! | cloudflare",
            "/cdn-cgi/challenge-platform/h/g/orchestrate/",
            "window._cf_chl_opt",
        )
    )


async def search_json(
    session: aiohttp.ClientSession,
    url: str,
    params: dict[str, Any],
    *,
    service: str,
    max_retries: int,
    rate_limit_seconds: float,
) -> dict[str, Any]:
    """Return a search envelope or raise, including on the last transient failure."""
    for attempt in range(1, max_retries + 1):
        wait = rate_limit_seconds * 2 ** (attempt - 1)
        try:
            async with session.get(url, params=params) as resp:
                challenge = is_challenge(resp)
                if resp.status == 200 and not challenge:
                    if "html" in (getattr(resp, "content_type", "") or ""):
                        # HUDOC can serve genuine JSON as text/html on navigation.
                        body = await read_limited(resp, max_bytes=config.HUDOC_MAX_HTML_BYTES)
                        challenge = is_challenge(resp, body)
                        if not challenge and body.lstrip().startswith(b"{"):
                            return _search_envelope(body)
                    else:
                        return await resp.json()
                if challenge:
                    reason = "Cloudflare challenge"
                elif resp.status == 403:
                    reason = "access denied (possible Cloudflare challenge)"
                else:
                    reason = "unexpected response"
                failure = f"status={resp.status} {reason}"
                delay = retry_delay(resp, attempt, wait, challenge)
                if attempt == max_retries or delay is None:
                    raise RuntimeError(
                        f"{service} search failed after {attempt} attempt(s): {failure}"
                        + (
                            " (interactive verification: set ECHR_PY_BROWSER=auto with echr-py[scrape] and Playwright Chromium)"
                            if (challenge or resp.status == 403)
                            and not isinstance(session, _BrowserSession)
                            else ""
                        )
                    )
                if (
                    isinstance(session, _BrowserSession)
                    and attempt == max_retries - 1
                    and (challenge or resp.status == 403)
                ):
                    session.use_browser = True
                wait = delay
        except (aiohttp.ClientError, TimeoutError) as exc:
            if attempt == max_retries:
                raise
            failure = type(exc).__name__
        logger.warning(
            "%s %s on attempt %d/%d (offset %s), retrying in %.1fs",
            service,
            failure,
            attempt,
            max_retries,
            params.get("start"),
            wait,
        )
        await asyncio.sleep(wait)
    raise ValueError("max_retries must be at least 1")


def hudoc_session(**kwargs: Any) -> Any:
    """Use the HTTP client unless the operator explicitly requests a visible browser."""
    engine = os.environ.get("ECHR_PY_BROWSER", "").strip().lower()
    if not engine:
        return aiohttp.ClientSession(**kwargs)
    if engine not in {"auto", "chromium"}:
        raise ValueError("ECHR_PY_BROWSER must be auto, chromium or unset")
    return _BrowserSession(aiohttp.ClientSession(**kwargs) if engine == "auto" else None)


def _search_envelope(body: bytes) -> dict[str, Any]:
    data = json.loads(body)
    if not isinstance(data, dict) or not ({"resultcount", "results"} & data.keys()):
        raise RuntimeError("Invalid HUDOC search response")
    return data


@dataclass
class _BrowserResponse:
    status: int
    headers: Any
    body: bytes

    @property
    def content_type(self) -> str:
        return self.headers.get("Content-Type", "").lower()

    async def read(self) -> bytes:
        return self.body

    async def json(self) -> dict[str, Any]:
        if "json" not in self.content_type:
            raise RuntimeError("Expected a JSON response from HUDOC")
        return _search_envelope(self.body)


def _matches_resource(expected: str, actual: str) -> bool:
    """Ignore parameter order but never accept another query, page, host or document."""
    first, second = urlsplit(expected), urlsplit(actual)
    return (
        first.scheme == second.scheme == "https"
        and first.netloc == second.netloc
        and first.path == second.path
        and sorted(parse_qsl(first.query, keep_blank_values=True))
        == sorted(parse_qsl(second.query, keep_blank_values=True))
    )


class _BrowserSession:
    """One visible, ephemeral browser context with serialised native navigations."""

    def __init__(self, http: aiohttp.ClientSession | None):
        self._http = http
        self.use_browser = http is None
        self._lock = asyncio.Lock()
        self._stack = AsyncExitStack()
        self._context: Any = None
        self._closed = False

    async def __aenter__(self) -> _BrowserSession:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()

    async def close(self) -> None:
        self._closed = True
        try:
            await self._stack.aclose()
        finally:
            if self._http is not None:
                await self._http.close()

    async def _open(self) -> None:
        try:
            from playwright.async_api import Error, async_playwright
        except ImportError as exc:
            raise RuntimeError(
                "Install echr-py[scrape] and run python -m playwright install chromium"
            ) from exc
        driver = await self._stack.enter_async_context(async_playwright())
        try:
            browser = await driver.chromium.launch(headless=False)
        except Error as exc:
            self._closed = True
            raise RuntimeError(
                "Cannot open visible Chromium. Check your display and run "
                "python -m playwright install chromium"
            ) from exc
        self._stack.push_async_callback(browser.close)
        self._context = await browser.new_context(accept_downloads=True)
        self._stack.push_async_callback(self._context.close)

    @asynccontextmanager
    async def get(
        self, url: str, *, params: dict[str, Any] | None = None, timeout: Any = None
    ) -> AsyncIterator[Any]:
        from multidict import CIMultiDict

        if self._closed:
            raise RuntimeError("HUDOC browser session closed")
        if self._http is not None and not self.use_browser:
            options = {"timeout": timeout} if timeout is not None else {}
            async with self._http.get(url, params=params, **options) as resp:
                yield resp
            return
        if url.split("?", 1)[0] not in {
            config.HUDOC_SEARCH_URL,
            config.HUDOC_HTML_URL,
            config.HUDOC_DOCX_URL,
            config.HUDOC_EXEC_SEARCH_URL,
            config.HUDOC_EXEC_HTML_URL,
            config.HUDOC_EXEC_DOCX_URL,
            config.HUDOC_EXEC_PDF_URL,
        }:
            raise ValueError("Interactive mode only supports HUDOC endpoints")
        if params:
            url += "?" + urlencode(params)
        async with self._lock:
            if self._closed:
                raise RuntimeError("HUDOC browser session closed")
            if self._context is None:
                await self._open()
            page = await self._context.new_page()
            try:
                async with asyncio.timeout(180):
                    response = await self._navigate(page, url)
            except TimeoutError as exc:
                self._closed = True
                raise RuntimeError(
                    "HUDOC browser verification timed out after 180 seconds"
                ) from exc
            finally:
                if not page.is_closed():
                    await page.close()
            response.headers = CIMultiDict(response.headers)
            yield response

    async def _navigate(self, page: Any, url: str) -> _BrowserResponse:
        from playwright.async_api import Error as BrowserError

        events: asyncio.Queue[Any] = asyncio.Queue()

        def on_response(response: Any) -> None:
            if (
                response.request.is_navigation_request()
                and response.frame == page.main_frame
                and _matches_resource(url, response.url)
            ):
                events.put_nowait(response)

        page.on("response", on_response)
        page.on("download", events.put_nowait)
        page.on("close", lambda *_: events.put_nowait(None))
        try:
            await page.goto(url, wait_until="commit", timeout=30000)
        except BrowserError as exc:
            # Browsers abort top-level navigations when a download takes over.
            if not any(
                word in str(exc)
                for word in ("Download is starting", "NS_BINDING_ABORTED", "ERR_ABORTED")
            ):
                raise RuntimeError("HUDOC browser navigation failed") from exc
        warned = False
        while True:
            event = await events.get()
            if event is None:
                self._closed = True
                raise RuntimeError("HUDOC browser window closed before verification")
            if not hasattr(event, "request"):
                if not _matches_resource(url, event.url):
                    continue
                path = await event.path()
                if path.stat().st_size > config.HUDOC_MAX_BINARY_BYTES:
                    raise RuntimeError("HUDOC browser download exceeds size limit")
                result = _BrowserResponse(200, {}, path.read_bytes())
            else:
                if 300 <= event.status < 400:
                    continue
                headers = event.headers
                if (
                    event.status == 200
                    and "attachment" in headers.get("content-disposition", "").lower()
                ):
                    continue
                if event.status not in (200, 403, 503):
                    return _BrowserResponse(event.status, headers, b"")
                limit = config.HUDOC_MAX_HTML_BYTES
                if int(headers.get("content-length", 0)) > limit:
                    raise RuntimeError("HUDOC browser response exceeds size limit")
                # A challenge can navigate away before its body is readable.
                if headers.get("cf-mitigated", "").lower() == "challenge":
                    result = _BrowserResponse(event.status, headers, b"")
                else:
                    body = await event.body()
                    if len(body) > limit:
                        raise RuntimeError("HUDOC browser response exceeds size limit")
                    result = _BrowserResponse(event.status, headers, body)
            if not is_challenge(result, result.body):
                return result
            if not warned:
                logger.warning(
                    "Waiting up to 3 minutes for HUDOC. Complete verification if prompted."
                )
                warned = True
