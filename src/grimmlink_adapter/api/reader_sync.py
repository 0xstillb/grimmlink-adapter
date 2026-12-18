"""Local route verification and inventory, receipts and verified resumable transfers."""

import hashlib
import hmac
import json
import time
from collections.abc import AsyncIterator
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from grimmlink_adapter.api.readers import Reader, connect, private, upload_receipt
from grimmlink_adapter.api.v2 import get_content, get_primary_content
from grimmlink_adapter.performance import reader_transfer, record_activity
from grimmlink_adapter.security.auth_extractor import ClientCredentials, require_v2_credentials
from grimmlink_adapter.state.database import get_connection
from grimmlink_adapter.state.devices import server
from grimmlink_adapter.state.metadata_automation import MetadataAutomationStore as Store

router = APIRouter(tags=["Reader sync"], dependencies=[Depends(private)])


@router.get("/device/route/{device_id}")
async def route(
    request: Request,
    device_id: str,
    x_reader_nonce: str = Header(pattern="^[a-f0-9]{32}$"),
    x_reader_proof: str = Header(pattern="^[a-f0-9]{64}$"),
) -> dict[str, str]:
    """Return a signed connect result without sending the grant during discovery."""
    rows = await Store.query(
        """SELECT d.*, a.blocked_reason FROM paired_readers d
         JOIN metadata_accounts a ON a.user_id=d.owner AND d.server=a.server WHERE d.server=? AND d.id=?""",
        (server(), device_id),
    )
    if not rows:
        raise HTTPException(401, "Unknown device.")
    key = rows[0]["digest"].encode()
    tag = hmac.digest(key, ("probe:" + x_reader_nonce).encode(), "sha256").hex()
    if not hmac.compare_digest(tag, x_reader_proof):
        raise HTTPException(401, "Invalid proof.")
    message = json.dumps(await connect(request, rows[0]), separators=(",", ":"))
    signature = hmac.digest(
        key, ("reply:" + x_reader_nonce + ":" + message).encode(), "sha256"
    ).hex()
    return {"message": message, "signature": signature}


class ShelfState(BaseModel):
    kind: Literal["regular", "magic"]
    shelf: int = Field(gt=0)
    revision: str = Field(pattern="^[0-9a-f]{64}$")
    count: int = Field(ge=0)


@router.post("/device/inventory")
async def inventory(
    shelves: Annotated[list[ShelfState], Field(min_length=1, max_length=128)], device: Reader
) -> dict[str, Any]:
    if device["blocked_reason"]:
        raise HTTPException(503, "Reconnect background account.")
    now = int(time.time())
    keys = {(s.kind, s.shelf) for s in shelves}
    if len(keys) != len(shelves):
        raise HTTPException(422, "Duplicate shelf.")
    changes = []
    oldest = now
    async with get_connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        await db.execute("DELETE FROM reader_inventory WHERE device=?", (device["id"],))
        rows = await db.execute_fetchall(
            """SELECT kind,shelf,revision,book_count,saved,payload IS NOT NULL AS populated
               FROM reader_cache WHERE server=? AND owner=?""",
            (server(), device["owner"]),
        )
        index = {(r["kind"], r["shelf"]): r for r in rows}
        await db.executemany(
            "INSERT INTO reader_inventory VALUES(?,?,?,?,?)",
            [(device["id"], s.kind, s.shelf, s.revision, now) for s in shelves],
        )
        await db.executemany(
            """UPDATE reader_cache SET requested=? WHERE server=? AND owner=?
               AND kind=? AND shelf=? AND requested<=?""",
            [(now, server(), device["owner"], s.kind, s.shelf, now - 60) for s in shelves],
        )
        for shelf in shelves:
            row = index.get((shelf.kind, shelf.shelf))
            if row:
                oldest = min(oldest, row["saved"])
            if (
                not row
                or not row["populated"]
                or not 0 <= now - row["saved"] <= 180
                or row["revision"] != shelf.revision
                or row["book_count"] != shelf.count
            ):
                changes.append(f"{shelf.kind}/{shelf.shelf}")
        await db.commit()
    record_activity(device["owner"], syncs=len(shelves))
    return {"unchanged": not changes, "changed": changes, "cachedAt": oldest}


@router.get("/device/receipts/{receipt}")
async def get_receipt(receipt: str, response: Response, device: Reader) -> dict[str, Any]:
    if device["blocked_reason"]:
        raise HTTPException(503, "Reconnect background account.")
    result = await upload_receipt(device["id"], receipt, response)
    if result is None:
        raise HTTPException(404, "Receipt expired or unknown.")
    return result


async def framed(source: StreamingResponse, offset: int, owner: int | None = None) -> AsyncIterator[bytes]:
    """Hash the entire verified source. Only send bytes missing on the reader."""
    digest = hashlib.sha256()
    total = 0
    remaining = offset
    length = source.headers.get("content-length")
    stream = source.body_iterator
    try:
        async for raw in stream:
            chunk = raw.encode() if isinstance(raw, str) else bytes(raw)
            total += len(chunk)
            digest.update(chunk)
            skip = min(len(chunk), remaining)
            remaining -= skip
            if skip < len(chunk):
                yield chunk[skip:]
        if total and not remaining and (length is None or total == int(length)):
            record_activity(owner, syncs=1)
            yield b"GL4:" + digest.hexdigest().encode()
    finally:
        close = getattr(stream, "aclose", None)
        if close:
            await close()


@router.get("/device/download/{book_id}")
async def download(
    book_id: int,
    device: Reader,
    offset: int = Query(0, ge=0, le=2**40),
    file_id: int | None = Query(None, gt=0, alias="fileId"),
    hash: str | None = Query(None, min_length=1),
    creds: ClientCredentials = Depends(require_v2_credentials),
) -> StreamingResponse:
    if (file_id is None) == (hash is None):
        raise HTTPException(422, "Supply a verified hash or primary file ID.")
    if file_id is not None:
        stream = await get_primary_content(book_id, file_id, creds)
    else:
        assert hash
        stream = await get_content(book_id, hash, creds)
    async def transfer() -> AsyncIterator[bytes]:
        with reader_transfer(device["owner"]):
            async for chunk in framed(stream, offset, device["owner"]):
                yield chunk

    return StreamingResponse(
        transfer(),
        media_type="application/x-grimmlink-book",
        headers={"Cache-Control": "no-store", "X-GrimmLink-Offset": str(offset)},
    )
