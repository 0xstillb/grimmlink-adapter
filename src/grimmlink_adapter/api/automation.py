"""Authenticated operator endpoints for multi-library metadata runs."""

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from grimmlink_adapter.config import settings
from grimmlink_adapter.models.automation import (
    LibraryPolicy,
    MetadataRunRequest,
    ResolveMetadataConflict,
)
from grimmlink_adapter.official.client import OfficialGrimmoryClient
from grimmlink_adapter.performance import active_transfers, activity_rates
from grimmlink_adapter.security.auth_extractor import (
    ClientCredentials,
    get_adapter_session,
    require_v2_credentials,
)
from grimmlink_adapter.services.metadata_automation import (
    MetadataBlocked,
    check_storage,
    configured_root,
    metadata_automation,
    metadata_execution_lock,
    server_key,
)
from grimmlink_adapter.state.adapter_sessions import AdapterSession, AdapterSessionStore
from grimmlink_adapter.state.metadata_automation import MetadataAutomationStore as Store

router = APIRouter(prefix="/local/automation", tags=["Metadata automation"], dependencies=[Depends(require_v2_credentials)])


@router.get("/roots/{root_index}/folders")
async def browse_nas_folders(
    root_index: int, parent: str = Query(default=".", max_length=1024),
    session: tuple[str, AdapterSession] = Depends(get_adapter_session),
) -> dict[str, Any]:
    del session
    relative = Path(parent)
    if relative.is_absolute() or ".." in relative.parts:
        raise HTTPException(400, "Folder must stay within the NAS root")
    try:
        root = configured_root(root_index)
        folder = (root / relative).resolve(strict=True)
        if not folder.is_relative_to(root) or not folder.is_dir():
            raise HTTPException(400, "Folder must stay within the NAS root")
        children: list[str] = []
        truncated = False
        with os.scandir(folder) as entries:
            for entry in entries:
                if entry.name.startswith(".") or entry.name in {"@Recycle", "@__thumb"}:
                    continue
                if entry.is_dir(follow_symlinks=False):
                    children.append((folder / entry.name).relative_to(root).as_posix())
                    if len(children) > 1000:
                        children.pop()
                        truncated = True
                        break
    except MetadataBlocked as exc:
        raise HTTPException(422, str(exc)) from exc
    except OSError as exc:
        raise HTTPException(422, "NAS folder is unavailable") from exc
    return {"current": folder.relative_to(root).as_posix(), "folders": sorted(children, key=str.casefold), "truncated": truncated}


async def operator(session: tuple[str, AdapterSession] = Depends(get_adapter_session)) -> int:
    return session[1].user_id


async def owned(library_id: int, owner_id: int) -> dict[str, Any]:
    rows = await Store.query("SELECT * FROM metadata_libraries WHERE server=? AND library_id=? AND owner_id=?", (server_key(), library_id, owner_id))
    if not rows:
        raise HTTPException(404, "Library configuration not found for this account")
    return rows[0]


@router.get("/schedule")
async def schedule(response: Response, owner_id: int = Depends(operator)) -> dict[str, Any]:
    """One owner-scoped local status read for all visible rows. Never load book payloads."""
    response.headers["Cache-Control"] = "no-store"
    rows = await Store.query(
        """WITH ranked AS (
               SELECT library_id, id,
                      MAX(CASE WHEN state='completed' THEN updated_at END)
                        OVER (PARTITION BY library_id) AS lastCompleted,
                      ROW_NUMBER() OVER (PARTITION BY library_id ORDER BY
                        CASE state WHEN 'running' THEN 0 WHEN 'queued' THEN 1 ELSE 2 END,updated_at DESC) AS rank
               FROM metadata_runs WHERE server=? AND owner_id=?
           )
           SELECT l.library_id AS libraryId,
                  CASE WHEN json_extract(l.config,'$.autoEnabled')=1 THEN l.next_due END AS nextDue,
                  r.id AS runId,r.state,r.mode,latest.lastCompleted,
                  json_extract(r.result,'$.phase') AS phase,
                  json_extract(r.result,'$.position') AS position,
                  json_extract(r.result,'$.total') AS total,
                  COALESCE(json_extract(r.result,'$.counts.failed'),0)
                    + COALESCE(json_extract(r.result,'$.counts.blocked'),0)
                    + COALESCE(json_extract(r.result,'$.counts.needs_review'),0)
                    + COALESCE(json_extract(r.result,'$.counts.partial'),0) AS issues
           FROM metadata_libraries l LEFT JOIN ranked latest ON l.library_id=latest.library_id AND latest.rank=1
           LEFT JOIN metadata_runs r ON r.id=latest.id
           WHERE l.server=? AND l.owner_id=?""",
        (server_key(), owner_id, server_key(), owner_id),
    )
    queue = await Store.query(
        """SELECT COUNT(CASE WHEN u.state='pending' THEN 1 END) AS pending,
                  COUNT(CASE WHEN u.state IN ('failed','conflict') THEN 1 END) AS issues
           FROM paired_readers d JOIN reader_uploads u ON u.device=d.id
           WHERE d.server=? AND d.owner=? AND u.state IN ('pending','failed','conflict')""",
        (server_key(), owner_id),
    )
    return {
        "schedules": rows, "reader": {**queue[0], "active": active_transfers(owner_id)},
        "rates": activity_rates(owner_id),
    }


@router.get("/libraries")
async def libraries(response: Response, owner_id: int = Depends(operator), creds: ClientCredentials = Depends(require_v2_credentials)) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    async with OfficialGrimmoryClient() as client:
        upstream = await client.get_libraries(creds.bearer_token or "")
    policies = {row["library_id"]: row for row in await Store.query("SELECT * FROM metadata_libraries WHERE server=? AND owner_id=?", (server_key(), owner_id))}
    accounts = await Store.query("SELECT blocked_reason FROM metadata_accounts WHERE server=? AND user_id=?", (server_key(), owner_id))
    for library in upstream:
        row = policies.get(library["id"])
        library["policy"] = json.loads(row["config"]) if row else None
        library["nextDue"] = row["next_due"] if row and library["policy"]["autoEnabled"] else None
    return {"libraries": upstream, "roots": [{"index": index, "path": path} for index, path in enumerate(settings.METADATA_IMPORT_ROOTS)],
            "accountConnected": bool(accounts), "accountBlocked": accounts[0]["blocked_reason"] if accounts else None,
            "workerEnabled": settings.METADATA_WORKER_ENABLED}


@router.put("/account")
async def bind_account(owner_id: int = Depends(operator), creds: ClientCredentials = Depends(require_v2_credentials), session: tuple[str, AdapterSession] = Depends(get_adapter_session)) -> dict[str, str]:
    try:
        current = await AdapterSessionStore.get(session[0])
        await metadata_automation.bind_account(
            owner_id, creds.bearer_token or "",
            username=current.username if current and current.official_access_token else None,
            refresh_token=current.official_refresh_token if current and current.official_access_token else None,
        )
    except MetadataBlocked as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"status": "connected"}


@router.put("/libraries/{library_id}")
async def save_policy(library_id: int, policy: LibraryPolicy, owner_id: int = Depends(operator), creds: ClientCredentials = Depends(require_v2_credentials)) -> dict[str, Any]:
    async with OfficialGrimmoryClient() as client:
        library = await client.get_library(library_id, creds.bearer_token or "")
    paths = {path["id"] for path in library.get("paths", [])}
    if any(mapping.libraryPathId not in paths for mapping in policy.mappings):
        raise HTTPException(422, "Mapping does not belong to this library")
    for mapping in policy.mappings:
        if mapping.rootIndex >= len(settings.METADATA_IMPORT_ROOTS):
            raise HTTPException(422, "Adapter import root is no longer configured")
        mapping.rootPath = settings.METADATA_IMPORT_ROOTS[mapping.rootIndex]
    try:
        await asyncio.to_thread(check_storage, policy)
    except (OSError, MetadataBlocked) as exc:
        raise HTTPException(422, str(exc) if isinstance(exc, MetadataBlocked) else "storage_unavailable") from exc
    if policy.autoEnabled:
        if not settings.METADATA_WORKER_ENABLED or not settings.GRIMMORY_DB_ENABLED:
            raise HTTPException(422, "Enable the metadata worker and read-only identity database lookup first")
        try:
            await metadata_automation.bearer(owner_id)
        except MetadataBlocked as exc:
            raise HTTPException(422, str(exc)) from exc
    # Owner checks and update are serialized by a short SQLite transaction.
    from grimmlink_adapter.state.database import get_connection

    async with get_connection() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        async with conn.execute("SELECT owner_id,config FROM metadata_libraries WHERE server=? AND library_id=?", (server_key(), library_id)) as cursor:
            existing = await cursor.fetchone()
        if existing and existing["owner_id"] != owner_id:
            raise HTTPException(409, "This library is managed by another linked account")
        await conn.execute("""INSERT INTO metadata_libraries(server,library_id,owner_id,name,config,enrolled_at)
            VALUES(?,?,?,?,?,?) ON CONFLICT(server,library_id) DO UPDATE SET name=excluded.name,config=excluded.config,
            next_due=CASE WHEN config!=excluded.config THEN 0 ELSE next_due END""",
                           (server_key(), library_id, owner_id, library.get("name", str(library_id)), policy.model_dump_json(), time.time()))
        # Never resume a partially processed automatic snapshot under a new mapping or policy.
        if not policy.autoEnabled or (existing and existing["config"] != policy.model_dump_json()):
            await conn.execute(
                """UPDATE metadata_runs SET cancel_requested=1,followup=0,
                   state=CASE WHEN state='queued' THEN 'cancelled' ELSE state END
                   WHERE server=? AND library_id=? AND owner_id=? AND requested_by='auto'
                     AND state IN ('queued','running')""",
                (server_key(), library_id, owner_id),
            )
        await conn.commit()
    metadata_automation.wake.set()
    return {"status": "saved", "policy": policy.model_dump()}


@router.post("/runs", status_code=202)
async def start_runs(request: MetadataRunRequest, owner_id: int = Depends(operator), creds: ClientCredentials = Depends(require_v2_credentials)) -> dict[str, Any]:
    if not settings.METADATA_WORKER_ENABLED:
        raise HTTPException(409, "Metadata worker is disabled")
    # Validate all selected libraries before creating any runs. No implicit all-libraries authority.
    async with OfficialGrimmoryClient() as client:
        for library_id in set(request.libraryIds):
            await owned(library_id, owner_id)
            await client.get_library(library_id, creds.bearer_token or "")
    try:
        await metadata_automation.bearer(owner_id)
    except MetadataBlocked as exc:
        raise HTTPException(422, str(exc)) from exc
    runs = [await Store.enqueue(server_key(), library_id, owner_id, request.mode, "manual") for library_id in set(request.libraryIds)]
    metadata_automation.wake.set()
    return {"runIds": runs}


@router.get("/activity")
async def activity(
    response: Response, library_id: int, summary: bool = False, compact: bool = False,
    owner_id: int = Depends(operator), creds: ClientCredentials = Depends(require_v2_credentials),
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    await owned(library_id, owner_id)
    async with OfficialGrimmoryClient() as client:
        await client.get_library(library_id, creds.bearer_token or "")
    runs = await Store.query("SELECT id,mode,state,requested_by,created_at,updated_at,result,followup,available_at,attempts FROM metadata_runs WHERE server=? AND library_id=? AND owner_id=? ORDER BY created_at DESC LIMIT 20", (server_key(), library_id, owner_id))
    for run in runs:
        run["result"] = json.loads(run["result"])
        run["result"].pop("_bookIds", None)
    if summary:
        return {"runs": runs}
    if compact:
        items = await Store.query(
            """SELECT book_id,file_id,updated_at,
               json_object('title', substr(json_extract(result,'$.title'),1,512),
                           'state', json_extract(result,'$.state'),
                           'reason', json_extract(result,'$.reason'),
                           'cover', json_extract(result,'$.cover')) AS result
               FROM metadata_items WHERE server=? AND library_id=? AND is_present=1
               ORDER BY CASE WHEN json_extract(result,'$.state') IN ('failed','blocked','needs_review','partial')
                             THEN 0 ELSE 1 END, updated_at DESC LIMIT 200""",
            (server_key(), library_id),
        )
        events = await Store.query(
            """SELECT id,book_id,created_at,json_object('state', json_extract(result,'$.state')) AS result
               FROM metadata_events WHERE server=? AND library_id=? ORDER BY id DESC LIMIT 100""",
            (server_key(), library_id),
        )
        for row in [*items, *events]:
            row["result"] = json.loads(row["result"])
        return {"runs": runs, "items": items, "events": events}
    items = await Store.query("SELECT book_id,file_id,result,updated_at FROM metadata_items WHERE server=? AND library_id=? AND is_present=1 ORDER BY updated_at DESC LIMIT 200", (server_key(), library_id))
    events = await Store.query("SELECT id,book_id,result,created_at FROM metadata_events WHERE server=? AND library_id=? ORDER BY id DESC LIMIT 100", (server_key(), library_id))
    for row in [*items, *events]:
        row["result"] = json.loads(row["result"])
    return {"runs": runs, "items": items, "events": events}


@router.get("/libraries/{library_id}/books/{book_id}/activity")
async def book_activity(
    response: Response, library_id: int, book_id: int, owner_id: int = Depends(operator),
    creds: ClientCredentials = Depends(require_v2_credentials),
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    await owned(library_id, owner_id)
    async with OfficialGrimmoryClient() as client:
        await client.get_library(library_id, creds.bearer_token or "")
    rows = await Store.query(
        "SELECT result FROM metadata_items WHERE server=? AND library_id=? AND book_id=? AND is_present=1",
        (server_key(), library_id, book_id),
    )
    if not rows:
        raise HTTPException(404, "Book activity not found")
    return {"result": json.loads(rows[0]["result"])}


async def authorized_run(run_id: str, owner_id: int, creds: ClientCredentials) -> dict[str, Any]:
    rows = await Store.query("SELECT * FROM metadata_runs WHERE id=? AND server=? AND owner_id=?", (run_id, server_key(), owner_id))
    if not rows:
        raise HTTPException(404, "Run not found")
    run = rows[0]
    await owned(run["library_id"], owner_id)
    async with OfficialGrimmoryClient() as client:
        await client.get_library(run["library_id"], creds.bearer_token or "")
    return run


@router.get("/runs/{run_id}/results")
async def run_results(
    run_id: str, response: Response, offset: int = Query(default=0, ge=0),
    owner_id: int = Depends(operator), creds: ClientCredentials = Depends(require_v2_credentials),
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    run = await authorized_run(run_id, owner_id, creds)
    where = "run_id=? AND json_extract(result,'$.state') IN ('failed','blocked','needs_review','partial')"
    count = (await Store.query(f"SELECT COUNT(*) AS total FROM metadata_run_results WHERE {where}", (run_id,)))[0]["total"]
    items = await Store.query(f"SELECT book_id,result FROM metadata_run_results WHERE {where} ORDER BY book_id LIMIT 100 OFFSET ?", (run_id, offset))
    for item in items:
        item["result"] = json.loads(item["result"])
    progress = json.loads(run["result"])
    return {"items": items, "total": count, "historyComplete": progress.get("historyComplete", False)}


@router.post("/runs/{run_id}/retry", status_code=202)
async def retry_problem_books(
    run_id: str, owner_id: int = Depends(operator), creds: ClientCredentials = Depends(require_v2_credentials),
) -> dict[str, str]:
    if not settings.METADATA_WORKER_ENABLED:
        raise HTTPException(409, "Metadata worker is disabled")
    run = await authorized_run(run_id, owner_id, creds)
    if run["state"] in ("running", "queued"):
        raise HTTPException(409, "Wait for this run to finish")
    if not json.loads(run["result"]).get("historyComplete"):
        raise HTTPException(409, "Run history is incomplete")
    try:
        await metadata_automation.bearer(owner_id)
    except MetadataBlocked as exc:
        raise HTTPException(422, str(exc)) from exc
    retry_id = await Store.enqueue_retry(server_key(), run["library_id"], owner_id, run_id)
    if retry_id is None:
        raise HTTPException(409, "No problem books in this run")
    metadata_automation.wake.set()
    return {"runId": retry_id}


@router.post("/runs/{run_id}/stop")
async def stop_run(run_id: str, owner_id: int = Depends(operator)) -> dict[str, str]:
    rows = await Store.query("SELECT id FROM metadata_runs WHERE id=? AND server=? AND owner_id=?", (run_id, server_key(), owner_id))
    if not rows:
        raise HTTPException(404, "Run not found")
    await Store.execute("UPDATE metadata_runs SET cancel_requested=1,state=CASE WHEN state='queued' THEN 'cancelled' ELSE state END,followup=0 WHERE id=?", (run_id,))
    return {"status": "stop_requested"}


@router.post("/libraries/{library_id}/books/{book_id}/resolve")
async def resolve_conflict(library_id: int, book_id: int, request: ResolveMetadataConflict, owner_id: int = Depends(operator), creds: ClientCredentials = Depends(require_v2_credentials)) -> dict[str, Any]:
    await owned(library_id, owner_id)
    async with OfficialGrimmoryClient() as client:
        detail = await client.get_book_by_id(book_id, creds.bearer_token or "")
    if detail.get("libraryId") != library_id:
        raise HTTPException(409, "Book has moved libraries")
    async with metadata_execution_lock:
        item = await Store.item(server_key(), library_id, book_id)
        result = item["result"]
        conflicts = result.get("conflicts", {})
        if result.get("revision") != request.revision or not set(request.fields).issubset(conflicts):
            raise HTTPException(409, "Preview changed; refresh the activity before resolving")
        choices = item["observation"].setdefault("resolutions", {"revision": request.revision, "fields": {}})
        if choices["revision"] != request.revision:
            choices = {"revision": request.revision, "fields": {}}
            item["observation"]["resolutions"] = choices
        for field in request.fields:
            choices["fields"][field] = {"choice": request.choice, "before": conflicts[field]["grimmory"]}
        await Store.save_item(server_key(), library_id, book_id, item["file_id"], item)
    run_id = await Store.enqueue(server_key(), library_id, owner_id, "check", "manual")
    metadata_automation.wake.set()
    return {"runId": run_id}
