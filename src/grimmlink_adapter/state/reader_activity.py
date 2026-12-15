"""Account-scoped position history and the latest progress result per reader."""

import hashlib
import json
import logging
import sqlite3
import time
from typing import Any

from grimmlink_adapter.models.v2 import V2ProgressPosition, V2ProgressRequest
from grimmlink_adapter.state.database import get_connection

logger = logging.getLogger(__name__)


async def record_attempt(
    server: str, owner: int, book_hash: str, request: V2ProgressRequest,
    outcome: str, *, position: V2ProgressPosition | None = None, error: int | None = None,
) -> None:
    device = request.device
    name = " ".join(((device.name if device else None) or request.source).split())[:96] or request.source
    identity = (device.id if device else None) or name
    key = hashlib.sha256(f"{request.source}/{identity}".encode()).hexdigest()
    now = int(time.time())
    scope = (server, owner, book_hash)
    try:
        async with get_connection() as db:
            await db.execute(
                """
                INSERT INTO reader_devices
                    (server, owner_id, device_key, device_name, source, last_attempt, last_success, outcome, error_code)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(server, owner_id, device_key) DO UPDATE SET
                    device_name=excluded.device_name, last_attempt=excluded.last_attempt,
                    last_success=COALESCE(excluded.last_success, reader_devices.last_success),
                    outcome=excluded.outcome, error_code=excluded.error_code
                """,
                (server, owner, key, name, request.source, now, now if outcome == "synced" else None, outcome, error),
            )
            await db.execute(
                """DELETE FROM reader_devices WHERE rowid IN (
                    SELECT rowid FROM reader_devices WHERE server=? AND owner_id=?
                    ORDER BY last_attempt DESC, rowid DESC LIMIT -1 OFFSET 32)""",
                (server, owner),
            )
            if position and outcome == "synced":
                encoded = position.model_dump_json(exclude_none=True)
                if len(encoded) <= 32768:
                    await db.execute(
                        """INSERT INTO reader_positions
                            (server, owner_id, book_hash, operation_id, source, device_name, fraction, position, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                           ON CONFLICT(server, owner_id, book_hash, operation_id) DO NOTHING""",
                        (*scope, str(request.operationId), request.source, name, request.fraction,
                         encoded, request.updatedAt.isoformat()),
                    )
                    await db.execute(
                        """DELETE FROM reader_positions WHERE id IN (
                           SELECT id FROM reader_positions WHERE server=? AND owner_id=? AND book_hash=?
                           ORDER BY id DESC LIMIT -1 OFFSET 25)""", scope,
                    )
            await db.commit()
    except sqlite3.Error:
        # A local audit failure must not turn a successful upstream PUT into a retry.
        logger.warning("Unable to persist reader activity")


async def history(server: str, owner: int, book_hash: str) -> list[dict[str, Any]]:
    async with get_connection() as db, db.execute(
        """SELECT device_name, source, fraction, position, updated_at FROM reader_positions
           WHERE server=? AND owner_id=? AND book_hash=? ORDER BY id DESC LIMIT 25""",
        (server, owner, book_hash),
    ) as cursor:
        return [
            {"device": row["device_name"], "source": row["source"], "updatedAt": row["updated_at"],
             "fraction": row["fraction"], "position": json.loads(row["position"])}
            for row in await cursor.fetchall()
        ]


async def devices(server: str, owner: int) -> list[dict[str, Any]]:
    async with get_connection() as db, db.execute(
        """SELECT device_name AS name, source, last_attempt AS lastAttempt, last_success AS lastSuccess,
                  outcome, error_code AS errorCode FROM reader_devices
           WHERE server=? AND owner_id=? ORDER BY last_attempt DESC, rowid DESC LIMIT 32""",
        (server, owner),
    ) as cursor:
        return [dict(row) for row in await cursor.fetchall()]
