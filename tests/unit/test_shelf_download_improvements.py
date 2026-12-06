from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException
from starlette.requests import Request

from grimmlink_adapter.api import books, v2
from grimmlink_adapter.models.grimmlink import GrimmlinkBookSummary
from grimmlink_adapter.official.identity_lookup import GrimmoryIdentityCandidate
from grimmlink_adapter.security.auth_extractor import ClientCredentials, require_v2_credentials
from grimmlink_adapter.services.request_auth import VerifiedBearer
from grimmlink_adapter.services.shelf_service import _normalize_book
from grimmlink_adapter.state.adapter_sessions import AdapterSessionStore


def test_shelf_language_is_preserved_for_pdf_and_absent_value():
    book = {"id": 1, "primaryFile": {"id": 2, "fileName": "a.pdf"},
            "metadata": {"language": "th", "seriesName": "Series", "seriesNumber": 2}}
    summary = _normalize_book(book, "regular")
    assert (summary.language, summary.seriesName, summary.seriesNumber) == ("th", "Series", 2)
    book["metadata"]["language"] = None
    assert _normalize_book(book, "regular").language is None


@pytest.mark.asyncio
async def test_shelf_advertises_primary_download_only_when_database_enabled(monkeypatch):
    book = GrimmlinkBookSummary(bookId=1, bookFileId=2, language="th")
    monkeypatch.setattr(v2._shelf_service, "list_shelf_books", AsyncMock(return_value=[book]))
    monkeypatch.setattr(v2.settings, "GRIMMORY_DB_ENABLED", True)
    result = await v2.list_shelf_items(3, None, None, None, ClientCredentials(bearer_token="token"))
    assert result[0].primaryContentSupported is True
    assert result[0].language == "th"
    monkeypatch.setattr(v2.settings, "GRIMMORY_DB_ENABLED", False)
    result = await v2.list_shelf_items(3, None, None, None, ClientCredentials(bearer_token="token"))
    assert result[0].primaryContentSupported is None


@pytest.mark.asyncio
async def test_reader_cache_is_scoped_and_revoked(monkeypatch):
    first_token, first = await AdapterSessionStore.create("reader", "key", 42)
    other_token, other = await AdapterSessionStore.create("reader", "key", 42)
    verify = AsyncMock(return_value=VerifiedBearer("upstream-token", 42))
    monkeypatch.setattr("grimmlink_adapter.services.request_auth.get_official_bearer", verify)
    request = Request({"type": "http", "path": "/api/grimmlink/v2/shelves", "headers": []})
    try:
        await require_v2_credentials(request, (first_token, first))
        await require_v2_credentials(request, (first_token, first))
        verify.assert_awaited_once()
        await require_v2_credentials(request, (other_token, other))
        assert verify.await_count == 2
        await AdapterSessionStore.invalidate_reader_bearer(first_token)
        await require_v2_credentials(request, (first_token, first))
        assert verify.await_count == 3
        await AdapterSessionStore.revoke(first_token)
        assert await AdapterSessionStore.get_reader_bearer(first_token, first) is None
    finally:
        await AdapterSessionStore.revoke(first_token)
        await AdapterSessionStore.revoke(other_token)


@pytest.mark.asyncio
async def test_primary_download_rejects_changed_or_ambiguous_file(monkeypatch):
    class Client:
        def __init__(self):
            self.download_book_stream = AsyncMock()
        async def get_book_by_id(self, *_args):
            return {"id": 1, "primaryFile": {"id": 2, "fileName": "a.pdf"}}
        async def aclose(self):
            pass

    client = Client()
    monkeypatch.setattr(books, "OfficialGrimmoryClient", lambda: client)
    monkeypatch.setattr(books, "get_official_bearer", AsyncMock(return_value="token"))
    creds = ClientCredentials(bearer_token="token")
    with pytest.raises(HTTPException) as changed:
        await books._stream_book(1, creds, expected_file_id=3)
    assert changed.value.status_code == 409
    candidate = GrimmoryIdentityCandidate(1, 2, "hash", "hash")
    lookup = AsyncMock()
    lookup.enabled = True
    lookup.lookup_file_id.return_value = [candidate]
    lookup.lookup_current_hash.return_value = [candidate, candidate]
    monkeypatch.setattr("grimmlink_adapter.official.identity_lookup.GrimmoryIdentityLookup", lambda: lookup)
    with pytest.raises(HTTPException) as ambiguous:
        await books._stream_book(1, creds, expected_file_id=2)
    assert ambiguous.value.status_code == 409
    client.download_book_stream.assert_not_awaited()


@pytest.mark.asyncio
async def test_primary_download_streams_only_after_identity_check(monkeypatch):
    candidate = GrimmoryIdentityCandidate(1, 2, "hash", "initial")
    lookup = AsyncMock()
    lookup.enabled = True
    lookup.lookup_file_id.return_value = [candidate]
    lookup.lookup_current_hash.return_value = [candidate]
    upstream = httpx.Response(200, content=b"%PDF-1.7\n%%EOF", headers={"content-type": "application/pdf"})
    client = AsyncMock()
    client.get_book_by_id.return_value = {"id": 1, "primaryFile": {"id": 2, "fileName": "a.pdf"}}
    client.download_book_stream.return_value = upstream
    monkeypatch.setattr(books, "OfficialGrimmoryClient", lambda: client)
    monkeypatch.setattr(books, "get_official_bearer", AsyncMock(return_value="token"))
    monkeypatch.setattr("grimmlink_adapter.official.identity_lookup.GrimmoryIdentityLookup", lambda: lookup)
    response = await books._stream_book(1, ClientCredentials(bearer_token="token"), expected_file_id=2)
    body = b"".join([chunk async for chunk in response.body_iterator])
    assert body == b"%PDF-1.7\n%%EOF"
    lookup.lookup_file_id.assert_awaited_once_with(2)
    lookup.lookup_current_hash.assert_awaited_once_with("hash")
    client.get_book_by_id.assert_awaited_once()
    client.download_book_stream.assert_awaited_once_with(1, "token")
