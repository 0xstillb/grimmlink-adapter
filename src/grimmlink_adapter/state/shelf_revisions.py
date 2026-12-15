"""Bounded, account-scoped shelf fingerprints. Access is always checked upstream."""

import hashlib
import json
import sqlite3

from grimmlink_adapter.models.grimmlink import GrimmlinkBookSummary
from grimmlink_adapter.state.database import get_connection


async def compare_shelf(
    scope: tuple[str, str, int, str], books: list[GrimmlinkBookSummary], since: str | None, limit: int,
) -> dict[str, object]:
    key = hashlib.sha256(json.dumps(scope).encode()).hexdigest()
    current = {str(b.bookId): hashlib.sha256(b.model_dump_json(exclude_none=True).encode()).hexdigest() for b in books}
    encoded = json.dumps(current, separators=(",", ":"), sort_keys=True)
    revision = hashlib.sha256((key + encoded).encode()).hexdigest()
    full: dict[str, object] = {"mode": "full", "revision": revision}
    try:
        async with get_connection() as db:
            old = await db.execute_fetchall(
                "SELECT fingerprints FROM shelf_revisions WHERE scope=? AND revision=?", (key, since),
            ) if since else []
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
        saved = next(iter(old), None)
        if not saved:
            return full
        previous = json.loads(saved[0])
        if not isinstance(previous, dict) or hashlib.sha256((key + saved[0]).encode()).hexdigest() != since:
            return full
    except (sqlite3.Error, ValueError, TypeError):
        return full
    added = [b for b in books if str(b.bookId) not in previous]
    updated = [b for b in books if str(b.bookId) in previous and previous[str(b.bookId)] != current[str(b.bookId)]]
    removed = sorted(int(i) for i in previous.keys() - current.keys())
    if len(added) + len(updated) + len(removed) > limit:
        return full
    return {"mode": "delta", "revision": revision, "base": since, "added": added, "updated": updated, "removed": removed}
