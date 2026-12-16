"""Shared request handling and bounded response readers for HUDOC and HUDOC-EXEC."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Literal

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


def is_challenge(response: aiohttp.ClientResponse, payload: str | bytes = "") -> bool:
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
                        challenge = is_challenge(
                            resp, await read_limited(resp, max_bytes=1024 * 1024)
                        )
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
                    )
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
