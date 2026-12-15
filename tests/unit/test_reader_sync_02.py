"""Integration boundaries for snapshot paging and guarded V2 writes."""

from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient

from grimmlink_adapter.api import v2
from grimmlink_adapter.main import create_app
from grimmlink_adapter.models.v2 import V2ProgressRequest
from grimmlink_adapter.security.auth_extractor import ClientCredentials, require_v2_credentials
from grimmlink_adapter.services import shelf_service
from grimmlink_adapter.services.progress_service import ProgressService
from grimmlink_adapter.services.request_auth import VerifiedBearer
from grimmlink_adapter.services.shelf_service import ShelfService


@pytest.mark.parametrize("size", [0, 99, 100, 101, 1000])
async def test_snapshot_http(size: int, monkeypatch: pytest.MonkeyPatch) -> None:
    upstream = AsyncMock()
    upstream.get_shelf_books.return_value = [{"id": i, "title": str(i)} for i in range(1, size + 1)]
    upstream.get_regular_shelves.return_value = [{"id": 5, "name": "Shelf"}]
    persist = AsyncMock()
    monkeypatch.setattr(shelf_service.ShelfOwnershipCache, "replace_shelf_ownership", persist)
    monkeypatch.setattr(shelf_service, "get_official_bearer", AsyncMock(return_value="user-a"))
    monkeypatch.setattr(v2, "_shelf_service", ShelfService(upstream))
    app = create_app()
    app.dependency_overrides[require_v2_credentials] = lambda: ClientCredentials(bearer_token="user-a")
    url = "/api/grimmlink/v2/shelves/5/items"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        caps = (await client.get("/api/grimmlink/v2/capabilities")).json()["features"]
        assert caps["shelfSnapshotV1"] and caps["progressRevisionV1"]
        token = "start"
        ids: list[int] = []
        for offset in range(0, max(size, 1), 100):
            response = await client.get(url, params={"snapshot": token, "offset": offset, "limit": 100})
            assert response.status_code == 200, response.text
            data = response.json()
            assert data["total"] == size and data["offset"] == offset
            assert token == "start" or token == data["snapshotId"]
            token = data["snapshotId"]
            ids.extend(item["bookId"] for item in data["items"])
            upstream.get_shelf_books.return_value = []
        assert ids == list(range(1, size + 1))
        upstream.get_shelf_books.assert_awaited_once()
        persist.assert_awaited_once()
        assert (await client.get(url)).json() == []


async def test_snapshot_isolation_expiry_revocation_and_duplicates(monkeypatch: pytest.MonkeyPatch) -> None:
    upstream = AsyncMock()
    upstream.get_shelf_books.return_value = [{"id": 1}, {"id": 2}]
    upstream.get_regular_shelves.return_value = [{"id": 5, "name": "Shelf"}]
    service = ShelfService(upstream)
    creds = ClientCredentials(bearer_token="a")
    auth = AsyncMock(return_value="a")
    monkeypatch.setattr(shelf_service, "get_official_bearer", auth)
    token, _, _ = await service.snapshot_page(5, creds, "start", 0, 1)
    auth.return_value = "b"
    with pytest.raises(HTTPException) as exc:
        await service.snapshot_page(5, creds, token, 1, 1)
    assert exc.value.status_code == 410
    auth.return_value = "a"
    with pytest.raises(HTTPException) as exc:
        await service.snapshot_page(6, creds, token, 1, 1)
    assert exc.value.status_code == 410
    with patch.object(shelf_service, "time") as clock:
        clock.monotonic.return_value = service._snapshots[token].expires
        with pytest.raises(HTTPException) as exc:
            await service.snapshot_page(5, creds, token, 1, 1)
        assert exc.value.status_code == 410
    token, _, _ = await service.snapshot_page(5, creds, "start", 0, 1)
    upstream.get_regular_shelves.return_value = []
    with pytest.raises(HTTPException) as exc:
        await service.snapshot_page(5, creds, token, 1, 1)
    assert exc.value.status_code == 403
    upstream.get_shelf_books.return_value = [{"id": 1}, {"id": 1}]
    with pytest.raises(HTTPException) as exc:
        await service.snapshot_page(5, creds, "start", 0, 1)
    assert exc.value.status_code == 502


@pytest.mark.parametrize("change", ["book", "native", "none"])
async def test_guarded_pdf_write_rechecks_both_sources_in_same_second(
    change: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    upstream = AsyncMock()
    upstream.get_book_by_id.return_value = {
        "lastReadTime": "1970-01-01T00:03:20Z", "pdfProgress": {"page": 55, "percentage": 55},
    }
    upstream.get_koreader_progress.return_value = {"progress": "55", "timestamp": 200, "percentage": 0.55}
    service = ProgressService(upstream)
    bearer = VerifiedBearer("token", 789)
    creds = ClientCredentials(username="reader", md5_key="key", bearer_token=bearer)
    monkeypatch.setattr(v2, "_progress_service", service)
    monkeypatch.setattr(service, "_resolve_bearer_book", AsyncMock(return_value=(bearer, 444, 555, "PDF")))
    monkeypatch.setattr(service, "_mark_reading_if_started", AsyncMock(return_value="updated"))
    monkeypatch.setattr("grimmlink_adapter.services.progress_service.get_official_bearer", AsyncMock(return_value=bearer))
    current = await v2.get_v2_progress("guarded-pdf", "koreader", creds)
    if change == "book":
        upstream.get_book_by_id.return_value["pdfProgress"]["page"] = 56
    elif change == "native":
        upstream.get_koreader_progress.return_value["progress"] = "56"
    request = V2ProgressRequest.model_validate({
        "operationId": str(uuid4()), "source": "koreader", "fraction": 0.42,
        "position": {"format": "PDF", "page": 42, "totalPages": 100},
        "updatedAt": "1970-01-01T00:03:21Z", "expectedRevision": current["revision"],
        "expectedUpdatedAt": current["bookUpdatedAt"],
    })
    result = await v2.put_v2_progress("guarded-pdf", request, creds)
    if change == "none":
        upstream.update_book_progress.assert_awaited_once()
        upstream.update_koreader_progress.assert_awaited_once()
    else:
        assert result["conflictDetected"] and result["conflictReason"] == "position_changed"
        upstream.update_book_progress.assert_not_awaited()
        upstream.update_koreader_progress.assert_not_awaited()
