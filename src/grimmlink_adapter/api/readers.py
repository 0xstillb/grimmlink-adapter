"""Paired reader operations that do not wait for an upstream round trip."""

import asyncio
import hashlib
import json
import sqlite3
import time
from typing import Annotated, Any, Literal

from aiosqlite import Connection
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from grimmlink_adapter import __version__
from grimmlink_adapter.api.capabilities import get_capabilities
from grimmlink_adapter.config import settings
from grimmlink_adapter.models.grimmlink import GrimmlinkBookSummary, GrimmlinkMetadataSyncRequest
from grimmlink_adapter.models.v2 import V2LocalPasswordLogin, V2ProgressRequest
from grimmlink_adapter.official.client import OfficialGrimmoryClient
from grimmlink_adapter.official.exceptions import OfficialClientError
from grimmlink_adapter.security.auth_extractor import get_adapter_session
from grimmlink_adapter.security.metadata_vault import metadata_cipher
from grimmlink_adapter.services.reader_worker import health, notify_refresh, notify_upload
from grimmlink_adapter.state import devices
from grimmlink_adapter.state.adapter_sessions import AdapterSession
from grimmlink_adapter.state.database import get_connection
from grimmlink_adapter.state.devices import server
from grimmlink_adapter.state.metadata_automation import MetadataAutomationStore as Store
from grimmlink_adapter.state.shelf_revisions import compare_shelf


async def private(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(tags=["Paired readers"], dependencies=[Depends(private)])


class Claim(BaseModel):
    code: str = Field(pattern=r"^[0-9]{6}$", max_length=6)
    name: str = Field(min_length=1, max_length=80)


async def manager(session: tuple[str, AdapterSession] = Depends(get_adapter_session)) -> int:
    if session[1].scope != "metadata_ui":
        raise HTTPException(403, "Management session required.")
    return session[1].user_id


async def requires_reader_proof(owner: int, session: AdapterSession) -> bool:
    if session.interactive:
        return False
    accounts = await Store.query(
        "SELECT user_id FROM metadata_accounts WHERE server=? ORDER BY user_id LIMIT 2",
        (server(),),
    )
    return len(accounts) != 1 or accounts[0]["user_id"] != owner


async def reader(authorization: str = Header("")) -> dict[str, Any]:
    if not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "Device token required.")
    return await devices.resolve(authorization[7:].strip())


Reader = Annotated[dict[str, Any], Depends(reader)]


async def confirmed_manager(
    proof: V2LocalPasswordLogin | None = None,
    owner: int = Depends(manager),
    session: tuple[str, AdapterSession] = Depends(get_adapter_session),
) -> int:
    if await requires_reader_proof(owner, session[1]):
        if not proof:
            raise HTTPException(403, "Sign in explicitly to manage readers.")
        try:
            async with OfficialGrimmoryClient() as client:
                login = await client.login(proof.username, proof.password)
                profile = await client.get_current_user(login.token)
        except OfficialClientError as exc:
            raise HTTPException(403, "Confirm the account in Grimmory.") from exc
        if str(profile.get("id", profile.get("userId"))) != str(owner):
            raise HTTPException(403, "Account does not match this session.")
    return owner


@router.post("/local/readers/pair")
async def issue_code(owner: int = Depends(confirmed_manager)) -> dict[str, Any]:
    return await devices.issue(owner)


@router.get("/local/readers")
async def list_devices(
    owner: int = Depends(manager),
    session: tuple[str, AdapterSession] = Depends(get_adapter_session),
) -> dict[str, Any]:
    rows = await Store.query(
        """SELECT d.id,d.name,d.created,d.last_seen AS lastSeen,
         (SELECT count(*) FROM reader_uploads u WHERE u.device=d.id AND state='pending') AS pending,
         (SELECT count(*) FROM reader_uploads u WHERE u.device=d.id AND state='failed') AS failed,
         (SELECT count(*) FROM reader_uploads u WHERE u.device=d.id AND state='conflict') AS conflicts,
         (SELECT count(*) FROM reader_inventory i WHERE i.device=d.id) AS shelves,
         (SELECT max(reported) FROM reader_inventory i WHERE i.device=d.id) AS inventoryAt
         FROM paired_readers d WHERE server=? AND owner=? ORDER BY created DESC""",
        (server(), owner),
    )
    return {"devices": rows, "upstream": health(owner), "confirmLogin": await requires_reader_proof(owner, session[1])}


@router.delete("/local/readers/{device}")
async def revoke_device(device: str, owner: int = Depends(confirmed_manager)) -> dict[str, bool]:
    await devices.revoke(owner, device)
    return {"revoked": True}


@router.post("/device/pair")
async def pair(request: Claim) -> dict[str, Any]:
    paired = await devices.claim(request.code, request.name.strip() or "KOReader")
    paired["addresses"] = {"local": settings.READER_LAN_URL, "remote": settings.READER_TAILSCALE_URL}
    return paired


async def _touch_timestamp(db: Connection, sql: str, params: tuple[Any, ...]) -> None:
    """Skip an optional heartbeat under contention. The next request will retry."""
    await db.execute("PRAGMA busy_timeout=50")
    try:
        await db.execute(sql, params)
        await db.commit()
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY:
            raise
        await db.rollback()


@router.get("/device/connect")
async def connect(request: Request, device: Reader) -> dict[str, Any]:
    now = int(time.time())
    if now - device["last_seen"] >= 30:
        async with get_connection() as db:
            await _touch_timestamp(
                db, "UPDATE paired_readers SET last_seen=? WHERE id=? AND last_seen<?",
                (now, device["id"], now),
            )
    counts = await Store.query(
        "SELECT state,count(*) AS n FROM reader_uploads WHERE device=? GROUP BY state",
        (device["id"],),
    )
    upstream = health(device["owner"])
    if device["blocked_reason"]:
        upstream["state"] = "reconnect"
    features = (await get_capabilities(request)).model_dump()["features"]
    return {
        "connected": True,
        "deviceId": device["id"],
        "userId": device["owner"],
        "version": __version__,
        "features": features,
        "upstream": upstream,
        "uploads": {r["state"]: r["n"] for r in counts},
    }


@router.delete("/device/pair")
async def unpair(device: Reader) -> dict[str, bool]:
    await devices.revoke(device["owner"], device["id"])
    return {"revoked": True}


def _decode_snapshot(payload: bytes) -> Any:
    return json.loads(metadata_cipher().decrypt(payload))


def _snapshot_books(
    payload: bytes, total: int | None, offset: int, paged: bool
) -> list[GrimmlinkBookSummary]:
    items = _decode_snapshot(payload)
    if total is not None and total != len(items):
        raise HTTPException(404, "Incomplete snapshot. Use live data.")
    page = items[offset : offset + 100] if paged else items
    return [GrimmlinkBookSummary.model_validate(item) for item in page]


@router.get("/device/cache/{kind}/{shelf}")
async def cached(
    device: Reader,
    kind: Literal["regular", "magic", "continue"],
    shelf: int,
    since: str | None = Query(None, pattern="^[0-9a-f]{64}$"),
    snapshot: str | None = Query(None, pattern="^[0-9a-f]{32}$"),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    if (
        shelf < 0
        or (kind == "continue" and shelf)
        or bool(offset) != bool(snapshot)
        or (snapshot and since)
    ):
        raise HTTPException(400, "Invalid cache request.")
    if device["blocked_reason"]:
        raise HTTPException(503, "Reconnect background account.")
    now = int(time.time())
    key = (server(), device["owner"], kind, shelf)
    async with get_connection() as db:
        # Frequent reads can share the WAL snapshot with an active metadata writer.
        async with db.execute(
            """SELECT requested,saved,checked,book_count,revision,payload IS NOT NULL AS populated,
                CASE WHEN shelf>0 AND revision=? AND book_count IS NOT NULL
                     THEN NULL ELSE payload END AS payload
                FROM reader_cache WHERE server=? AND owner=? AND kind=? AND shelf=?""",
            (since, *key),
        ) as cursor:
            row = await cursor.fetchone()
        if not row:
            # Count and insert in one statement, so simultaneous new watches cannot exceed the cap.
            inserted = await db.execute(
                """INSERT INTO reader_cache(server,owner,kind,shelf,requested)
                SELECT ?,?,?,?,? WHERE (
                    SELECT count(*) FROM reader_cache WHERE server=? AND owner=?
                ) < 128 ON CONFLICT(server,owner,kind,shelf) DO NOTHING""",
                (*key, now, *key[:2]),
            )
            if not inserted.rowcount:
                existing = await db.execute_fetchall(
                    "SELECT 1 FROM reader_cache WHERE server=? AND owner=? AND kind=? AND shelf=?", key
                )
                if not existing:
                    raise HTTPException(429, "Shelf watch limit reached.")
            await db.commit()
        elif row["requested"] <= now - 60:
            await _touch_timestamp(
                db,
                """UPDATE reader_cache SET requested=? WHERE server=? AND owner=? AND kind=?
                   AND shelf=? AND requested<=?""",
                (now, *key, now - 60),
            )
    if not row or row["checked"] <= now - 90:
        notify_refresh()
    if not row or not row["populated"] or not 0 <= now - row["saved"] <= 86400:
        raise HTTPException(404, "No recent snapshot. Use live data.")
    info: dict[str, Any] = {"cachedAt": row["saved"], "ageSeconds": now - row["saved"]}
    if not shelf:
        data = await asyncio.to_thread(_decode_snapshot, row["payload"])
        return {**info, **(data if kind == "continue" else {"items": data})}

    revision, total = row["revision"], row["book_count"]
    # Refresh publishes the encrypted payload and its revision atomically.
    indexed = bool(revision and total is not None)
    if indexed and since == revision:
        return {
            **info, "shelfId": shelf, "shelfType": kind, "total": total,
            "mode": "delta", "revision": revision, "base": since,
            "added": [], "updated": [], "removed": [],
        }
    if indexed and snapshot and (snapshot != revision[:32] or offset >= total):
        raise HTTPException(410, "Snapshot changed.")
    paged = indexed and since is None
    books = await asyncio.to_thread(_snapshot_books, row["payload"], total, offset, paged)
    if paged:
        return {
            **info, "shelfId": shelf, "shelfType": kind, "total": total,
            "mode": "full", "revision": revision, "snapshotId": revision[:32],
            "offset": offset, "items": books,
        }
    scope = (settings.GRIMMORY_BASE_URL, f"user:{device['owner']}", shelf, kind)
    changes = await compare_shelf(scope, books, since, 100)
    token = str(changes["revision"])[:32]
    if snapshot and (snapshot != token or offset >= len(books)):
        raise HTTPException(410, "Snapshot changed.")
    if changes["mode"] == "full":
        changes.update(snapshotId=token, offset=offset, items=books[offset : offset + 100])
    return {**info, **changes, "shelfId": shelf, "shelfType": kind, "total": len(books)}


def _prepare_upload(kind: str, target: str, payload: BaseModel) -> tuple[str, bytes]:
    raw = payload.model_dump_json().encode()
    if len(raw) > 2_000_000:
        raise HTTPException(413, "Batch too large.")
    stable = payload.model_dump(mode="json", exclude={"timestamp"} if kind == "metadata" else set())
    op = hashlib.sha256(json.dumps([kind, target, stable], sort_keys=True).encode()).hexdigest()
    return op, raw


async def upload_receipt(
    device_id: str, op: str, response: Response,
) -> dict[str, Any] | None:
    rows = await Store.query(
        "SELECT state,error,result FROM reader_uploads WHERE device=? AND op=?", (device_id, op)
    )
    if not rows:
        return None
    row = rows[0]
    if row["state"] == "pending":
        response.status_code = 202
        return {"status": "queued", "receipt": op}
    if row["state"] in ("failed", "resolved"):
        # A failed upstream lookup is not a missing receipt. A 404 here would
        # cause paired readers to submit the exact same operation again.
        response.status_code = 409
        return {"status": row["state"], "receipt": op, "error": row["error"]}
    if not row["result"]:
        raise HTTPException(409, "Upload outcome unavailable. Review before retrying.")
    result = dict(await asyncio.to_thread(_decode_snapshot, row["result"]))
    if row["state"] == "conflict":
        result["receipt"] = op
    return result


@router.get("/device/uploads/issues")
async def upload_issues(device: Reader, after: int = Query(0, ge=0)) -> dict[str, Any]:
    """List only this reader's actionable receipts, never their payloads."""
    items = await Store.query(
        """SELECT seq,op AS receipt,kind,target,state,error,created,attempts
           FROM reader_uploads WHERE device=? AND state IN ('conflict','failed') AND seq>?
           ORDER BY seq LIMIT 50""",
        (device["id"], after),
    )
    return {"items": items}


async def _owned_upload(db: Connection, device_id: str, receipt: str) -> sqlite3.Row:
    async with db.execute(
        "SELECT seq,state,kind,target FROM reader_uploads WHERE device=? AND op=?",
        (device_id, receipt),
    ) as cursor:
        row = await cursor.fetchone()
    if row is None:
        raise HTTPException(404, "Receipt expired or unknown.")
    return row


@router.post("/device/receipts/{receipt}/retry", status_code=202)
async def retry_upload(receipt: str, device: Reader) -> dict[str, str]:
    """Retry the original encrypted operation once, without changing its order."""
    if device["blocked_reason"]:
        raise HTTPException(503, "Reconnect background account.")
    async with get_connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        row = await _owned_upload(db, device["id"], receipt)
        if row["state"] == "failed":
            newer = await db.execute_fetchall(
                """SELECT 1 FROM reader_uploads WHERE device=? AND kind=? AND target=?
                   AND seq>? LIMIT 1""",
                (device["id"], row["kind"], row["target"], row["seq"]),
            )
            if newer:
                raise HTTPException(409, "A newer upload exists. Review it first.")
            changed = await db.execute(
                """UPDATE reader_uploads SET state='pending',error=NULL,due=?
                   WHERE seq=? AND payload IS NOT NULL AND
                   (SELECT count(*) FROM reader_uploads WHERE device=? AND state='pending')<1000""",
                (int(time.time()), row["seq"], device["id"]),
            )
            if not changed.rowcount:
                raise HTTPException(429, "Cannot requeue. Keep the local copy.")
        elif row["state"] != "pending":
            raise HTTPException(409, "Only failed uploads can be retried.")
        await db.commit()
    notify_upload()
    return {"status": "queued", "receipt": receipt}


@router.post("/device/receipts/{receipt}/resolve")
async def resolve_upload(receipt: str, device: Reader) -> dict[str, str]:
    """Acknowledge an exact reviewed position without writing to Grimmory."""
    async with get_connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        row = await _owned_upload(db, device["id"], receipt)
        if row["kind"] != "progress" or row["state"] not in ("conflict", "resolved"):
            raise HTTPException(409, "Not a position conflict.")
        if row["state"] == "conflict":
            await db.execute(
                """UPDATE reader_uploads SET state='resolved',due=?,payload=NULL,result=NULL
                   WHERE seq=?""",
                (int(time.time()), row["seq"]),
            )
        await db.commit()
    return {"status": "resolved", "receipt": receipt}


def _encrypt_upload(raw: bytes) -> bytes:
    return metadata_cipher().encrypt(raw)


async def enqueue(
    device: dict[str, Any], kind: str, target: str, payload: BaseModel, response: Response
) -> dict[str, Any]:
    op, raw = await asyncio.to_thread(_prepare_upload, kind, target, payload)
    existing = await upload_receipt(device["id"], op, response)
    if existing is not None:
        return existing

    encrypted = await asyncio.to_thread(_encrypt_upload, raw)
    now = int(time.time())
    async with get_connection() as db:
        # Count and insert atomically, even if concurrent sends missed the initial lookup.
        inserted = await db.execute(
            """INSERT INTO reader_uploads(device,op,kind,target,payload,due,created)
               SELECT ?,?,?,?,?,?,? WHERE (
                   SELECT count(*) FROM reader_uploads WHERE device=? AND state='pending'
               ) < 1000 ON CONFLICT(device,op) DO NOTHING""",
            (device["id"], op, kind, target, encrypted, now, now, device["id"]),
        )
        await db.commit()
    if not inserted.rowcount:
        existing = await upload_receipt(device["id"], op, response)
        if existing is not None:
            return existing
        raise HTTPException(429, "Queue full. Keep the local copy.")
    notify_upload()
    response.status_code = 202
    return {"status": "queued", "receipt": op}


@router.put("/device/uploads/progress/{book_hash}")
async def queue_progress(
    book_hash: str, request: V2ProgressRequest, response: Response, device: Reader
) -> dict[str, Any]:
    if (
        not book_hash.strip()
        or len(book_hash) > 256
        or request.source != "koreader"
        or request.force
    ):
        raise HTTPException(422, "Invalid queued position.")
    return await enqueue(device, "progress", book_hash, request, response)


class QueuedMetadata(GrimmlinkMetadataSyncRequest):
    # Distinguish a new local change from a retry with the same rating.
    localRowId: int | None = None


@router.post("/device/uploads/metadata")
async def queue_metadata(
    request: QueuedMetadata, response: Response, device: Reader
) -> dict[str, Any]:
    if not (request.bookId or request.bookHash) or not (
        request.rating or request.annotations or request.bookmarks
    ):
        raise HTTPException(422, "A book and at least one change are required.")
    return await enqueue(
        device, "metadata", str(request.bookId or request.bookHash), request, response
    )
