"""Durable metadata policies, run queue, and verified per-field baselines."""

import json
import time
from typing import Any
from uuid import uuid4

from aiosqlite import Connection

from grimmlink_adapter.state.database import get_connection


class MetadataAutomationStore:
    @staticmethod
    async def reconcile_library_presence(server: str, library_id: int, run_id: str, book_ids: list[int]) -> bool:
        """Apply a completely discovered catalog atomically, unless the run was stopped."""
        async with get_connection() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            async with conn.execute(
                "SELECT cancel_requested FROM metadata_runs WHERE id=? AND server=? AND library_id=?",
                (run_id, server, library_id),
            ) as cursor:
                run = await cursor.fetchone()
            if not run or run["cancel_requested"]:
                await conn.rollback()
                return False
            await conn.execute("CREATE TEMP TABLE observed_books (book_id INTEGER PRIMARY KEY)")
            await conn.executemany("INSERT INTO observed_books(book_id) VALUES(?)", ((book_id,) for book_id in book_ids))
            await conn.execute(
                """UPDATE metadata_items SET observation=json_remove(observation,'$.scan_stamp'),
                   is_present = CASE
                       WHEN book_id IN (SELECT book_id FROM observed_books) THEN 1 ELSE 0 END
                   WHERE server=? AND library_id=? AND is_present != CASE
                       WHEN book_id IN (SELECT book_id FROM observed_books) THEN 1 ELSE 0 END""",
                (server, library_id),
            )
            await conn.commit()
            return True

    @staticmethod
    async def prune_run_history(conn: Any, server: str, library_id: int, owner_id: int) -> None:
        # Keep the current run plus the 19 most recent finished runs. The
        # lightweight run summaries remain available after details expire.
        stale = """SELECT id FROM metadata_runs WHERE server=? AND library_id=? AND owner_id=?
                   AND state NOT IN ('running','queued') ORDER BY created_at DESC LIMIT -1 OFFSET 19"""
        args = (server, library_id, owner_id)
        await conn.execute(
            f"""UPDATE metadata_runs SET result=json_set(result,'$.historyComplete',json('false'),'$.historyExpired',json('true'))
                WHERE id IN ({stale}) AND EXISTS (SELECT 1 FROM metadata_run_results WHERE run_id=metadata_runs.id)""", args,
        )
        await conn.execute(f"DELETE FROM metadata_run_results WHERE run_id IN ({stale})", args)
        await conn.execute(f"DELETE FROM metadata_retry_targets WHERE run_id IN ({stale})", args)

    @staticmethod
    async def start_book(run_id: str, progress: dict[str, Any]) -> bool:
        """Publish the current book only if the operator has not stopped this run."""
        async with get_connection() as conn:
            cursor = await conn.execute(
                """UPDATE metadata_runs SET result=?,updated_at=?
                   WHERE id=? AND state='running' AND cancel_requested=0""",
                (json.dumps(progress, ensure_ascii=False), time.time(), run_id),
            )
            await conn.commit()
            return cursor.rowcount == 1

    @staticmethod
    async def record_run_book(run_id: str, book_id: int, result: dict[str, Any], progress: dict[str, Any]) -> None:
        await MetadataAutomationStore.record_run_batch(run_id, [(book_id, result)], progress)

    @staticmethod
    async def record_run_batch(
        run_id: str, results: list[tuple[int, dict[str, Any]]], progress: dict[str, Any],
    ) -> None:
        # The outcome and cursor commit together, so a restarted worker cannot
        # advance past an unrecorded outcome or double-count a completed book.
        async with get_connection() as conn:
            await conn.executemany(
                "INSERT OR REPLACE INTO metadata_run_results(run_id,book_id,result) VALUES(?,?,?)",
                ((run_id, book_id, json.dumps(result, ensure_ascii=False)) for book_id, result in results),
            )
            await conn.execute(
                "UPDATE metadata_runs SET result=?,updated_at=? WHERE id=?",
                (json.dumps(progress, ensure_ascii=False), time.time(), run_id),
            )
            await conn.commit()

    @staticmethod
    async def scan_candidates(server: str, library_id: int, book_ids: list[int]) -> dict[int, dict[str, Any]]:
        """Read only the fields needed for automatic cache hits in this bounded batch."""
        rows = await MetadataAutomationStore.query(
            """SELECT book_id,json_extract(result,'$.state') AS state,
                      json_extract(observation,'$.scan_stamp') AS scan_stamp,
                      json_extract(observation,'$.scan_at') AS scan_at,
                      json_extract(observation,'$.scan_cover') AS scan_cover,
                      json_extract(observation,'$.policy_hash') AS policy_hash
               FROM metadata_items WHERE server=? AND library_id=? AND is_present=1
               AND intent='{}' AND book_id IN (SELECT value FROM json_each(?))""",
            (server, library_id, json.dumps(book_ids)),
        )
        return {row["book_id"]: row for row in rows}

    @staticmethod
    async def run_results(run_id: str) -> list[dict[str, Any]]:
        rows = await MetadataAutomationStore.query(
            "SELECT book_id,result FROM metadata_run_results WHERE run_id=? ORDER BY book_id", (run_id,),
        )
        for row in rows:
            row["result"] = json.loads(row["result"])
        return rows

    @staticmethod
    async def enqueue_retry(server: str, library_id: int, owner_id: int, source_run_id: str) -> str | None:
        async with get_connection() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            async with conn.execute(
                """SELECT book_id,json_extract(result,'$.title') AS title FROM metadata_run_results
                   WHERE run_id=? AND json_extract(result,'$.state') IN ('failed','blocked','needs_review','partial')""",
                (source_run_id,),
            ) as cursor:
                targets = await cursor.fetchall()
            if not targets:
                await conn.commit()
                return None
            await MetadataAutomationStore.prune_run_history(conn, server, library_id, owner_id)
            run_id, now = str(uuid4()), time.time()
            await conn.execute(
                "INSERT INTO metadata_runs(id,server,library_id,owner_id,mode,requested_by,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                (run_id, server, library_id, owner_id, "retry", "manual", now, now),
            )
            await conn.executemany("INSERT INTO metadata_retry_targets(run_id,book_id,title) VALUES(?,?,?)", ((run_id, row["book_id"], row["title"]) for row in targets))
            await conn.commit()
            return run_id

    @staticmethod
    async def retry_targets(run_id: str) -> dict[int, str | None]:
        rows = await MetadataAutomationStore.query("SELECT book_id,title FROM metadata_retry_targets WHERE run_id=?", (run_id,))
        return {int(row["book_id"]): row["title"] for row in rows}

    @staticmethod
    async def query(sql: str, args: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        async with get_connection() as conn:
            async with conn.execute(sql, args) as cursor:
                return [dict(row) for row in await cursor.fetchall()]

    @staticmethod
    async def execute(sql: str, args: tuple[Any, ...] = ()) -> None:
        async with get_connection() as conn:
            await conn.execute(sql, args)
            await conn.commit()

    @staticmethod
    async def add_book_page(run_id: str, position: int, books: list[dict[str, Any]]) -> None:
        async with get_connection() as conn:
            await conn.executemany(
                "INSERT INTO metadata_run_books(run_id,position,book) VALUES(?,?,?)",
                (
                    (run_id, offset, json.dumps(book, ensure_ascii=False))
                    for offset, book in enumerate(books, start=position)
                ),
            )
            await conn.commit()

    @staticmethod
    async def book_batch(run_id: str, position: int, size: int) -> list[dict[str, Any]]:
        rows = await MetadataAutomationStore.query(
            "SELECT book FROM metadata_run_books WHERE run_id=? AND position>=? ORDER BY position LIMIT ?",
            (run_id, position, size),
        )
        return [json.loads(row["book"]) for row in rows]

    @staticmethod
    async def schedule_auto(
        server: str, library_id: int, owner_id: int, config: str, now: float, interval: int,
        *, defer: float = 0,
    ) -> None:
        """Claim the observed schedule and enqueue it in the same transaction."""
        async with get_connection() as conn:
            claimed = await conn.execute(
                """UPDATE metadata_libraries SET next_due=?
                   WHERE server=? AND library_id=? AND owner_id=? AND config=? AND next_due<=?
                     AND json_extract(config,'$.autoEnabled')=1
                     AND EXISTS (SELECT 1 FROM metadata_accounts
                                 WHERE server=? AND user_id=? AND blocked_reason IS NULL)""",
                (now + (defer or interval), server, library_id, owner_id, config, now, server, owner_id),
            )
            if claimed.rowcount and not defer:
                await MetadataAutomationStore._enqueue_locked(conn, server, library_id, owner_id, "check", "auto")
            await conn.commit()

    @staticmethod
    async def finish_auto(
        run: dict[str, Any], config: str, result: dict[str, Any], base: int, quiet: bool,
    ) -> None:
        """Advance the idle interval only on a successful, uncancelled full scan."""
        key = (run["server"], run["library_id"], run["owner_id"])
        async with get_connection() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            delay = base
            if quiet:
                async with conn.execute(
                    """SELECT json_extract(result,'$.interval') AS interval,
                              json_extract(result,'$.catalogHash') AS catalog FROM metadata_runs
                       WHERE server=? AND library_id=? AND owner_id=? AND state='completed'
                       AND mode='check' AND requested_by='auto' ORDER BY updated_at DESC LIMIT 1""", key,
                ) as cursor:
                    last = await cursor.fetchone()
                if last and last["catalog"] and last["catalog"] == result.get("catalogHash"):
                    previous = int(last["interval"] or base)
                    delay = max(base, min(3600, 2 * max(base, previous)))
            result["interval"] = delay
            now = time.time()
            done = await conn.execute(
                """UPDATE metadata_runs SET state='completed',result=?,updated_at=?
                   WHERE id=? AND state='running' AND cancel_requested=0""",
                (json.dumps(result, ensure_ascii=False), now, run["id"]),
            )
            if done.rowcount:
                await conn.execute(
                    """UPDATE metadata_libraries SET next_due=? WHERE server=? AND library_id=?
                       AND owner_id=? AND config=? AND json_extract(config,'$.autoEnabled')=1""",
                    (now + delay, *key, config),
                )
            else:
                await conn.execute(
                    "UPDATE metadata_runs SET state='cancelled' WHERE id=? AND cancel_requested=1", (run["id"],)
                )
            await conn.commit()

    @staticmethod
    async def enqueue(server: str, library_id: int, owner_id: int, mode: str, requested_by: str) -> str:
        async with get_connection() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            run_id = await MetadataAutomationStore._enqueue_locked(
                conn, server, library_id, owner_id, mode, requested_by
            )
            await conn.commit()
            return run_id

    @staticmethod
    async def _enqueue_locked(
        conn: Connection, server: str, library_id: int, owner_id: int, mode: str, requested_by: str,
    ) -> str:
        async with conn.execute(
            "SELECT id, state FROM metadata_runs WHERE server=? AND library_id=? AND owner_id=? AND mode=? AND state IN ('queued','running') AND cancel_requested=0 ORDER BY created_at LIMIT 1",
            (server, library_id, owner_id, mode),
        ) as cursor:
            existing = await cursor.fetchone()
        if existing:
            if requested_by != "auto":
                if existing["state"] == "running":
                    await conn.execute("UPDATE metadata_runs SET followup=1,requested_by='manual' WHERE id=?", (existing["id"],))
                else:
                    await conn.execute("UPDATE metadata_runs SET available_at=0,requested_by='manual' WHERE id=?", (existing["id"],))
            return str(existing["id"])
        await MetadataAutomationStore.prune_run_history(conn, server, library_id, owner_id)
        run_id, now = str(uuid4()), time.time()
        await conn.execute(
            "INSERT INTO metadata_runs(id,server,library_id,owner_id,mode,requested_by,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
            (run_id, server, library_id, owner_id, mode, requested_by, now, now),
        )
        return run_id

    @staticmethod
    async def item(server: str, library_id: int, book_id: int) -> dict[str, Any]:
        rows = await MetadataAutomationStore.query(
            "SELECT * FROM metadata_items WHERE server=? AND library_id=? AND book_id=?", (server, library_id, book_id),
        )
        if not rows:
            return {"baseline": {}, "intent": {}, "observation": {}, "result": {}}
        row = rows[0]
        for key in ("baseline", "intent", "observation", "result"):
            row[key] = json.loads(row[key])
        return row

    @staticmethod
    async def save_item(server: str, library_id: int, book_id: int, file_id: int, item: dict[str, Any]) -> None:
        key = (server, library_id, book_id)
        baseline, intent, observation, result = (
            json.dumps(item.get(field, {}), ensure_ascii=False)
            for field in ("baseline", "intent", "observation", "result")
        )
        now = time.time()
        async with get_connection() as conn:
            await conn.execute(
                """INSERT INTO metadata_events(server,library_id,book_id,result,created_at)
                   SELECT ?,?,?,?,? WHERE NOT EXISTS (
                       SELECT 1 FROM metadata_items WHERE server=? AND library_id=? AND book_id=? AND result=?
                   )""",
                (*key, result, now, *key, result),
            )
            await conn.execute(
                """INSERT INTO metadata_items(server,library_id,book_id,file_id,baseline,intent,observation,result,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(server,library_id,book_id) DO UPDATE SET
                   file_id=excluded.file_id,baseline=excluded.baseline,intent=excluded.intent,
                   observation=excluded.observation,result=excluded.result,updated_at=excluded.updated_at
                   WHERE metadata_items.file_id != excluded.file_id OR metadata_items.baseline != excluded.baseline
                      OR metadata_items.intent != excluded.intent OR metadata_items.observation != excluded.observation
                      OR metadata_items.result != excluded.result""",
                (*key, file_id, baseline, intent, observation, result, now),
            )
            await conn.commit()
