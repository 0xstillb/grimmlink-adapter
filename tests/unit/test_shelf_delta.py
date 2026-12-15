from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from grimmlink_adapter.api import v2
from grimmlink_adapter.main import create_app
from grimmlink_adapter.official.exceptions import OfficialBadResponseError
from grimmlink_adapter.security.auth_extractor import ClientCredentials, require_v2_credentials
from grimmlink_adapter.services.request_auth import VerifiedBearer
from grimmlink_adapter.services.shelf_service import ShelfService

BASE = "/api/grimmlink/v2"


def book(key: int) -> dict[str, object]:
    return {"id": key, "title": f"Book {key}", "primaryFile": {"id": 100 + key, "bookType": "EPUB"}}


async def test_delta_contract_and_access(monkeypatch: pytest.MonkeyPatch) -> None:
    upstream = AsyncMock()
    upstream.get_regular_shelves.return_value = [{"id": 7, "name": "Main"}]
    upstream.get_shelf_books.return_value = [book(i) for i in range(1, 102)]
    monkeypatch.setattr(v2, "_shelf_service", ShelfService(upstream))
    app = create_app()
    url = BASE + "/shelf-sync/regular/7"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get(url)).status_code == 401
        who = 1
        app.dependency_overrides[require_v2_credentials] = lambda: ClientCredentials(bearer_token=VerifiedBearer("ok", who))
        initial = await client.get(url)
        assert initial.headers["cache-control"] == "no-store"
        page = initial.json()
        assert page["mode"] == "full" and len(page["items"]) == 100
        params = {"snapshot": page["snapshotId"], "offset": 100}
        assert (await client.get(url, params=params)).json()["items"][0]["bookId"] == 101
        assert (await client.get(BASE + "/shelf-sync/magic/7", params=params)).status_code == 410
        upstream.get_shelf_books.assert_awaited_once()
        since = {"since": page["revision"]}
        monkeypatch.setattr(v2, "_shelf_service", ShelfService(upstream))
        empty = (await client.get(url, params=since)).json()
        assert empty["mode"] == "delta" and not any(empty[k] for k in ("added", "updated", "removed"))
        upstream.get_shelf_books.return_value = [
            dict(book(2), title="New"), dict(book(3), primaryFile={"id": 999}), *[book(i) for i in range(4, 103)],
        ]
        change = (await client.get(url, params=since)).json()
        assert change["base"] == page["revision"] and change["total"] == 101
        assert change["removed"] == [1] and change["added"][0]["bookId"] == 102
        assert [b["bookId"] for b in change["updated"]] == [2, 3]
        who = 2
        assert (await client.get(url, params=since)).json()["mode"] == "full"
        who = 1
        upstream.get_shelf_books.return_value = []
        assert (await client.get(url, params=since)).json()["mode"] == "full"
        upstream.get_regular_shelves.return_value = []
        assert (await client.get(url, params=since)).status_code == 403


async def test_optional_magic_shelf(monkeypatch: pytest.MonkeyPatch) -> None:
    upstream = AsyncMock()
    upstream.get_magic_shelves.return_value = [{"id": 7, "name": "Reading"}]
    upstream.get_magic_shelf_books.return_value = {
        "content": [{"id": 1, "primaryFileId": 2, "title": "A"}], "page": 0, "size": 50,
        "totalPages": 1, "totalElements": 1, "hasNext": False, "hasPrevious": False,
    }
    monkeypatch.setattr(v2, "_shelf_service", ShelfService(upstream))
    app = create_app()
    app.dependency_overrides[require_v2_credentials] = lambda: ClientCredentials(bearer_token=VerifiedBearer("ok", 10))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get(BASE + "/magic-shelves")).json()[0]["type"] == "magic"
        url = BASE + "/shelf-sync/magic/7"
        first = (await client.get(url)).json()
        assert first["items"][0]["bookFileId"] == 2 and upstream.get_magic_shelf_books.await_count == 2
        assert (await client.delete(url)).status_code == 405
        upstream.get_magic_shelf_books.return_value = {"content": []}
        assert (await client.get(url, params={"since": first["revision"]})).status_code == 502
        upstream.get_magic_shelves.side_effect = OfficialBadResponseError("gone", status_code=404)
        assert (await client.get(BASE + "/magic-shelves")).status_code == 404
        upstream.get_regular_shelves.return_value = [{"id": 7, "name": "Regular"}]
        assert (await client.get(BASE + "/shelves")).json()[0]["type"] == "regular"
