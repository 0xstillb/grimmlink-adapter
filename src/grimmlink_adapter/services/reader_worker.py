"""Account-scoped background login, snapshot refresh and durable upload delivery."""

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from typing import Any

from fastapi import HTTPException
from pydantic import TypeAdapter

from grimmlink_adapter.models.grimmlink import (
    GrimmlinkBookSummary,
    GrimmlinkMetadataSyncRequest,
    GrimmlinkMetadataSyncResults,
    GrimmlinkShelfSummary,
)
from grimmlink_adapter.models.v2 import V2ProgressRequest
from grimmlink_adapter.official.auth import parse_jwt_expiry
from grimmlink_adapter.official.exceptions import OfficialClientError
from grimmlink_adapter.performance import reader_transfer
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
_uploads_ready = asyncio.Event()
_refresh_ready = asyncio.Event()


def notify_upload() -> None:
    _uploads_ready.set()


def notify_refresh() -> None:
    _refresh_ready.set()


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


_book_list = TypeAdapter(list[GrimmlinkBookSummary])
_shelf_list = TypeAdapter(list[GrimmlinkShelfSummary])


def _encode_snapshot(items: list[Any] | dict[str, Any], is_book_list: bool) -> bytes:
    # Serialize directly to UTF-8 without duplicating every book as a Python dict.
    if isinstance(items, list):
        raw = _book_list.dump_json(items, exclude_none=True) if is_book_list else _shelf_list.dump_json(items)
    else:
        raw = json.dumps(items, ensure_ascii=False, separators=(",", ":")).encode()
    return metadata_cipher().encrypt(raw)


async def refresh() -> None:
    from fastapi import Response

    from grimmlink_adapter.api.v2 import _shelf_service, continue_reading

    now = int(time.time())
    rows = await Store.query(
        """SELECT owner,kind,shelf FROM reader_cache c WHERE server=? AND requested>?
        AND checked<=? AND (requested>=? OR checked<=?)
        AND EXISTS(SELECT 1 FROM paired_readers d WHERE c.server=d.server AND c.owner=d.owner)
        ORDER BY (requested>=?) DESC, checked LIMIT 1""",
        # Refresh actively used shelves every 90s. Idle shelves cool down to every
        # 15 minutes, then stop after a day until the reader requests them again.
        (server(), now - 86400, now - 90, now - 900, now - 900, now - 900),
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
            data = await _shelf_service.list_shelves(kind, creds)
        else:
            changes: dict[str, object] = {}
            _, total, items = await _shelf_service.snapshot_page(
                shelf, creds, "start", 0, 50000, kind=kind, changes=changes
            )
            if total != len(items):
                raise HTTPException(502, "Incomplete shelf.")
            data = items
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
            await asyncio.to_thread(_encode_snapshot, data, bool(shelf)),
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


def _encode_receipt(result: dict[str, Any]) -> bytes:
    return metadata_cipher().encrypt(json.dumps(result, default=str).encode())


async def replay() -> bool:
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
            return False
        job = dict(rows[0])
        await db.execute("UPDATE reader_uploads SET due=? WHERE seq=?", (now + 180, job["seq"]))
        await db.commit()
    error = None
    output = None
    state = "pending"
    try:
        async with asyncio.timeout(150):
            with reader_transfer(job["owner"]):
                result = await deliver(job)
        # A receipt must be recoverable before the durable request can be discarded.
        output = await asyncio.to_thread(_encode_receipt, result)
        state = (
            "conflict"
            if result.get("conflictDetected") or result.get("status") == "conflict"
            else "done"
        )
    except (HTTPException, OfficialClientError) as exc:
        error = exc.status_code or 502
        if error in (401, 403):
            _access.pop((server(), job["owner"]), None)
        if error in (400, 404, 409, 413, 422):
            state = "failed"
        log.warning(
            "Reader upload failed kind=%s status=%s error=%s",
            job["kind"], error, type(exc).__name__,
        )
    except Exception as exc:
        log.warning("Reader upload deferred (%s)", type(exc).__name__)
        error = 503
    due = int(time.time()) + min(300, 5 * 2 ** min(6, job["attempts"]))
    async with get_connection() as db:
        updated = await db.execute(
            """UPDATE reader_uploads SET state=?,attempts=attempts+1,due=?,result=?,error=?,
            payload=CASE WHEN ?='done' THEN NULL ELSE payload END WHERE seq=? AND state='pending'""",
            (state, due, output, error, state, job["seq"]),
        )
        refresh_needed = False
        if updated.rowcount and state == "done" and job["kind"] == "progress":
            stale = await db.execute(
                """UPDATE reader_cache SET checked=0 WHERE server=? AND owner=?
                   AND kind='continue' AND checked!=0""",
                (server(), job["owner"]),
            )
            refresh_needed = stale.rowcount > 0
        await db.commit()
    if refresh_needed:
        notify_refresh()
    return True


async def replay_burst(limit: int = 4) -> int:
    """Keep per-target ordering and yield between uploads, even during a backlog."""
    for index in range(limit):
        if not await replay():
            return index
        await asyncio.sleep(0)
    return limit


async def upload_loop() -> None:
    while True:
        _uploads_ready.clear()
        try:
            if await replay_burst() == 4:
                await asyncio.sleep(0.15)
                continue
        except Exception as exc:
            log.warning("Reader replay deferred (%s)", type(exc).__name__)
        # Polling recovers durable retries, including those from before a restart.
        with suppress(TimeoutError):
            await asyncio.wait_for(_uploads_ready.wait(), timeout=2)


async def prune() -> None:
    now = int(time.time())
    # Bound each write lock. Keep the newest receipt as a fence if pruning it
    # would let an earlier failed upload overwrite a later change.
    for state in ("resolved", "done"):
        for _ in range(8):
            async with get_connection() as db:
                removed = await db.execute(
                    """DELETE FROM reader_uploads WHERE seq IN (
                       SELECT u.seq FROM reader_uploads u WHERE u.state=? AND u.due<?
                       AND (NOT EXISTS (
                           SELECT 1 FROM reader_uploads f WHERE f.device=u.device
                           AND f.kind=u.kind AND f.target=u.target AND f.state='failed'
                           AND f.seq<u.seq
                       ) OR EXISTS (
                           SELECT 1 FROM reader_uploads n WHERE n.device=u.device
                           AND n.kind=u.kind AND n.target=u.target AND n.seq>u.seq
                       ))
                       ORDER BY u.due LIMIT 100)""",
                    (state, now - 30 * 86400),
                )
                await db.commit()
            if removed.rowcount < 100:
                break
            await asyncio.sleep(0)
    await Store.execute("DELETE FROM reader_cache WHERE requested<?", (now - 7 * 86400,))
    await Store.execute("DELETE FROM reader_pairing WHERE expires<?", (now,))
    # PASSIVE stops at active readers/writers. Never truncate a busy WAL.
    async with get_connection() as db:
        await db.execute("PRAGMA busy_timeout=0")
        async with db.execute("PRAGMA wal_checkpoint(PASSIVE)") as cursor:
            stats = await cursor.fetchone()
        if stats and stats[1] - stats[2] > 1000:
            log.warning("Reader maintenance: %s WAL frames outstanding", stats[1] - stats[2])


async def loop(work: Callable[[], Awaitable[None]], delay: float, wake: asyncio.Event | None = None) -> None:
    while True:
        if wake:
            wake.clear()
        try:
            await work()
        except Exception as exc:
            log.warning("Reader %s deferred (%s)", work.__name__, type(exc).__name__)
        if wake:
            with suppress(TimeoutError):
                await asyncio.wait_for(wake.wait(), timeout=delay)
        else:
            await asyncio.sleep(delay)


@asynccontextmanager
async def workers() -> AsyncIterator[None]:
    from grimmlink_adapter.services.prose_converter import prose_converter

    global _uploads_ready, _refresh_ready
    _uploads_ready, _refresh_ready = asyncio.Event(), asyncio.Event()
    tasks = [
        asyncio.create_task(loop(check_accounts, 30), name="reader-health"),
        asyncio.create_task(loop(refresh, 2, _refresh_ready), name="reader-snapshots"),
        asyncio.create_task(upload_loop(), name="reader-uploads"),
        asyncio.create_task(loop(prune, 3600), name="reader-prune"),
        asyncio.create_task(loop(prose_converter.release_idle_worker, 30), name="reader-prose-idle"),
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
