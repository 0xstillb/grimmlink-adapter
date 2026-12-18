"""Bounded, account-scoped shelf fingerprints. Access is always checked upstream."""

import asyncio
import hashlib
import json
import sqlite3

from grimmlink_adapter.models.grimmlink import GrimmlinkBookSummary
from grimmlink_adapter.state.database import get_connection


def _fingerprints(key: str, books: list[GrimmlinkBookSummary]) -> tuple[dict[str, str], str, str]:
    current = {
        str(book.bookId): hashlib.sha256(book.model_dump_json(exclude_none=True).encode()).hexdigest()
        for book in books
    }
    encoded = json.dumps(current, separators=(",", ":"), sort_keys=True)
    return current, encoded, hashlib.sha256((key + encoded).encode()).hexdigest()


def _delta(
    key: str, since: str, saved: str, current: dict[str, str],
    books: list[GrimmlinkBookSummary], limit: int,
) -> dict[str, object]:
    if hashlib.sha256((key + saved).encode()).hexdigest() != since:
        return {}
    previous = json.loads(saved)
    if not isinstance(previous, dict):
        return {}
    added = [b for b in books if str(b.bookId) not in previous]
    updated = [
        b for b in books if str(b.bookId) in previous and previous[str(b.bookId)] != current[str(b.bookId)]
    ]
    removed = sorted(int(i) for i in previous.keys() - current.keys())
    if len(added) + len(updated) + len(removed) > limit:
        return {}
    return {"mode": "delta", "base": since, "added": added, "updated": updated, "removed": removed}


async def compare_shelf(
    scope: tuple[str, str, int, str], books: list[GrimmlinkBookSummary], since: str | None, limit: int,
) -> dict[str, object]:
    key = hashlib.sha256(json.dumps(scope).encode()).hexdigest()
    current, encoded, revision = await asyncio.to_thread(_fingerprints, key, books)
    full: dict[str, object] = {"mode": "full", "revision": revision}
    try:
        async with get_connection() as db:
            async with db.execute(
                """SELECT revision=? AND fingerprints=? FROM shelf_revisions
                   WHERE scope=? ORDER BY sequence DESC LIMIT 1""",
                (revision, encoded, key),
            ) as cursor:
                latest = await cursor.fetchone()
            if latest and latest[0] and since == revision:
                return {
                    "mode": "delta", "revision": revision, "base": since,
                    "added": [], "updated": [], "removed": [],
                }
            old = None
            if since:
                async with db.execute(
                    "SELECT fingerprints FROM shelf_revisions WHERE scope=? AND revision=?", (key, since),
                ) as cursor:
                    old = await cursor.fetchone()
            # A return to an older revision promotes it back into the three retained versions.
            if not latest or not latest[0]:
                await db.execute(
                    "INSERT OR REPLACE INTO shelf_revisions(scope,revision,fingerprints) VALUES(?,?,?)",
                    (key, revision, encoded),
                )
                await db.execute(
                    """DELETE FROM shelf_revisions WHERE sequence IN
                    (SELECT sequence FROM shelf_revisions WHERE scope=? ORDER BY sequence DESC LIMIT -1 OFFSET 3)""",
                    (key,),
                )
                await db.commit()
        if since and old:
            full.update(await asyncio.to_thread(_delta, key, since, old[0], current, books, limit))
    except (sqlite3.Error, ValueError, TypeError):
        return full
    return full
