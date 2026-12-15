"""Paired reader operations that do not wait for an upstream round trip."""

import hashlib
import json
import time
from typing import Annotated, Any, Literal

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
from grimmlink_adapter.services.reader_worker import health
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
    if not session[1].interactive:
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
    return {"devices": rows, "upstream": health(owner), "confirmLogin": not session[1].interactive}


@router.delete("/local/readers/{device}")
async def revoke_device(device: str, owner: int = Depends(confirmed_manager)) -> dict[str, bool]:
    await devices.revoke(owner, device)
    return {"revoked": True}


@router.post("/device/pair")
async def pair(request: Claim) -> dict[str, Any]:
    paired = await devices.claim(request.code, request.name.strip() or "KOReader")
    paired["addresses"] = {"local": settings.READER_LAN_URL, "remote": settings.READER_TAILSCALE_URL}
    return paired


@router.get("/device/connect")
async def connect(request: Request, device: Reader) -> dict[str, Any]:
    now = int(time.time())
    if now - device["last_seen"] >= 30:
        await Store.execute("UPDATE paired_readers SET last_seen=? WHERE id=?", (now, device["id"]))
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
        await db.execute("BEGIN IMMEDIATE")
        rows = list(
            await db.execute_fetchall(
                "SELECT saved,payload FROM reader_cache WHERE server=? AND owner=? AND kind=? AND shelf=?",
                key,
            )
        )
        if not rows:
            size = list(
                await db.execute_fetchall(
                    "SELECT count(*) FROM reader_cache WHERE server=? AND owner=?", key[:2]
                )
            )
            if size[0][0] >= 128:
                raise HTTPException(429, "Shelf watch limit reached.")
        await db.execute(
            """INSERT INTO reader_cache(server,owner,kind,shelf,requested) VALUES(?,?,?,?,?)
            ON CONFLICT(server,owner,kind,shelf) DO UPDATE SET requested=excluded.requested""",
            (*key, now),
        )
        await db.commit()
    if not rows or not rows[0]["payload"] or now - rows[0]["saved"] > 86400:
        raise HTTPException(404, "No recent snapshot. Use live data.")
    data = json.loads(metadata_cipher().decrypt(rows[0]["payload"]))
    info: dict[str, Any] = {
        "cachedAt": rows[0]["saved"],
        "ageSeconds": max(0, now - rows[0]["saved"]),
    }
    if not shelf:
        return {**info, **(data if kind == "continue" else {"items": data})}
    books = [GrimmlinkBookSummary.model_validate(item) for item in data]
    scope = (settings.GRIMMORY_BASE_URL, f"user:{device['owner']}", shelf, kind)
    changes = await compare_shelf(scope, books, since, 100)
    token = str(changes["revision"])[:32]
    if snapshot and (snapshot != token or offset >= len(books)):
        raise HTTPException(410, "Snapshot changed.")
    if changes["mode"] == "full":
        changes.update(snapshotId=token, offset=offset, items=books[offset : offset + 100])
    return {**info, **changes, "shelfId": shelf, "shelfType": kind, "total": len(books)}


async def enqueue(
    device: dict[str, Any], kind: str, target: str, payload: BaseModel, response: Response
) -> dict[str, Any]:
    raw = payload.model_dump_json()
    if len(raw.encode()) > 2_000_000:
        raise HTTPException(413, "Batch too large.")
    stable = payload.model_dump(mode="json", exclude={"timestamp"} if kind == "metadata" else set())
    op = hashlib.sha256(json.dumps([kind, target, stable], sort_keys=True).encode()).hexdigest()
    now = int(time.time())
    async with get_connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        rows = list(
            await db.execute_fetchall(
                "SELECT state,result,error FROM reader_uploads WHERE device=? AND op=?",
                (device["id"], op),
            )
        )
        if not rows:
            n = list(
                await db.execute_fetchall(
                    "SELECT count(*) FROM reader_uploads WHERE device=? AND state='pending'",
                    (device["id"],),
                )
            )
            if n[0][0] >= 1000:
                raise HTTPException(429, "Queue full. Keep the local copy.")
            await db.execute(
                """INSERT INTO reader_uploads(device,op,kind,target,payload,due,created)
                                VALUES(?,?,?,?,?,?,?)""",
                (device["id"], op, kind, target, metadata_cipher().encrypt(raw.encode()), now, now),
            )
            await db.commit()
        elif rows[0]["state"] == "failed":
            raise HTTPException(rows[0]["error"] or 422, "Upload needs review.")
        elif rows[0]["result"]:
            result: dict[str, Any] = json.loads(metadata_cipher().decrypt(rows[0]["result"]))
            return result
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
