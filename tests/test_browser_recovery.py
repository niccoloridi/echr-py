"""Offline checks for opt-in, bounded HUDOC browser recovery."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hudoc_py import config
from hudoc_py.main.downloader import fetch_document_html_response
from hudoc_py.utils import downloads as net


class Page:
    def __init__(self, events):
        self.main_frame = object()
        self.handlers = {}
        self.events = events
        self.close = AsyncMock()

    def on(self, name, handler):
        self.handlers[name] = handler

    def is_closed(self):
        return False

    async def goto(self, url, **kwargs):
        for event in self.events:
            if event is None:
                self.handlers["close"]()
            else:
                response = SimpleNamespace(
                    url=event.get("url", url),
                    frame=event.get("frame", self.main_frame),
                    request=SimpleNamespace(is_navigation_request=lambda: True),
                    headers=event.get("headers", {"content-type": "text/html"}),
                    status=event.get("status", 200),
                    body=AsyncMock(return_value=event.get("body", b"")),
                )
                self.handlers["response"](response)


async def search(session):
    return await net.search_json(
        session,
        config.HUDOC_SEARCH_URL,
        {"start": 0, "query": "a b"},
        service="HUDOC",
        max_retries=3,
        rate_limit_seconds=0,
    )


class Http:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.close = AsyncMock()
        self.calls = 0

    @asynccontextmanager
    async def get(self, url, **kwargs):
        self.calls += 1
        yield next(self.responses)


def test_browser_rejects_unknown_modes(monkeypatch):
    monkeypatch.setenv("ECHR_PY_BROWSER", "unknown")
    with pytest.raises(ValueError, match="ECHR_PY_BROWSER"):
        net.hudoc_session()


async def test_auto_stays_on_http_for_transient_failure(monkeypatch):
    monkeypatch.setenv("ECHR_PY_BROWSER", "auto")
    http = Http(
        [
            net._BrowserResponse(403, {}, b""),
            net._BrowserResponse(200, {"Content-Type": "text/html"}, b'{"resultcount":2}'),
        ]
    )
    monkeypatch.setattr(net.aiohttp, "ClientSession", lambda: http)
    async with net.hudoc_session() as session:
        assert (await search(session))["resultcount"] == 2
        assert not session.use_browser and session._context is None
    http.close.assert_awaited_once()


async def test_recover_same_query_after_challenge(monkeypatch):
    pytest.importorskip("playwright.async_api")
    monkeypatch.setenv("ECHR_PY_BROWSER", "auto")
    http = Http([net._BrowserResponse(403, {}, b"")] * 2)
    monkeypatch.setattr(net.aiohttp, "ClientSession", lambda: http)
    page = Page(
        [
            {"status": 403, "headers": {"cf-mitigated": "challenge"}},
            {"body": b"<title>Just a moment...</title>"},
            {"url": "https://example.com/app/query/results?start=0&query=a+b"},
            {"url": config.HUDOC_SEARCH_URL + "?start=2&query=a+b"},
            {"frame": object()},
            {"url": config.HUDOC_SEARCH_URL + "?query=a%20b&start=0", "body": b'{"resultcount":3}'},
        ]
    )
    async with net.hudoc_session() as session:
        session._context = SimpleNamespace(new_page=AsyncMock(return_value=page))
        assert (await search(session))["resultcount"] == 3
        assert http.calls == 2 and session.use_browser
        page.close.assert_awaited_once()


async def test_download_recovery(monkeypatch):
    pytest.importorskip("playwright.async_api")
    monkeypatch.setattr(net.asyncio, "sleep", AsyncMock())
    http = Http([net._BrowserResponse(200, {}, b"<title>Just a moment...</title>")] * 2)
    page = Page([{"body": b"<p>Judgment</p>"}])
    async with net._BrowserSession(http) as session:
        session._context = SimpleNamespace(new_page=AsyncMock(return_value=page))
        response = await fetch_document_html_response(session, "001-1")
        assert response.attempts == 3 and response.payload == "<p>Judgment</p>"


async def test_do_not_open_browser_when_retry_after_too_long():
    http = Http([net._BrowserResponse(403, {"Retry-After": "120"}, b"")])
    async with net._BrowserSession(http) as session:
        with pytest.raises(RuntimeError, match="status=403"):
            await search(session)
        assert not session.use_browser


async def test_close_and_timeout_stop_queued_requests(monkeypatch):
    pytest.importorskip("playwright.async_api")
    for events, reason in [([None], "closed"), ([], "timed out")]:
        async with net._BrowserSession(None) as session:
            page = Page(events)
            session._context = SimpleNamespace(new_page=AsyncMock(return_value=page))
            if not events:
                monkeypatch.setattr(session, "_navigate", AsyncMock(side_effect=TimeoutError))
            with pytest.raises(RuntimeError, match=reason):
                await search(session)
            with pytest.raises(RuntimeError, match="closed"):
                await search(session)
            session._context.new_page.assert_awaited_once()


async def test_browser_only_accepts_hudoc_urls():
    async with net._BrowserSession(None) as session:
        with pytest.raises(ValueError, match="HUDOC endpoints"):
            async with session.get("https://example.com/app/query/results"):
                pytest.fail("unexpected navigation")
