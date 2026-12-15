"""Account-scoped background login, snapshot refresh and durable upload delivery."""

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from fastapi import HTTPException

from grimmlink_adapter.models.grimmlink import (
    GrimmlinkMetadataSyncRequest,
    GrimmlinkMetadataSyncResults,
)
from grimmlink_adapter.models.v2 import V2ProgressRequest
from grimmlink_adapter.official.auth import parse_jwt_expiry
from grimmlink_adapter.official.exceptions import OfficialClientError
from grimmlink_adapter.security.auth_extractor import ClientCredentials
from grimmlink_adapter.security.metadata_vault import metadata_cipher
from grimmlink_adapter.services.metadata_automation import MetadataBlocked, metadata_automation
from grimmlink_adapter.services.request_auth import VerifiedBearer
from grimmlink_adapter.state.database import get_connection
from grimmlink_adapter.state.devices import server
from grimmlink_adapter.state.metadata_automation import MetadataAutomationStore as Store

log = logging.getLogger(__name__)
_status: dict[tuple[str, int], tuple[str, int]] = {}
_access: dict[tuple[str, int], tuple[str, float]] = {}
_locks: dict[tuple[str, int], asyncio.Lock] = {}


def health(owner: int) -> dict[str, Any]:
    state, checked = _status.get((server(), owner), ("unknown", 0))
    return {"state": state if time.time() - checked < 150 else "unknown", "checkedAt": checked}


async def credentials(owner: int) -> ClientCredentials:
    key = (server(), owner)
    async with _locks.setdefault(key, asyncio.Lock()):
        token, until = _access.get(key, ("", 0))
        if until <= time.time():
            try:
                token = await metadata_automation.bearer(owner)
            except MetadataBlocked as exc:
                _status[key] = ("reconnect", int(time.time()))
                raise HTTPException(503, "Reconnect the background account.") from exc
            except Exception as exc:
                _status[key] = ("offline", int(time.time()))
                raise HTTPException(503, "Grimmory unavailable.") from exc
            expiry = parse_jwt_expiry(token)
            _access[key] = token, min(time.time() + 55, expiry - 60 if expiry else time.time() + 55)
            _status[key] = ("online", int(time.time()))
        return ClientCredentials(
            username=f"reader-{owner}", bearer_token=VerifiedBearer(token, owner), paired=True
        )


async def check_accounts() -> None:
    rows = await Store.query(
        "SELECT DISTINCT owner FROM paired_readers WHERE server=?", (server(),)
    )
    for row in rows:
        try:
            await credentials(row["owner"])
        except HTTPException:
            continue


async def refresh() -> None:
    from fastapi import Response

    from grimmlink_adapter.api.v2 import _shelf_service, continue_reading

    now = int(time.time())
    rows = await Store.query(
        """SELECT owner,kind,shelf FROM reader_cache c WHERE server=? AND requested>? AND checked<=?
        AND EXISTS(SELECT 1 FROM paired_readers d WHERE c.server=d.server AND c.owner=d.owner)
        ORDER BY checked LIMIT 1""",
        (server(), now - 86400 * 7, now - 90),
    )
    if not rows:
        return
    row = rows[0]
    owner, kind, shelf = row["owner"], row["kind"], row["shelf"]
    key = (server(), owner, kind, shelf)
    where = " WHERE server=? AND owner=? AND kind=? AND shelf=?"
    await Store.execute("UPDATE reader_cache SET checked=?" + where, (now, *key))
    try:
        creds = await credentials(owner)
        data: Any
        revision = None
        if kind == "continue":
            data = await continue_reading(Response(), 20, creds)
        elif not shelf:
            data = [
                s.model_dump(mode="json") for s in await _shelf_service.list_shelves(kind, creds)
            ]
        else:
            changes: dict[str, object] = {}
            _, total, items = await _shelf_service.snapshot_page(
                shelf, creds, "start", 0, 50000, kind=kind, changes=changes
            )
            if total != len(items):
                raise HTTPException(502, "Incomplete shelf.")
            data = [b.model_dump(mode="json", exclude_none=True) for b in items]
            revision = changes.get("revision")
    except HTTPException as exc:
        if exc.status_code in (401, 403):
            _access.pop((server(), owner), None)
        if exc.status_code in (401, 403, 404) or kind == "magic":
            await Store.execute(
                "UPDATE reader_cache SET payload=NULL,saved=0,revision=NULL,book_count=NULL"
                + where,
                key,
            )
        return
    await Store.execute(
        "UPDATE reader_cache SET payload=?,saved=?,revision=?,book_count=?" + where,
        (
            metadata_cipher().encrypt(json.dumps(data).encode()),
            int(time.time()),
            revision,
            len(data),
            *key,
        ),
    )


async def deliver(row: dict[str, Any]) -> dict[str, Any]:
    from grimmlink_adapter.api.metadata import sync_metadata_batch
    from grimmlink_adapter.api.v2 import put_v2_progress

    creds = await credentials(row["owner"])
    raw = metadata_cipher().decrypt(row["payload"])
    if row["kind"] == "progress":
        request = V2ProgressRequest.model_validate_json(raw)
        result: dict[str, Any] = await put_v2_progress(row["target"], request, creds)
        if not (
            result.get("conflictDetected")
            or result.get("status") == "conflict"
            or any(
                (result.get(field) or {}).get("status") == "synced"
                for field in ("nativeSync", "readestProjection")
            )
        ):
            raise HTTPException(502, "Progress was not confirmed.")
        return result
    changes = GrimmlinkMetadataSyncRequest.model_validate_json(raw)
    batch = await sync_metadata_batch(changes, creds)
    if not batch.ok or batch.failureCount or not batch.push or not batch.push.ok:
        raise HTTPException(502, "Incomplete metadata batch.")
    items = batch.push.results
    if isinstance(items, GrimmlinkMetadataSyncResults):
        items = ([items.rating] if items.rating else []) + items.annotations + items.bookmarks
    expected = int(changes.rating is not None) + len(changes.bookmarks) + len(changes.annotations)
    if (
        not items
        or len(items) != expected
        or any(
            item.status.lower() not in {"success", "synced", "duplicate", "created", "updated"}
            for item in items
        )
    ):
        raise HTTPException(502, "Metadata items were not confirmed.")
    return batch.model_dump(mode="json")


async def replay() -> None:
    # Short SQLite claim. Never hold the transaction over network I/O.
    now = int(time.time())
    async with get_connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        rows = list(
            await db.execute_fetchall(
                """SELECT u.*,d.owner FROM reader_uploads u JOIN paired_readers d ON d.id=u.device
            WHERE d.server=? AND u.state='pending' AND u.due<=?
            AND NOT EXISTS(SELECT 1 FROM reader_uploads p WHERE p.device=u.device AND p.kind=u.kind
                AND p.target=u.target AND p.seq<u.seq AND p.state='pending')
            ORDER BY u.due,u.seq LIMIT 1""",
                (server(), now),
            )
        )
        if not rows:
            return
        job = dict(rows[0])
        await db.execute("UPDATE reader_uploads SET due=? WHERE seq=?", (now + 180, job["seq"]))
        await db.commit()
    error = None
    output = None
    state = "pending"
    try:
        async with asyncio.timeout(150):
            result = await deliver(job)
        state = (
            "conflict"
            if result.get("conflictDetected") or result.get("status") == "conflict"
            else "done"
        )
        output = metadata_cipher().encrypt(json.dumps(result, default=str).encode())
    except (HTTPException, OfficialClientError) as exc:
        error = exc.status_code or 502
        if error in (401, 403):
            _access.pop((server(), job["owner"]), None)
        if error in (400, 404, 409, 413, 422):
            state = "failed"
        detail = getattr(exc, "detail", None) or type(exc).__name__
        log.warning(
            "Reader upload failed kind=%s status=%s detail=%s",
            job["kind"], error, str(detail).replace("\n", " ")[:240],
        )
    except Exception as exc:
        log.warning("Reader upload deferred (%s)", type(exc).__name__)
        error = 503
    due = int(time.time()) + min(300, 5 * 2 ** min(6, job["attempts"]))
    await Store.execute(
        """UPDATE reader_uploads SET state=?,attempts=attempts+1,due=?,result=?,error=?,
        payload=CASE WHEN ?='done' THEN NULL ELSE payload END WHERE seq=? AND state='pending'""",
        (state, due, output, error, state, job["seq"]),
    )
    if state == "done":
        await Store.execute(
            "UPDATE reader_cache SET checked=0 WHERE server=? AND owner=? AND kind='continue'",
            (server(), job["owner"]),
        )


async def prune() -> None:
    now = int(time.time())
    await Store.execute(
        "DELETE FROM reader_uploads WHERE state='done' AND due<?", (now - 30 * 86400,)
    )
    await Store.execute("DELETE FROM reader_cache WHERE requested<?", (now - 7 * 86400,))
    await Store.execute("DELETE FROM reader_pairing WHERE expires<?", (now,))


async def loop(work: Callable[[], Awaitable[None]], delay: float) -> None:
    while True:
        try:
            await work()
        except Exception as exc:
            log.warning("Reader %s deferred (%s)", work.__name__, type(exc).__name__)
        await asyncio.sleep(delay)


@asynccontextmanager
async def workers() -> AsyncIterator[None]:
    tasks = [
        asyncio.create_task(loop(fn, delay))
        for fn, delay in ((check_accounts, 30), (refresh, 2), (replay, 2), (prune, 3600))
    ]
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        _access.clear()
        _status.clear()
        _locks.clear()
