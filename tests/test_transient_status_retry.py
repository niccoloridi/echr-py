"""HTTP 403 (the Cloudflare challenge in front of HUDOC) is retried like 429 and 5xx, within the bounded policy."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from hudoc_py.main import downloader
from hudoc_py.main.client import AsyncHudocClient


class _Stream:
    def __init__(self, chunks):
        self.chunks = chunks

    async def iter_chunked(self, _size):
        for chunk in self.chunks:
            yield chunk


class _Response:
    def __init__(self, status: int, *, body: str = "", data: dict[str, Any] | None = None):
        self.status = status
        self._body = body
        self._data = data or {}
        self.headers = {"Content-Type": "text/html"}
        self.content_type = "application/json" if data is not None else "text/html"
        self.content = _Stream([body.encode()])

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self):
        return self._data

    async def text(self):
        return self._body

    def get_encoding(self):
        return "utf-8"


class _Session:
    def __init__(self, responses: list[_Response]):
        self.responses = responses
        self.calls = 0

    def get(self, url, **_kwargs):
        response = self.responses[min(self.calls, len(self.responses) - 1)]
        self.calls += 1
        return response


CHALLENGE = "<!DOCTYPE html><html><head><title>Just a moment...</title></head></html>"


def test_search_client_retries_cloudflare_403_then_succeeds():
    client = AsyncHudocClient(rate_limit_seconds=0.0, max_retries=3)
    client.session = _Session(
        [_Response(403, body=CHALLENGE), _Response(200, data={"resultcount": 1, "results": []})]
    )
    data = asyncio.run(client._request({"query": "x"}))
    assert data["resultcount"] == 1
    assert client.session.calls == 2


def test_search_client_gives_up_after_bounded_403_retries():
    client = AsyncHudocClient(rate_limit_seconds=0.0, max_retries=3)
    client.session = _Session([_Response(403, body=CHALLENGE)])
    with pytest.raises(RuntimeError, match="status=403"):
        asyncio.run(client._request({"query": "x"}))
    assert client.session.calls == 3


def test_search_client_user_agent_names_package_and_version():
    from hudoc_py import __version__
    from hudoc_py.main.client import user_agent

    assert user_agent() == f"echr-py/{__version__} (+https://github.com/niccoloridi/echr-py)"


def test_downloader_retries_403_then_downloads(monkeypatch):
    monkeypatch.setattr(downloader.asyncio, "sleep", _no_sleep)
    session = _Session(
        [_Response(403, body=CHALLENGE), _Response(200, body="<html>judgment</html>")]
    )
    response = asyncio.run(
        downloader._fetch_response(
            session, "https://hudoc", "001-1", label="HTML", binary=False, timeout=5, max_retries=3
        )
    )
    assert response.status == "downloaded"
    assert response.attempts == 2
    assert response.payload == "<html>judgment</html>"


def test_downloader_records_persistent_403_as_typed_error(monkeypatch):
    monkeypatch.setattr(downloader.asyncio, "sleep", _no_sleep)
    session = _Session([_Response(403, body=CHALLENGE)])
    response = asyncio.run(
        downloader._fetch_response(
            session, "https://hudoc", "001-1", label="HTML", binary=False, timeout=5, max_retries=3
        )
    )
    assert response.status == "error"
    assert response.http_status == 403
    assert response.attempts == 3
    assert response.error == "http_status_403"


async def _no_sleep(_seconds):
    return None


@pytest.mark.parametrize("status", [403, 429, 503])
async def test_exec_search_and_count_never_return_empty_on_failure(status):
    from hudoc_py.execution.client import AsyncHudocExecClient

    client = AsyncHudocExecClient(rate_limit_seconds=0.0, max_retries=2)
    session = _Session([_Response(status, body=CHALLENGE)])
    client.session = session
    with pytest.raises(RuntimeError, match=f"status={status}"):
        await client.count("x")
    with pytest.raises(RuntimeError, match=f"status={status}"):
        await client._fetch_page(query="x", start=0, length=1, select="execidentifier")
    assert session.calls == 4


async def test_exec_count_retries_then_returns_real_count():
    from hudoc_py.execution.client import AsyncHudocExecClient

    client = AsyncHudocExecClient(rate_limit_seconds=0.0)
    client.session = _Session([_Response(403), _Response(200, data={"resultcount": 7})])
    assert await client.count("x") == 7


async def test_search_rejects_challenge_with_success_status(monkeypatch):
    from unittest.mock import AsyncMock

    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    client = AsyncHudocClient()
    client.session = _Session([_Response(200, body=CHALLENGE)])
    with pytest.raises(RuntimeError, match="Cloudflare challenge"):
        await client.count(query="x")
    assert client.session.calls == 3
    assert [c.args for c in sleep.await_args_list] == [(5.0,), (10.0,)]


async def test_permanent_client_error_is_not_retried():
    client = AsyncHudocClient(rate_limit_seconds=0.0)
    client.session = _Session([_Response(400)])
    with pytest.raises(RuntimeError, match="status=400"):
        await client.count(query="x")
    assert client.session.calls == 1


async def test_interstitial_never_reaches_html_text_or_docx_files(tmp_path, monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    session = _Session([_Response(200, body="<title>Attention Required! | Cloudflare</title>")])
    batch = downloader.AsyncDocumentDownloader(tmp_path, save_docx=True)
    assert not await batch.fetch_and_save(session, "001-1")
    assert not list(tmp_path.glob("*/*"))
    for fmt in ("html", "docx"):
        outcome = batch.last_outcomes["001-1"][fmt]
        assert outcome.status == "error"
        assert outcome.error == "cloudflare_challenge"
        assert outcome.attempts == 3
        assert outcome.payload is None


async def test_exec_downloads_reject_challenge_header_and_retry(monkeypatch):
    from hudoc_py.execution.downloader import fetch_exec_document_docx, fetch_exec_document_html
    from hudoc_py.execution.raw_download import fetch_exec_document_pdf

    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    challenge = _Response(200, body="<html>Verify your identity</html>")
    challenge.headers["cf-mitigated"] = "challenge"
    for fetch, payload in [
        (fetch_exec_document_html, "<p>Judgment</p>"),
        (fetch_exec_document_docx, b"PK\x03\x04"),
        (fetch_exec_document_pdf, b"%PDF-1.7" + b"x" * 30),
    ]:
        body = payload if isinstance(payload, str) else payload.decode()
        session = _Session([challenge, _Response(200, body=body)])
        assert await fetch(session, "store-id") == payload
        assert session.calls == 2


async def test_cloudflare_retry_after_overrides_short_backoff(monkeypatch):
    from unittest.mock import AsyncMock

    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    blocked = _Response(403, body=CHALLENGE)
    blocked.headers["Retry-After"] = "18"
    client = AsyncHudocClient()
    client.session = _Session([blocked, _Response(200, data={"resultcount": 2})])
    assert await client.count(query="x") == 2
    sleep.assert_awaited_once_with(18.0)


async def test_long_retry_after_stops_download_instead_of_retrying_early():
    blocked = _Response(403, body=CHALLENGE)
    blocked.headers["Retry-After"] = "120"
    session = _Session([blocked])
    response = await downloader.fetch_document_html_response(session, "001-1")
    assert response.http_status == 403
    assert response.status == "error"
    assert session.calls == 1


async def test_http_date_retry_after_and_malformed_value():
    from datetime import UTC, datetime, timedelta
    from email.utils import format_datetime

    from hudoc_py.utils.downloads import retry_delay

    blocked = _Response(429)
    blocked.headers["Retry-After"] = format_datetime(
        datetime.now(UTC) + timedelta(seconds=40), usegmt=True
    )
    assert 35 < retry_delay(blocked, 1, 0.5, False) <= 40
    blocked.headers["Retry-After"] = "not a date"
    assert retry_delay(blocked, 1, 0.5, False) == 0.5
