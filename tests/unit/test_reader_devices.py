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
from grimmlink_adapter.state.database import get_connection, get_db_path, set_db_path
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
    assert (await client.post(ISSUE, headers=await admin(8))).status_code == 409
    await Store.execute(
        "INSERT INTO metadata_accounts(server,user_id,encrypted_credentials) VALUES(?,8,'fake')",
        (devices.server(),),
    )
    assert (await client.post(ISSUE, headers=await admin(interactive=False))).status_code == 403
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


async def test_single_linked_account_can_manage_readers_from_auto_session(test_client: AsyncClient):
    auto = await admin(interactive=False)
    listing = await test_client.get(BASE + "/local/readers", headers=auto)
    assert listing.status_code == 200 and listing.json()["confirmLogin"] is False
    issue = await test_client.post(ISSUE, headers=auto)
    assert issue.status_code == 200
    claim = await test_client.post(PAIR, json={"name": "Test", "code": issue.json()["code"]})
    assert claim.status_code == 200
    device_id = claim.json()["deviceId"]
    assert (await test_client.delete(BASE + "/local/readers/" + device_id, headers=auto)).status_code == 200
    assert (await test_client.post(ISSUE, headers=await admin(8, interactive=False))).status_code == 403


async def test_auto_session_requires_correct_account_proof_for_management(
    test_client: AsyncClient, monkeypatch
):
    await Store.execute(
        "INSERT INTO metadata_accounts(server,user_id,encrypted_credentials) VALUES(?,8,'fake')",
        (devices.server(),),
    )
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


async def test_fresh_cache_reads_while_metadata_transaction_is_open(test_client: AsyncClient, monkeypatch):
    headers = await paired(test_client)
    url = BASE + "/device/cache/continue/0"
    monkeypatch.setattr(v2, "continue_reading", AsyncMock(return_value={"items": [{"id": 45}]}))
    assert (await test_client.get(url, headers=headers)).status_code == 404
    await worker.refresh()
    async with get_connection() as writer:
        await writer.execute("BEGIN IMMEDIATE")
        await writer.execute("UPDATE metadata_accounts SET blocked_reason='uncommitted'")
        pending = asyncio.create_task(test_client.get(url, headers=headers))
        try:
            done, _ = await asyncio.wait([pending], timeout=1.5)
        finally:
            await writer.rollback()
            response = await pending
    assert pending in done, "a warm cache read waited for the database writer"
    assert response.json()["items"] == [{"id": 45}]


async def test_busy_writer_does_not_delay_connect_or_duplicate_receipts(test_client: AsyncClient):
    headers = await paired(test_client)
    url = BASE + "/device/uploads/metadata"
    data = {"bookId": 12, "rating": {"value": 4}}
    receipt = (await test_client.post(url, json=data, headers=headers)).json()
    await Store.execute("UPDATE paired_readers SET last_seen=0")
    async with get_connection() as writer:
        await writer.execute("BEGIN IMMEDIATE")
        tasks = [
            asyncio.create_task(test_client.get(CONNECT, headers=headers)),
            asyncio.create_task(test_client.post(url, json=data, headers=headers)),
        ]
        try:
            _, waiting = await asyncio.wait(tasks, timeout=1.5)
        finally:
            await writer.rollback()
            connection, duplicate = await asyncio.gather(*tasks)
    assert not waiting
    assert connection.json()["connected"] and duplicate.json() == receipt
    assert (await test_client.get(CONNECT, headers=headers)).status_code == 200
    assert (await Store.query("SELECT last_seen FROM paired_readers"))[0]["last_seen"] > 0


async def test_parallel_new_watches_keep_per_owner_limit(test_client: AsyncClient):
    headers = await paired(test_client)
    async with get_connection() as db:
        await db.executemany(
            "INSERT INTO reader_cache(server,owner,kind,shelf,requested) VALUES(?,7,'regular',?,1)",
            [(devices.server(), i) for i in range(1, 128)],
        )
        await db.commit()
    responses = await asyncio.gather(*(
        test_client.get(BASE + f"/device/cache/regular/{shelf}", headers=headers)
        for shelf in (128, 129, 130)
    ))
    assert sorted(r.status_code for r in responses) == [404, 429, 429]
    assert len(await Store.query("SELECT shelf FROM reader_cache")) == 128


async def test_parallel_retries_share_one_durable_receipt(test_client: AsyncClient):
    headers = await paired(test_client)
    url = BASE + "/device/uploads/metadata"
    data = {"bookId": 12, "rating": {"value": 4}}
    responses = await asyncio.gather(*(
        test_client.post(url, json=data, headers=headers) for _ in range(6)
    ))
    assert all(r.status_code == 202 for r in responses)
    assert len({r.json()["receipt"] for r in responses}) == 1
    assert len(await Store.query("SELECT seq FROM reader_uploads")) == 1
    await Store.execute("UPDATE reader_uploads SET state='done',payload=NULL,result=NULL")
    path = BASE + "/device/receipts/" + responses[0].json()["receipt"]
    assert (await test_client.post(url, json=data, headers=headers)).status_code == 409
    assert (await test_client.get(path, headers=headers)).status_code == 409


async def test_last_queue_slot_is_atomic_and_retries_still_work_when_full(test_client: AsyncClient):
    headers = await paired(test_client)
    device = (await test_client.get(CONNECT, headers=headers)).json()["deviceId"]
    async with get_connection() as db:
        await db.executemany(
            """INSERT INTO reader_uploads(device,op,kind,target,due,created)
               VALUES(?,?,'metadata','1',0,0)""",
            [(device, f"prior-{i}") for i in range(999)],
        )
        await db.commit()
    url = BASE + "/device/uploads/metadata"
    changes = [{"bookId": i, "rating": {"value": 4}} for i in (2, 3, 4)]
    responses = await asyncio.gather(*(
        test_client.post(url, json=change, headers=headers) for change in changes
    ))
    assert sorted(r.status_code for r in responses) == [202, 429, 429]
    accepted = next(i for i, r in enumerate(responses) if r.status_code == 202)
    retry = await test_client.post(url, json=changes[accepted], headers=headers)
    assert retry.status_code == 202 and retry.json() == responses[accepted].json()
    assert (await test_client.get(CONNECT, headers=headers)).json()["uploads"]["pending"] == 1000


async def test_unavailable_receipt_key_keeps_retry_payload(test_client: AsyncClient, monkeypatch):
    headers = await paired(test_client)
    queued = await test_client.post(
        BASE + "/device/uploads/metadata", headers=headers,
        json={"bookId": 42, "rating": {"value": 4}},
    )
    path = BASE + "/device/receipts/" + queued.json()["receipt"]
    monkeypatch.setattr(worker, "deliver", AsyncMock(return_value={"ok": True}))
    with monkeypatch.context() as patch:
        patch.setattr(worker, "metadata_cipher", MagicMock(side_effect=OSError("key unavailable")))
        await worker.replay()
    row = (await Store.query("SELECT * FROM reader_uploads"))[0]
    assert row["state"] == "pending" and row["payload"] and row["result"] is None
    assert (await test_client.get(path, headers=headers)).status_code == 202
    await Store.execute("UPDATE reader_uploads SET due=0")
    await worker.replay()
    assert (await test_client.get(path, headers=headers)).json() == {"ok": True}


async def test_reader_stays_responsive_during_slow_delivery(test_client: AsyncClient, monkeypatch):
    headers = await paired(test_client)
    started, release = asyncio.Event(), asyncio.Event()
    sent = []

    async def deliver(row):
        sent.append(row["target"])
        started.set()
        await release.wait()
        return {"ok": True}

    monkeypatch.setattr(worker, "deliver", deliver)
    url = BASE + "/device/uploads/metadata"

    async def post(book_id):
        response = await test_client.post(
            url, headers=headers, json={"bookId": book_id, "rating": {"value": 3}}
        )
        assert response.status_code == 202
        return BASE + "/device/receipts/" + response.json()["receipt"]

    async with worker.workers():
        first = await post(1)
        try:
            async with asyncio.timeout(4):
                await started.wait()
                assert (await test_client.get(first, headers=headers)).status_code == 202
                assert await post(1) == first
                second = await post(2)
                assert (await test_client.get(CONNECT, headers=headers)).json()["uploads"]["pending"] == 2
        finally:
            release.set()
        async with asyncio.timeout(4):
            while (await test_client.get(second, headers=headers)).status_code == 202:
                await asyncio.sleep(0.02)
        for path in (first, second):
            assert (await test_client.get(path, headers=headers)).json() == {"ok": True}
    assert sent == ["1", "2"]


async def test_upload_wakeup_drains_bounded_bursts_in_order(test_client: AsyncClient, monkeypatch):
    headers = await paired(test_client)
    signal = asyncio.Event()
    monkeypatch.setattr(worker, "_uploads_ready", signal)
    for n in range(6):
        response = await test_client.post(
            BASE + "/device/uploads/metadata", headers=headers,
            json={"bookId": 24, "localRowId": n, "rating": {"value": n + 1}},
        )
        assert response.status_code == 202
    assert signal.is_set()
    sent = []

    async def send(row):
        sent.append(row["seq"])
        return {"ok": True}

    monkeypatch.setattr(worker, "deliver", send)
    assert await worker.replay_burst(4) == 4
    assert len(await Store.query("SELECT seq FROM reader_uploads WHERE state='pending'")) == 2
    assert await worker.replay_burst(4) == 2
    assert sent == sorted(set(sent)) and len(sent) == 6
    assert await worker.replay_burst(4) == 0


async def test_retry_preserves_order_but_does_not_block_another_book(test_client: AsyncClient, monkeypatch):
    headers = await paired(test_client)
    for n, book in enumerate((1, 1, 2)):
        await test_client.post(
            BASE + "/device/uploads/metadata", headers=headers,
            json={"bookId": book, "localRowId": n, "rating": {"value": 5}},
        )
    send = AsyncMock(side_effect=[HTTPException(503), {"ok": True}])
    monkeypatch.setattr(worker, "deliver", send)
    assert await worker.replay_burst(4) == 2
    assert [call.args[0]["target"] for call in send.await_args_list] == ["1", "2"]
    assert len(await Store.query("SELECT seq FROM reader_uploads WHERE state='pending'")) == 2


async def test_idle_shelf_refresh_backs_off_until_reader_returns(test_client: AsyncClient, monkeypatch):
    import time

    headers = await paired(test_client)
    fetch = AsyncMock(return_value={"items": [{"id": 12}]})
    monkeypatch.setattr(v2, "continue_reading", fetch)
    url = BASE + "/device/cache/continue/0"
    assert (await test_client.get(url, headers=headers)).status_code == 404
    await worker.refresh()
    now = int(time.time())
    await Store.execute("UPDATE reader_cache SET requested=?,checked=?", (now - 3600, now - 180))
    await worker.refresh()
    assert fetch.await_count == 1
    assert (await test_client.get(url, headers=headers)).json()["items"] == [{"id": 12}]
    await worker.refresh()
    assert fetch.await_count == 2


async def test_unchanged_shelf_skips_decrypt_and_page_does_not_rehash(test_client: AsyncClient, monkeypatch):
    headers = await paired(test_client)
    upstream = AsyncMock()
    upstream.get_regular_shelves.return_value = [{"id": 5, "name": "Demo"}]
    upstream.get_shelf_books.return_value = [
        {"id": i, "title": f"Item {i}", "primaryFile": {"id": i}} for i in range(1, 106)
    ]
    monkeypatch.setattr(v2, "_shelf_service", ShelfService(upstream))
    url = BASE + "/device/cache/regular/5"
    assert (await test_client.get(url, headers=headers)).status_code == 404
    await worker.refresh()
    first = (await test_client.get(url, headers=headers)).json()
    assert len(first["items"]) == 100
    before = await Store.query("SELECT sequence FROM shelf_revisions")
    assert len(before) == 1
    await Store.execute("UPDATE reader_cache SET checked=0")
    await worker.refresh()
    assert await Store.query("SELECT sequence FROM shelf_revisions") == before
    params = {"snapshot": first["snapshotId"], "offset": 100}
    with monkeypatch.context() as scoped:
        scoped.setattr(readers, "compare_shelf", AsyncMock(side_effect=AssertionError("rehash")))
        second = await test_client.get(url, params=params, headers=headers)
        assert len(second.json()["items"]) == 5
        params["snapshot"] = "0" * 32
        assert (await test_client.get(url, params=params, headers=headers)).status_code == 410
        scoped.setattr(readers, "metadata_cipher", MagicMock(side_effect=AssertionError("decrypt")))
        response = await test_client.get(url, params={"since": first["revision"]}, headers=headers)
        data = response.json()
        assert data["mode"] == "delta" and data["total"] == 105
        assert data["added"] == data["updated"] == data["removed"] == []
        assert data["base"] == data["revision"] == first["revision"]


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


async def test_paired_metadata_round_trip(test_client: AsyncClient, monkeypatch: pytest.MonkeyPatch):
    """Exercise receipt persistence, worker, outbox and pull with the official create DTO."""
    headers = await paired(test_client)
    official = metadata._metadata_service.official_client
    bookmarks = {}
    ratings = {}

    async def create(payload, bearer):
        key = len(bookmarks) + 1
        # Grimmory accepts title and location on create, notes and color on update.
        bookmarks[key] = {"id": key, "title": payload["title"], "pageNumber": payload["pageNumber"]}
        return bookmarks[key].copy()

    async def update(key, payload, bearer):
        bookmarks[key].update(payload)
        return bookmarks[key].copy()

    async def rate(book, rating, bearer):
        ratings[book] = rating
        return {}

    async def read_rating(book, bearer):
        return ratings.get(book)

    async def read_bookmarks(book, bearer):
        return list(bookmarks.values())

    for name, fn in {
        "create_bookmark": create, "update_bookmark": update,
        "get_bookmarks_for_book": read_bookmarks, "get_personal_rating": read_rating,
        "update_personal_rating": rate,
    }.items():
        monkeypatch.setattr(official, name, fn)
    payload = {
        "bookId": 12, "deviceId": "reader-a", "fileFormat": "PDF",
        "rating": {"dedupeKey": "rating-7", "value": 7, "scale": 10},
        "bookmarks": [{"dedupeKey": "b", "page": 3, "title": "chapter", "notes": "bookmark note"}],
        "annotations": [{
            "dedupeKey": "a", "page": 5, "text": "quote " * 60, "note": "first", "color": "yellow",
            "location": {"pos0": "glpdf1:5;1;2;;", "pos1": "glpdf1:5;3;4;;;1,2,3,4"},
        }],
    }
    for seq, note in enumerate(("first", "edit", "first"), start=1):
        payload["annotations"][0]["note"] = note
        payload["localRowId"] = seq
        result = await test_client.post(BASE + "/device/uploads/metadata", headers=headers, json=payload)
        assert result.status_code == 202
        await worker.replay()
        receipt = BASE + "/device/receipts/" + result.json()["receipt"]
        result = await test_client.get(receipt, headers=headers)
        assert result.status_code == 200, result.text
        assert result.json()["pull"]["items"] == []
        assert ratings == {12: 7}
        assert len(bookmarks) == 2
        assert bookmarks[1]["notes"] == "bookmark note"
        assert bookmarks[2]["notes"] == note
        assert bookmarks[2]["color"] == "#FFFF00"
        assert len(bookmarks[2]["title"]) == 255
        pull = await test_client.get(
            BASE + "/syncs/metadata", headers=headers, params={"bookId": 12, "deviceId": "reader-b"}
        )
        items = {item["type"]: item["payload"] for item in pull.json()["items"]}
        assert items["annotation"]["text"] == "quote " * 60
        assert items["annotation"]["color"] == "yellow"
        assert items["annotation"]["note"] == note
        assert items["bookmark"]["notes"] == "bookmark note"
        assert items["rating"]["value"] == 7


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


async def test_retry_exact_failed_receipt_after_restart(test_client: AsyncClient, monkeypatch):
    headers = await paired(test_client)
    url = BASE + "/device/uploads/metadata"
    body = {"bookId": 77, "rating": {"value": 4}}
    queued = await test_client.post(url, headers=headers, json=body)
    path = BASE + "/device/receipts/" + queued.json()["receipt"]
    send = AsyncMock(side_effect=[HTTPException(404), {"ok": True}])
    monkeypatch.setattr(worker, "deliver", send)
    assert await worker.replay()
    # Reopen persisted state without the in-memory worker or a second upload.
    await apply_migrations()
    failed = await test_client.get(path, headers=headers)
    assert failed.status_code == 409 and failed.json()["error"] == 404
    other = await paired(test_client)
    issues = BASE + "/device/uploads/issues"
    assert (await test_client.get(issues, headers=other)).json()["items"] == []
    item, = (await test_client.get(issues, headers=headers)).json()["items"]
    assert item["receipt"] == queued.json()["receipt"]
    assert item["state"] == "failed" and "payload" not in item
    assert not (await test_client.get(issues, headers=headers, params={"after": item["seq"]})).json()["items"]
    assert (await test_client.post(path + "/retry", headers=other)).status_code == 404
    assert (await test_client.post(path + "/resolve", headers=headers)).status_code == 409
    retry = await asyncio.gather(*(
        test_client.post(path + "/retry", headers=headers) for _ in range(3)
    ))
    assert all(r.status_code == 202 and r.json() == queued.json() for r in retry)
    assert await worker.replay()
    assert not await worker.replay()
    assert (await test_client.get(path, headers=headers)).json() == {"ok": True}
    assert (await test_client.post(path + "/retry", headers=headers)).status_code == 409
    assert send.await_count == 2
    assert send.await_args_list[0].args[0]["payload"] == send.await_args_list[1].args[0]["payload"]


async def test_review_is_device_scoped_and_pruning_preserves_unresolved(test_client: AsyncClient):
    headers = await paired(test_client)
    url = BASE + "/device/uploads/metadata"
    async def upload(i):
        r = await test_client.post(url, headers=headers, json={"bookId": 7, "rating": {"value": i}})
        return r.json()["receipt"]

    failed, conflict, newer = [await upload(i) for i in range(1, 4)]
    await Store.execute("UPDATE reader_uploads SET state='failed',error=422 WHERE op=?", (failed,))
    await Store.execute(
        "UPDATE reader_uploads SET state='conflict',kind='progress',result=? WHERE op=?",
        (worker._encode_receipt({"conflictDetected": True}), conflict),
    )
    prefix = BASE + "/device/receipts/"
    assert (await test_client.post(prefix + failed + "/retry", headers=headers)).status_code == 409
    assert (await test_client.post(prefix + conflict + "/retry", headers=headers)).status_code == 409
    issue = await test_client.get(prefix + conflict, headers=headers)
    assert issue.json()["receipt"] == conflict
    resolve = prefix + conflict + "/resolve"
    assert (await test_client.post(resolve, headers=await paired(test_client))).status_code == 404
    for _ in range(2):
        assert (await test_client.post(resolve, headers=headers)).json()["status"] == "resolved"
    counts = (await test_client.get(CONNECT, headers=headers)).json()["uploads"]
    assert not counts.get("conflict") and counts["failed"] == counts["pending"] == 1
    assert (await Store.query("SELECT payload FROM reader_uploads WHERE op=?", (conflict,)))[0]["payload"] is None
    await worker.prune()
    assert (await test_client.get(prefix + conflict, headers=headers)).status_code == 409
    await Store.execute("UPDATE reader_uploads SET due=0")
    await worker.prune()
    assert {r["op"] for r in await Store.query("SELECT op FROM reader_uploads")} == {failed, newer}


async def test_cleanup_keeps_retry_guard_and_allows_active_readers(test_client: AsyncClient):
    headers = await paired(test_client)
    url = BASE + "/device/uploads/metadata"
    a, b = [
        (await test_client.post(url, headers=headers, json={"bookId": 19, "rating": {"value": n}}))
        .json()["receipt"] for n in (3, 4)
    ]
    await Store.execute("UPDATE reader_uploads SET state='failed',error=422,due=0 WHERE op=?", (a,))
    async with get_connection() as db:
        await db.execute("BEGIN")
        await db.execute_fetchall("SELECT * FROM reader_uploads")
        await Store.execute("UPDATE reader_uploads SET state='done',payload=NULL,due=0 WHERE op=?", (b,))
        await asyncio.wait_for(worker.prune(), 2)
        assert (await test_client.post(BASE + "/device/receipts/" + a + "/retry", headers=headers)).status_code == 409
        await db.rollback()
        async with db.execute("PRAGMA quick_check") as cursor:
            assert (await cursor.fetchone())[0] == "ok"
    assert (await Store.query("SELECT payload FROM reader_uploads WHERE op=?", (a,)))[0]["payload"]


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
