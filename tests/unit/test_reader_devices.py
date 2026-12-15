import asyncio
import hashlib
import hmac
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from httpx import AsyncClient

from grimmlink_adapter.api import metadata, reader_sync, readers, v2
from grimmlink_adapter.models.grimmlink import GrimmlinkMetadataBatchResponse
from grimmlink_adapter.security.masking import mask_secret
from grimmlink_adapter.services import reader_worker as worker
from grimmlink_adapter.services.metadata_automation import metadata_automation
from grimmlink_adapter.services.shelf_service import ShelfService
from grimmlink_adapter.state import devices
from grimmlink_adapter.state.adapter_sessions import AdapterSessionStore
from grimmlink_adapter.state.database import get_db_path, set_db_path
from grimmlink_adapter.state.metadata_automation import MetadataAutomationStore as Store
from grimmlink_adapter.state.migrations import apply_migrations

BASE = "/api/grimmlink/v2"
PAIR = BASE + "/device/pair"
ISSUE = BASE + "/local/readers/pair"
CONNECT = BASE + "/device/connect"


def auth(token: str) -> dict[str, str]:
    return {"Authorization": "Bearer " + token}


@pytest_asyncio.fixture(autouse=True)
async def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    old = get_db_path()
    set_db_path(tmp_path / "test-reader.db")
    await apply_migrations()
    monkeypatch.setattr(worker, "_access", {})
    monkeypatch.setattr(worker, "_status", {})
    monkeypatch.setattr(metadata_automation, "bearer", AsyncMock(return_value="jwt"))
    await Store.execute(
        "INSERT INTO metadata_accounts(server,user_id,encrypted_credentials) VALUES(?,7,'fake')",
        (devices.server(),),
    )
    try:
        yield
    finally:
        set_db_path(old)


async def admin(owner: int = 7, interactive: bool = True) -> dict[str, str]:
    token, _ = await AdapterSessionStore.create_official(
        "reader", owner, "token", "refresh", scope="metadata_ui", interactive=interactive
    )
    return auth(token)


async def paired(client: AsyncClient) -> dict[str, str]:
    code = (await client.post(ISSUE, headers=await admin())).json()["code"]
    result = await client.post(PAIR, json={"name": "iReader", "code": code})
    assert result.status_code == 200
    return auth(result.json()["deviceToken"])


async def test_connect_never_contacts_grimmory_and_survives_restart(
    test_client: AsyncClient, monkeypatch
):
    client = test_client
    assert (await client.post(ISSUE, headers=await admin(interactive=False))).status_code == 403
    assert (await client.post(ISSUE, headers=await admin(8))).status_code == 409
    headers = await paired(client)
    monkeypatch.setattr(AdapterSessionStore, "_sessions", {})
    upstream = AsyncMock(side_effect=TimeoutError)
    monkeypatch.setattr(metadata_automation, "bearer", upstream)
    r = await client.get(CONNECT, headers=headers)
    assert r.status_code == 200 and r.json()["features"]["readerQueueV1"]
    assert r.headers["cache-control"] == "no-store"
    upstream.assert_not_awaited()
    await worker.check_accounts()
    assert (await client.get(CONNECT, headers=headers)).json()["upstream"]["state"] == "offline"
    assert upstream.await_count == 1
    assert (await client.get(BASE + "/local/readers", headers=headers)).status_code == 401
    assert (await client.get(BASE + "/local/devices", headers=headers)).status_code in (401, 403)
    assert (await client.get(BASE + "/books/6/metadata", headers=headers)).status_code in (403, 405)
    assert mask_secret(headers["Authorization"][7:]) == "[REDACTED]"
    db = await Store.query("SELECT * FROM paired_readers")
    assert headers["Authorization"][7:] not in str(db)
    path = BASE + "/local/readers/" + r.json()["deviceId"]
    assert (await client.delete(path, headers=await admin(interactive=False))).status_code == 403
    await client.delete(path, headers=await admin(8))
    assert (await client.get(CONNECT, headers=headers)).status_code == 200
    await client.delete(path, headers=await admin())
    assert (await client.get(CONNECT, headers=headers)).status_code == 401


async def test_auto_session_requires_correct_account_proof_for_management(
    test_client: AsyncClient, monkeypatch
):
    auto = await admin(interactive=False)
    device = await paired(test_client)
    device_id = (await test_client.get(CONNECT, headers=device)).json()["deviceId"]
    url = BASE + "/local/readers/" + device_id
    client = MagicMock()
    official = client.return_value.__aenter__.return_value
    official.login = AsyncMock()
    official.get_current_user = AsyncMock(side_effect=[{"id": 8}, {"id": 7}, {"id": 8}, {"id": 7}])
    monkeypatch.setattr(readers, "OfficialGrimmoryClient", client)
    proof = {"username": "example", "password": "test"}
    assert (await test_client.post(ISSUE, headers=auto, json=proof)).status_code == 403
    assert (await test_client.post(ISSUE, headers=auto, json=proof)).status_code == 200
    assert (await test_client.request("DELETE", url, headers=auto, json=proof)).status_code == 403
    assert (await test_client.get(CONNECT, headers=device)).status_code == 200
    assert (await test_client.request("DELETE", url, headers=auto, json=proof)).status_code == 200
    assert (await test_client.get(CONNECT, headers=device)).status_code == 401


async def test_single_use_expiry_and_guess_limit(test_client: AsyncClient):
    client = test_client
    code = (await devices.issue(7))["code"]
    body = {"code": code, "name": "reader"}
    results = await asyncio.gather(*(client.post(PAIR, json=body) for _ in range(2)))
    assert sorted(r.status_code for r in results) == [200, 401]
    body["code"] = (await devices.issue(7))["code"]
    await Store.execute("UPDATE reader_pairing SET expires=0")
    assert (await client.post(PAIR, json=body)).status_code == 401
    body["code"] = (await devices.issue(7))["code"]
    wrong = "111111" if body["code"] != "111111" else "222222"
    for _ in range(5):
        assert (await client.post(PAIR, json={"name": "bad", "code": wrong})).status_code == 401
    assert (await client.post(PAIR, json=body)).status_code == 401


async def test_cached_delta_and_legacy_reader_access(test_client: AsyncClient, monkeypatch):
    headers = await paired(test_client)
    upstream = AsyncMock()
    upstream.get_regular_shelves.return_value = [{"id": 9, "name": "Main"}]
    upstream.get_shelf_books.return_value = [{"id": 11, "title": "A", "primaryFile": {"id": 42}}]
    monkeypatch.setattr(v2, "_shelf_service", ShelfService(upstream))
    url = BASE + "/device/cache/regular/9"
    assert (await test_client.get(url, headers=headers)).status_code == 404
    await worker.refresh()
    first = (await test_client.get(url, headers=headers)).json()
    assert first["total"] == 1 and first["cachedAt"]
    inventory = [{"kind": "regular", "shelf": 9, "count": 1, "revision": first["revision"]}]
    index = BASE + "/device/inventory"
    assert (await test_client.post(index, json=inventory, headers=headers)).json()["unchanged"]
    assert (await test_client.post(index, json=inventory * 2, headers=headers)).status_code == 422
    assert (await test_client.get(BASE + "/local/readers", headers=await admin())).json()[
        "devices"
    ][0]["shelves"] == 1
    assert (await test_client.get(BASE + "/shelves", headers=headers)).status_code == 200
    upstream.get_shelf_books.return_value = [{"id": 11, "title": "B", "primaryFile": {"id": 42}}]
    await Store.execute("UPDATE reader_cache SET checked=0")
    await worker.refresh()
    delta = (
        await test_client.get(url, params={"since": first["revision"]}, headers=headers)
    ).json()
    assert not (await test_client.post(index, json=inventory, headers=headers)).json()["unchanged"]
    assert delta["mode"] == "delta" and delta["updated"][0]["title"] == "B"
    assert upstream.get_shelf_books.await_count == 2
    upstream.get_regular_shelves.return_value = []
    await Store.execute("UPDATE reader_cache SET checked=0")
    await worker.refresh()
    assert (await test_client.get(url, headers=headers)).status_code == 404


async def test_continue_reading_cache_and_blocked_account(test_client: AsyncClient, monkeypatch):
    headers = await paired(test_client)
    url = BASE + "/device/cache/continue/0"
    fetch = AsyncMock(return_value={"items": [{"id": 45}]})
    monkeypatch.setattr(v2, "continue_reading", fetch)
    assert (await test_client.get(url, headers=headers)).status_code == 404
    await worker.refresh()
    data = (await test_client.get(url, headers=headers)).json()
    assert data["items"] == [{"id": 45}] and data["cachedAt"]
    assert fetch.await_count == 1
    await Store.execute("UPDATE metadata_accounts SET blocked_reason='login'")
    assert (await test_client.get(url, headers=headers)).status_code == 503
    assert (await test_client.get(BASE + "/shelves", headers=headers)).status_code == 503
    assert (await test_client.get(CONNECT, headers=headers)).json()["upstream"][
        "state"
    ] == "reconnect"


async def test_encrypted_queue_receipts_worker_retries_and_revoke(
    test_client: AsyncClient, monkeypatch
):
    client = test_client
    headers = await paired(client)
    path = BASE + "/device/uploads/progress/abc"
    body = {
        "operationId": "5519ffdc-29ef-4f24-b990-5b01aaa94359",
        "source": "koreader",
        "fraction": 0.5,
        "updatedAt": "2026-12-01T00:00:00Z",
        "position": {"format": "PDF", "page": 42},
    }
    for _ in range(2):
        assert (await client.put(path, json=body, headers=headers)).status_code == 202
    rows = await Store.query("SELECT * FROM reader_uploads")
    assert len(rows) == 1 and b"operationId" not in rows[0]["payload"]
    send = AsyncMock(side_effect=[HTTPException(503), {"readestProjection": {"status": "synced"}}])
    monkeypatch.setattr(v2, "put_v2_progress", send)
    await worker.replay()
    assert (await client.get(CONNECT, headers=headers)).json()["uploads"]["pending"] == 1
    await Store.execute("UPDATE reader_uploads SET due=0")
    await worker.replay()
    assert (await client.put(path, json=body, headers=headers)).json()["readestProjection"][
        "status"
    ] == "synced"
    receipt = BASE + "/device/receipts/" + rows[0]["op"]
    assert (await client.get(receipt, headers=headers)).json()["readestProjection"][
        "status"
    ] == "synced"
    assert (await client.get(receipt, headers=await paired(client))).status_code == 404
    assert send.await_count == 2
    meta = BASE + "/device/uploads/metadata"
    for ts in ("one", "two"):
        result = await client.post(
            meta, headers=headers, json={"bookId": 5, "timestamp": ts, "rating": {"rating": 4}}
        )
        assert result.status_code == 202, result.text
    assert len(await Store.query("SELECT seq FROM reader_uploads WHERE state='pending'")) == 1
    send_batch = AsyncMock(
        side_effect=[
            GrimmlinkMetadataBatchResponse.model_validate(
                {"push": {"results": {"rating": {"status": status}}}}
            )
            for status in ("FAILED", "SUCCESS")
        ]
    )
    monkeypatch.setattr(metadata, "sync_metadata_batch", send_batch)
    await worker.replay()
    assert (await client.get(CONNECT, headers=headers)).json()["uploads"]["pending"] == 1
    await Store.execute("UPDATE reader_uploads SET due=0")
    await worker.replay()
    result = await client.post(meta, headers=headers, json={"bookId": 5, "rating": {"rating": 4}})
    assert result.json()["push"]["results"]["rating"]["status"] == "SUCCESS"
    assert send_batch.await_count == 2
    assert (
        await client.post(
            meta, headers=headers, json={"bookId": 5, "rating": {"rating": 4}, "localRowId": 7}
        )
    ).status_code == 202
    await client.delete(PAIR, headers=headers)
    assert not await Store.query("SELECT seq FROM reader_uploads")


async def test_unconfirmed_position_retries_and_conflict_needs_review(
    test_client: AsyncClient, monkeypatch
):
    headers = await paired(test_client)
    path = BASE + "/device/uploads/progress/pdf"
    body = {
        "operationId": "5519ffdc-29ef-4f24-b990-5b01aaa94359",
        "source": "koreader",
        "fraction": 0.5,
        "updatedAt": "2026-12-01T00:00:00Z",
        "position": {"format": "PDF", "page": 42},
    }
    assert (await test_client.put(path, json=body, headers=headers)).status_code == 202
    send = AsyncMock(
        side_effect=[{"readestProjection": {"status": "skipped"}}, {"conflictDetected": True}]
    )
    monkeypatch.setattr(v2, "put_v2_progress", send)
    await worker.replay()
    assert (await test_client.put(path, json=body, headers=headers)).status_code == 202
    await Store.execute("UPDATE reader_uploads SET due=0")
    await worker.replay()
    assert (await test_client.put(path, json=body, headers=headers)).json()["conflictDetected"]
    assert (await test_client.get(CONNECT, headers=headers)).json()["uploads"]["conflict"] == 1


async def test_signed_route_during_outage(test_client: AsyncClient, monkeypatch):
    headers = await paired(test_client)
    owner = (await test_client.get(CONNECT, headers=headers)).json()
    upstream = AsyncMock(side_effect=TimeoutError)
    monkeypatch.setattr(metadata_automation, "bearer", upstream)
    nonce = "e" * 32
    key = devices.digest(headers["Authorization"][7:]).encode()
    proof = hmac.digest(key, ("probe:" + nonce).encode(), "sha256").hex()
    path = BASE + "/device/route/" + owner["deviceId"]
    params = {"X-Reader-Nonce": nonce, "X-Reader-Proof": proof}
    result = await test_client.get(path, headers=params)
    assert result.status_code == 200
    msg = result.json()["message"]
    assert json.loads(msg)["features"]["routeProofV1"]
    assert (
        hmac.digest(key, ("reply:" + nonce + ":" + msg).encode(), "sha256").hex()
        == result.json()["signature"]
    )
    assert (
        await test_client.get(path, headers={**params, "X-Reader-Nonce": "b" * 32})
    ).status_code == 401
    await test_client.delete(PAIR, headers=headers)
    assert (await test_client.get(path, headers=params)).status_code == 401
    upstream.assert_not_awaited()


async def test_resume_stream_hash_includes_skipped_bytes(test_client: AsyncClient, monkeypatch):
    headers = await paired(test_client)
    path = BASE + "/device/download/32"

    async def stream():
        yield b"abc"
        yield b"def"

    async def fake(book_id, file_id, creds):
        assert book_id == 32 and file_id == 9 and creds.paired
        return StreamingResponse(stream(), headers={"Content-Length": "6"})

    monkeypatch.setattr(reader_sync, "get_primary_content", fake)
    assert (await test_client.get(path + "?fileId=9&hash=test", headers=headers)).status_code == 422
    assert (await test_client.get(path + "?fileId=9&offset=1")).status_code == 401
    for start in [0, 2, 4, 6, 7]:
        response = await test_client.get(path + f"?fileId=9&offset={start}", headers=headers)
        assert response.status_code == 200 and response.headers["x-grimmlink-offset"] == str(start)
        expected = b"abcdef"[start:] + b"GL4:" + hashlib.sha256(b"abcdef").hexdigest().encode()
        assert response.content == (expected if start <= 6 else b"")
    truncated = StreamingResponse(stream(), headers={"Content-Length": "99"})
    assert b"".join([b async for b in reader_sync.framed(truncated, 0)]) == b"abcdef"
