"""Account isolation, history retention and last progress outcomes."""

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient

from grimmlink_adapter.api import v2
from grimmlink_adapter.main import create_app
from grimmlink_adapter.models.v2 import V2ProgressRequest
from grimmlink_adapter.security.auth_extractor import ClientCredentials, require_v2_credentials
from grimmlink_adapter.services.request_auth import VerifiedBearer
from grimmlink_adapter.state import reader_activity

BASE = "/api/grimmlink/v2"


def payload(page: int) -> V2ProgressRequest:
    return V2ProgressRequest.model_validate({
        "operationId": str(uuid4()), "source": "koreader", "fraction": page / 100,
        "position": {"format": "PDF", "page": page, "totalPages": 100},
        "updatedAt": "2026-12-01T12:15:20Z", "device": {"id": "private-id", "name": "iReader"},
    })


async def test_reader_activity_contract_and_account_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app()
    owner = 31415
    upstream = AsyncMock(return_value={"projection": "official-book-api", "nativeSync": "synced"})
    monkeypatch.setattr(v2._progress_service, "update_progress", upstream)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        devices = BASE + "/local/devices"
        progress = BASE + "/progress/secret-book-hash"
        history = progress + "/history"
        for endpoint in (devices, history):
            assert (await client.get(endpoint)).status_code == 401
        app.dependency_overrides[require_v2_credentials] = lambda: ClientCredentials(
            bearer_token=VerifiedBearer("private-token", owner),
        )
        data = payload(42).model_dump(mode="json")
        for _ in range(2):
            assert (await client.put(progress, json=data)).is_success
        assert (await client.get(devices)).json()["devices"][0]["outcome"] == "synced"
        upstream.return_value = {"conflictDetected": True, "updated": False}
        await client.put(progress, json=payload(9).model_dump(mode="json"))
        assert (await client.get(devices)).json()["devices"][0]["outcome"] == "conflict"
        upstream.return_value = {"nativeSync": "failed", "projection": "official-book-api"}
        await client.put(progress, json=payload(13).model_dump(mode="json"))
        assert (await client.get(devices)).json()["devices"][0]["outcome"] == "partial"
        upstream.side_effect = HTTPException(502, "sensitive-key")
        assert (await client.put(progress, json=payload(7).model_dump(mode="json"))).status_code == 502
        result = await client.get(devices)
        assert result.headers["cache-control"] == "no-store"
        assert all(secret not in result.text for secret in ["private-id", "private-token", "secret-book-hash", "sensitive-key"])
        row = result.json()["devices"][0]
        assert row["name"] == "iReader" and row["lastSuccess"] and row["errorCode"] == 502
        assert row["outcome"] == "failed"
        saved = await client.get(history)
        assert saved.headers["cache-control"] == "no-store"
        assert [r["position"]["page"] for r in saved.json()["items"]] == [42]
        owner += 1
        assert (await client.get(devices)).json()["devices"] == []
        assert (await client.get(history)).json()["items"] == []


async def test_history_is_bounded_and_scoped() -> None:
    for page in range(1, 35):
        req = payload(page)
        assert req.device
        req.device.id = f"device-{page}"
        await reader_activity.record_attempt("one", 123, "hash", req, "synced", position=req.position)
    assert len(await reader_activity.devices("one", 123)) == 32
    saved = await reader_activity.history("one", 123, "hash")
    assert [entry["position"]["page"] for entry in saved] == list(range(34, 9, -1))
    assert not await reader_activity.history("two", 123, "hash")
    assert not await reader_activity.history("one", 123, "other")


async def test_readest_history_uses_converted_xpointer(monkeypatch: pytest.MonkeyPatch) -> None:
    req = V2ProgressRequest.model_validate({
        "operationId": str(uuid4()), "source": "readest", "fraction": 0.4,
        "position": {"format": "EPUB", "cfi": "epubcfi(/6/2!)"}, "updatedAt": "2026-12-01T12:15:20Z",
    })
    monkeypatch.setattr(v2.prose_converter, "convert", AsyncMock(return_value="/body/DocFragment[3]"))
    monkeypatch.setattr(v2._progress_service, "update_progress", AsyncMock(return_value={"projection": "official-book-api"}))
    await v2.put_v2_progress("novel", req, ClientCredentials(bearer_token=VerifiedBearer("token", 314)))
    saved = await reader_activity.history(v2.server_key(), 314, "novel")
    assert saved[0]["position"]["xpointer"] == "/body/DocFragment[3]"
