"""Exercise the V2 Continue Reading route through both HTTP clients."""

from typing import Any

import httpx
import pytest

from grimmlink_adapter.api import v2
from grimmlink_adapter.main import create_app
from grimmlink_adapter.official.client import OfficialGrimmoryClient
from grimmlink_adapter.security.auth_extractor import ClientCredentials, require_v2_credentials
from grimmlink_adapter.services.request_auth import VerifiedBearer

ROUTE = "/api/grimmlink/v2/continue-reading"


def book(number: int, fmt: str = "EPUB", status: str = "READING") -> dict[str, Any]:
    return {
        "id": number, "title": f"Novel {number}", "readStatus": status,
        "lastReadTime": f"2026-12-01T12:00:{number:02d}Z",
        "metadata": {"authors": ["Author"], "description": "private"},
        "primaryFile": {"id": number + 100, "bookType": fmt, "fileName": f"{number}.epub", "filePath": "/nas"},
        "epubProgress": {"percentage": 0.0, "cfi": "private"},
        "pdfProgress": {"page": 42, "percentage": 0.42},
    }


async def test_continue_reading_is_scoped_and_compact(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    def upstream(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.url.path == "/api/v1/books/page"
        assert request.url.params.get_list("facet") == ["read_status:READING", "read_status:RE_READING"]
        assert request.url.params["facet_logic"] == "or" and request.url.params["sort"] == "-lastReadTime"
        assert request.url.params["size"] == "100"
        rows = [
            book(1), book(2, "PDF", "RE_READING"), book(3, status="READ"), book(4, "AUDIOBOOK"),
            dict(book(5), isPhysical=True), dict(book(6), lastReadTime=None), book(7, status="UNREAD"),
        ] if request.headers["authorization"] == "Bearer first" else []
        return httpx.Response(200, json={"page": {"totalElements": len(rows)}, "content": rows})

    app = create_app()
    async with (
        httpx.AsyncClient(base_url="http://official", transport=httpx.MockTransport(upstream)) as transport,
        httpx.AsyncClient(base_url="http://adapter", transport=httpx.ASGITransport(app=app)) as client,
    ):
        monkeypatch.setattr(v2, "OfficialGrimmoryClient", lambda: OfficialGrimmoryClient(base_url="http://official", client=transport))
        assert (await client.get(ROUTE)).status_code == 401
        account = VerifiedBearer("first", 1)
        app.dependency_overrides[require_v2_credentials] = lambda: ClientCredentials(bearer_token=account)
        assert (await client.get(ROUTE + "?limit=21")).status_code == 422
        assert not calls
        result = await client.get(ROUTE)
        assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
        assert len(calls) == 1 and "private" not in result.text and "/nas" not in result.text
        pdf, epub = result.json()["items"]
        assert pdf["bookId"] == 2 and pdf["bookFileId"] == 102 and pdf["page"] == 42
        assert pdf["percentage"] == 0.42 and epub["percentage"] == 0 and "page" not in epub
        assert epub["author"] == "Author" and epub["lastRead"] < pdf["lastRead"]
        assert (await client.get(ROUTE + "?limit=1")).json() == {"items": [pdf], "truncated": True}
        account = VerifiedBearer("second", 2)
        assert (await client.get(ROUTE)).json() == {"items": [], "truncated": False}


@pytest.mark.parametrize(("status", "data", "expected"), [
    (403, {}, 403), (500, {}, 502), (200, {}, 502),
    (200, {"page": {"totalElements": 2}, "content": [book(1)]}, 502),
    (200, {"page": {"totalElements": 2}, "content": [book(1), book(1)]}, 502),
    (200, {"page": {"totalElements": 1}, "content": [dict(book(1), primaryFile={"id": 2, "bookId": 3})]}, 502),
])
async def test_failed_or_invalid_lists_never_look_empty(
    monkeypatch: pytest.MonkeyPatch, status: int, data: dict[str, Any], expected: int,
) -> None:
    app = create_app()
    app.dependency_overrides[require_v2_credentials] = lambda: ClientCredentials(bearer_token=VerifiedBearer("first", 1))
    upstream = httpx.MockTransport(lambda _: httpx.Response(status, json=data))
    async with (
        httpx.AsyncClient(base_url="http://official", transport=upstream) as transport,
        httpx.AsyncClient(base_url="http://adapter", transport=httpx.ASGITransport(app=app)) as client,
    ):
        monkeypatch.setattr(v2, "OfficialGrimmoryClient", lambda: OfficialGrimmoryClient(base_url="http://official", client=transport))
        assert (await client.get(ROUTE)).status_code == expected
