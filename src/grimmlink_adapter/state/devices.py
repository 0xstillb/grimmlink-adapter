"""Durable reader grants. Only hashes of random device credentials reach SQLite."""

import hashlib
import hmac
import secrets
import time
from typing import Any
from uuid import uuid4

from fastapi import HTTPException

from grimmlink_adapter.config import settings
from grimmlink_adapter.state.database import get_connection
from grimmlink_adapter.state.metadata_automation import MetadataAutomationStore as Store

# PINs are intentionally invalidated on process restart. Paired devices survive.
_pin_key = secrets.token_bytes(32)


def server() -> str:
    return settings.GRIMMORY_BASE_URL.rstrip("/")


def pin_hash(code: str) -> str:
    return hmac.digest(_pin_key, code.encode(), "sha256").hex()


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def issue(owner: int) -> dict[str, Any]:
    code = f"{secrets.randbelow(1000000):06d}"
    expires = int(time.time()) + 300
    async with get_connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        if not await db.execute_fetchall(
            "SELECT 1 FROM metadata_accounts WHERE server=? AND user_id=? AND blocked_reason IS NULL",
            (server(), owner),
        ):
            raise HTTPException(409, "Connect the background account first.")
        await db.execute(
            "DELETE FROM reader_pairing WHERE server=? AND (expires<=? OR owner=?)",
            (server(), time.time(), owner),
        )
        while await db.execute_fetchall(
            "SELECT 1 FROM reader_pairing WHERE server=? AND digest=?", (server(), pin_hash(code))
        ):
            code = f"{secrets.randbelow(1000000):06d}"
        await db.execute(
            "INSERT INTO reader_pairing(server,owner,digest,expires) VALUES(?,?,?,?)",
            (server(), owner, pin_hash(code), expires),
        )
        await db.commit()
    return {"code": code, "expiresAt": expires}


async def claim(code: str, name: str) -> dict[str, Any]:
    now = int(time.time())
    async with get_connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        rows = list(
            await db.execute_fetchall(
                """SELECT p.owner FROM reader_pairing p JOIN metadata_accounts a
            ON a.server=p.server AND a.user_id=p.owner WHERE p.server=? AND p.digest=?
            AND p.expires>? AND p.attempts<5 AND a.blocked_reason IS NULL""",
                (server(), pin_hash(code), now),
            )
        )
        if not rows:
            # A code has no owner hint. Bound guesses across *all* active codes.
            await db.execute(
                "UPDATE reader_pairing SET attempts=attempts+1 WHERE server=? AND attempts<5",
                (server(),),
            )
            await db.commit()
            raise HTTPException(401, "Invalid or expired pairing code.")
        owner = rows[0]["owner"]
        await db.execute("DELETE FROM reader_pairing WHERE server=? AND owner=?", (server(), owner))
        token, device = "glr_" + secrets.token_urlsafe(32), uuid4().hex
        await db.execute(
            "INSERT INTO paired_readers VALUES(?,?,?,?,?,?,?)",
            (device, server(), owner, digest(token), name, now, now),
        )
        await db.commit()
    return {"deviceToken": token, "deviceId": device, "userId": owner}


async def resolve(token: str) -> dict[str, Any]:
    if token.startswith("glr_"):
        rows = await Store.query(
            """SELECT d.id,d.owner,d.name,d.last_seen,a.blocked_reason FROM paired_readers d
            JOIN metadata_accounts a ON d.server=a.server AND d.owner=a.user_id
            WHERE d.server=? AND d.digest=?""",
            (server(), digest(token)),
        )
        if rows:
            return rows[0]
    raise HTTPException(401, "Pair this reader again.")


async def revoke(owner: int, device: str) -> None:
    async with get_connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        await db.execute(
            "DELETE FROM paired_readers WHERE id=? AND owner=? AND server=?",
            (device, owner, server()),
        )
        await db.execute(
            """DELETE FROM reader_cache WHERE server=? AND owner=?
            AND NOT EXISTS (SELECT 1 FROM paired_readers WHERE server=? AND owner=?)""",
            (server(), owner, server(), owner),
        )
        await db.commit()
