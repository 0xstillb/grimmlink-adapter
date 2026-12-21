"""Behavioral regression checks for NAS metadata planning, durability and access."""

import asyncio
import copy
import json
import time
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio

from grimmlink_adapter.config import settings
from grimmlink_adapter.models.automation import LibraryPolicy
from grimmlink_adapter.models.official import OfficialLoginResponse
from grimmlink_adapter.official.client import OfficialGrimmoryClient
from grimmlink_adapter.official.exceptions import (
    OfficialBadResponseError,
    OfficialTimeoutError,
    OfficialTransportError,
)
from grimmlink_adapter.security.auth_extractor import ClientCredentials, require_v2_credentials
from grimmlink_adapter.security.metadata_vault import metadata_cipher
from grimmlink_adapter.services.metadata_automation import (
    MetadataAutomation,
    MetadataBlocked,
    _is_transient_upstream_error,
    _upstream_retry_delay,
    check_storage,
    inspect_sources,
    mapped_book,
    pending_sources,
    remember_book_paths,
    server_key,
)
from grimmlink_adapter.services.metadata_planner import field_plan, read_source
from grimmlink_adapter.services.opf_ingestion import OPFIngestionService
from grimmlink_adapter.state.database import get_db_path, set_db_path
from grimmlink_adapter.state.metadata_automation import MetadataAutomationStore as Store
from grimmlink_adapter.state.migrations import apply_migrations


@pytest.mark.parametrize(
    "error",
    [
        OfficialTransportError("connection refused"),
        OfficialTimeoutError("upstream timed out"),
        OfficialBadResponseError("upstream unavailable", status_code=503),
        OfficialBadResponseError("rate limited", status_code=429),
        OfficialBadResponseError("internal error", status_code=500),
    ],
)
def test_metadata_worker_recognizes_transient_upstream_failures(error: Exception) -> None:
    assert _is_transient_upstream_error(error)


def test_metadata_worker_does_not_retry_permanent_upstream_response() -> None:
    assert not _is_transient_upstream_error(OfficialBadResponseError("bad request", status_code=400))


@pytest.mark.parametrize(
    ("attempts", "expected"),
    [(0, 30), (1, 60), (2, 120), (3, 240), (4, 480), (5, 900), (8, 900)],
)
def test_upstream_retry_delay_grows_and_is_capped(attempts: int, expected: int) -> None:
    assert _upstream_retry_delay(attempts) == expected


@pytest_asyncio.fixture
async def metadata_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    previous = get_db_path()
    set_db_path(tmp_path / "state.db")
    monkeypatch.setattr(settings, "GRIMMORY_BASE_URL", "http://metadata.test")
    monkeypatch.setattr(settings, "METADATA_KEY_FILE", str(tmp_path / "key"))
    await apply_migrations()
    yield tmp_path
    set_db_path(previous)


@pytest.mark.asyncio
async def test_parallel_first_use_waits_for_complete_vault_key(metadata_db, monkeypatch):
    import asyncio
    import threading

    from cryptography.fernet import Fernet

    started, release = threading.Event(), threading.Event()
    generate = Fernet.generate_key

    def slow_key():
        started.set()
        assert release.wait(timeout=5)
        return generate()

    monkeypatch.setattr(Fernet, "generate_key", slow_key)
    first = asyncio.create_task(asyncio.to_thread(metadata_cipher))
    try:
        assert await asyncio.to_thread(started.wait, 2)
        second = asyncio.create_task(asyncio.to_thread(metadata_cipher))
        await asyncio.wait([second], timeout=0.15)
    finally:
        release.set()
    writer, reader = await asyncio.gather(first, second)
    assert reader.decrypt(writer.encrypt(b"test")) == b"test"


def test_metadata_pacer_only_waits_for_cpu_pressure(monkeypatch):
    from types import SimpleNamespace

    from grimmlink_adapter import performance

    clock = SimpleNamespace(wall=0.0, cpu=0.0)
    monkeypatch.setattr(performance, "time", SimpleNamespace(
        monotonic=lambda: clock.wall, process_time=lambda: clock.cpu
    ))
    monkeypatch.setattr(settings, "METADATA_CPU_TARGET_PERCENT", 50)
    pacer = performance.MetadataPacer()
    clock.wall, clock.cpu = 1.0, 0.1
    assert pacer.delay() == 0
    clock.wall, clock.cpu = 1.1, 0.2
    assert pacer.delay() == pytest.approx(0.1)
    clock.wall, clock.cpu = 2, 1
    assert pacer.delay() == 0.25
    monkeypatch.setattr(settings, "METADATA_CPU_TARGET_PERCENT", 100)
    disabled = performance.MetadataPacer()
    clock.wall, clock.cpu = 3, 2
    assert disabled.delay() == 0


def test_field_policy_respects_manual_edits_locks_and_missing_values():
    result = field_plan(
        {"title": "Source", "authors": ["Author"], "publisher": "", "language": "th"},
        {"title": "Manual", "authors": ["Old"], "authorsLocked": True, "publisher": "Keep", "language": "en"},
        {"title": "Previously synced", "language": "en"},
        ["title", "authors", "publisher", "language"], "check",
    )
    assert result["changes"] == {"language": "th"}
    assert result["skipped"] == {"authors": "locked"}
    assert result["conflicts"]["title"]["grimmory"] == "Manual"


def test_backfill_missing_never_replaces_existing_fields():
    assert field_plan({"title": "New", "language": "th"}, {"title": "Keep"}, {}, ["title", "language"], "backfill_missing")["changes"] == {"language": "th"}


def test_generated_sidecars_do_not_feed_the_input_loop(tmp_path: Path):
    book = tmp_path / "Book.epub"
    book.write_bytes(b"book")
    sidecar = tmp_path / "Book.metadata.json"
    sidecar.write_text(json.dumps({"generatedBy": "grimmlink-adapter", "metadata": {"title": "Generated"}}))
    assert read_source(sidecar) is None
    sidecar.write_text(json.dumps({"metadata": {"title": "External"}}))
    parsed = read_source(sidecar)
    assert parsed is not None and parsed[0].metadata.title == "External"


def test_nas_marker_and_path_escape_are_required(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "METADATA_IMPORT_ROOTS", [str(tmp_path)])
    policy = LibraryPolicy(mappings=[{"libraryPathId": 11, "rootIndex": 0, "localSubpath": ".", "marker": ".nas"}])
    with pytest.raises(OSError):
        check_storage(policy)
    (tmp_path / ".nas").write_text("NAS mounted")
    check_storage(policy)
    policy.mappings[0].marker = "../outside"
    with pytest.raises(MetadataBlocked):
        check_storage(policy)


def test_library_subfolder_maps_only_its_own_books(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "METADATA_IMPORT_ROOTS", [str(tmp_path)])
    (tmp_path / ".nas").write_text("mounted")
    folder = tmp_path / "Books" / "MANGA_NC"
    folder.mkdir(parents=True)
    policy = LibraryPolicy(mappings=[{
        "libraryPathId": 4, "rootIndex": 0, "localSubpath": "Books/MANGA_NC", "marker": ".nas",
    }])
    roots = check_storage(policy)
    root, target = mapped_book(
        {"filePath": "/books/Books/MANGA_NC/Novel.epub"},
        {"libraryPathId": 4},
        {"paths": [{"id": 4, "path": "/books/Books/MANGA_NC"}]},
        policy, roots,
    )
    assert root == folder and target == folder / "Novel.epub"
    policy.mappings[0].localSubpath = None
    with pytest.raises(MetadataBlocked, match="library_folder_not_configured"):
        check_storage(policy)


def test_pending_sources_stays_in_library_subfolder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "METADATA_IMPORT_ROOTS", [str(tmp_path)])
    (tmp_path / ".nas").write_text("mounted")
    selected = tmp_path / "Books" / "MANGA_NC"
    unrelated = tmp_path / "@Recycle" / "Books" / "MANGA_NC"
    for folder in (selected, unrelated):
        folder.mkdir(parents=True)
        (folder / "Novel.epub").write_bytes(b"book")
        (folder / "Novel.opf").write_text("metadata")
    policy = LibraryPolicy(mappings=[{
        "libraryPathId": 4, "rootIndex": 0, "localSubpath": "Books/MANGA_NC", "marker": ".nas",
    }])
    assert pending_sources(set(), check_storage(policy), policy) == ["Novel.epub"]


@pytest.mark.asyncio
async def test_manual_scan_ignores_other_nas_folders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from types import SimpleNamespace

    from grimmlink_adapter.api import v2
    from grimmlink_adapter.performance import activity_rates

    selected = tmp_path / "Books" / "MANGA_NC"
    unrelated = tmp_path / "@Recycle" / "Books" / "MANGA_NC"
    for folder in (selected, unrelated):
        folder.mkdir(parents=True)
        (folder / "Novel [รักนี้ผีจัดให้].opf").write_text("metadata")
        (folder / "Novel [รักนี้ผีจัดให้].pdf").write_bytes(b"book")
    monkeypatch.setattr(settings, "METADATA_IMPORT_ROOTS", [str(tmp_path)])

    async def scoped_folders(*_args):
        return {0: {selected}}

    monkeypatch.setattr(v2, "_library_metadata_folders", scoped_folders)
    session = ("demo", SimpleNamespace(user_id=916))
    sources = await v2.list_metadata_sources(library_id=4, creds=None, session=session)
    assert activity_rates(916)["scan"] == .1
    assert [source["sourcePath"] for source in sources] == ["Books/MANGA_NC/Novel [รักนี้ผีจัดให้].opf"]
    assert sources[0]["bookCandidates"] == ["Books/MANGA_NC/Novel [รักนี้ผีจัดให้].pdf"]


@pytest.mark.asyncio
async def test_nas_folder_dropdown_browses_one_level_safely(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from fastapi import HTTPException

    from grimmlink_adapter.api.automation import browse_nas_folders

    (tmp_path / "Books" / "MANGA_NC").mkdir(parents=True)
    (tmp_path / "@Recycle").mkdir()
    monkeypatch.setattr(settings, "METADATA_IMPORT_ROOTS", [str(tmp_path)])
    root = await browse_nas_folders(root_index=0, parent=".", session=None)
    assert root["folders"] == ["Books"]
    books = await browse_nas_folders(root_index=0, parent="Books", session=None)
    assert books["folders"] == ["Books/MANGA_NC"]
    with pytest.raises(HTTPException) as error:
        await browse_nas_folders(root_index=0, parent="../outside", session=None)
    assert error.value.status_code == 400


@pytest.mark.asyncio
async def test_manual_enqueue_works_while_auto_is_active_and_deduplicates(metadata_db):
    first = await Store.enqueue(server_key(), 9, 1, "check", "auto")
    await Store.execute("UPDATE metadata_runs SET state='running' WHERE id=?", (first,))
    second = await Store.enqueue(server_key(), 9, 1, "check", "manual")
    third = await Store.enqueue(server_key(), 9, 1, "check", "manual")
    other = await Store.enqueue(server_key(), 10, 1, "check", "manual")
    assert first == second == third and other != first
    row = (await Store.query("SELECT followup FROM metadata_runs WHERE id=?", (first,)))[0]
    assert row["followup"] == 1


@pytest.mark.asyncio
async def test_vault_survives_reload_and_has_no_plaintext(metadata_db):
    encrypted = metadata_cipher().encrypt(b"a-private-token")
    assert b"a-private-token" not in encrypted
    assert metadata_cipher().decrypt(encrypted) == b"a-private-token"


@pytest.mark.asyncio
async def test_local_grimmory_login_connects_background_without_kosync(metadata_db, test_client, monkeypatch: pytest.MonkeyPatch):
    from grimmlink_adapter.state.adapter_sessions import AdapterSessionStore

    monkeypatch.setattr(OfficialGrimmoryClient, "login", AsyncMock(return_value=OfficialLoginResponse(
        token="web-access", refreshToken="web-refresh", userId=7, username="web-user",
    )))
    monkeypatch.setattr(OfficialGrimmoryClient, "get_current_user", AsyncMock(return_value={"id": 7, "username": "web-user"}))
    monkeypatch.setattr(OfficialGrimmoryClient, "get_libraries", AsyncMock(return_value=[]))
    base = "/api/grimmlink/v2"
    login = await test_client.post(base + "/local/auth/session", json={"username": "web-user", "password": "web-password"})
    assert login.status_code == 200
    token = login.json()["accessToken"]
    session = await AdapterSessionStore.get(token)
    assert session is not None and session.md5_key is None and session.scope == "metadata_ui"
    headers = {"Authorization": f"Bearer {token}"}
    libraries = await test_client.get(base + "/local/automation/libraries", headers=headers)
    assert libraries.status_code == 200
    reader_api = await test_client.get(base + "/books/resolve?hash=reader-hash", headers=headers)
    assert reader_api.status_code == 403
    bound = await test_client.put(base + "/local/automation/account", headers=headers)
    assert bound.status_code == 200
    encrypted = (await Store.query("SELECT encrypted_credentials FROM metadata_accounts WHERE user_id=7"))[0]["encrypted_credentials"]
    assert "web-refresh" not in encrypted
    saved = json.loads(metadata_cipher().decrypt(encrypted.encode()))
    assert saved == {"username": "web-user", "access": "web-access", "refresh": "web-refresh", "source": "direct"}
    assert (await test_client.delete(base + "/auth/session", headers=headers)).status_code == 204
    assert await AdapterSessionStore.get(token) is None


@pytest.mark.asyncio
async def test_local_ui_auto_session_uses_bound_account_and_cannot_access_reader_api(metadata_db, test_client, monkeypatch: pytest.MonkeyPatch):
    import grimmlink_adapter.api.v2 as v2_api
    from grimmlink_adapter.state.adapter_sessions import AdapterSessionStore

    encrypted = metadata_cipher().encrypt(json.dumps({
        "username": "background-user", "access": "stored-access", "refresh": "stored-refresh", "source": "direct",
    }).encode()).decode()
    await Store.execute(
        "INSERT INTO metadata_accounts(server,user_id,encrypted_credentials) VALUES(?,?,?)",
        (server_key(), 7, encrypted),
    )
    monkeypatch.setattr(v2_api.metadata_automation, "bearer", AsyncMock(return_value="fresh-access"))
    monkeypatch.setattr(OfficialGrimmoryClient, "get_current_user", AsyncMock(return_value={"id": 7, "username": "background-user"}))
    monkeypatch.setattr(OfficialGrimmoryClient, "get_libraries", AsyncMock(return_value=[]))

    base = "/api/grimmlink/v2"
    login = await test_client.post(base + "/local/auth/session/auto")
    assert login.status_code == 200
    token = login.json()["accessToken"]
    session = await AdapterSessionStore.get(token)
    assert session is not None and session.scope == "metadata_ui"
    headers = {"Authorization": f"Bearer {token}"}
    libraries = await test_client.get(base + "/local/automation/libraries", headers=headers)
    assert libraries.status_code == 200
    reader_api = await test_client.get(base + "/books/resolve?hash=reader-hash", headers=headers)
    assert reader_api.status_code == 403
    await AdapterSessionStore.revoke(token)


@pytest.mark.asyncio
async def test_linked_tokens_are_encrypted_and_legacy_rows_upgrade(metadata_db):
    from grimmlink_adapter.state.linked_accounts import LinkedAccount, LinkedAccountStore

    await LinkedAccountStore.put(LinkedAccount(server_key(), "1", "reader", "digest", "private-access", "private-refresh"))
    raw = (await Store.query("SELECT access_token,refresh_token FROM linked_accounts"))[0]
    assert "private-access" not in raw["access_token"] and "private-refresh" not in raw["refresh_token"]
    account = await LinkedAccountStore.get(server_key(), "1")
    assert account.access_token == "private-access" and account.refresh_token == "private-refresh"
    await Store.execute("UPDATE linked_accounts SET access_token='legacy-access',refresh_token='legacy-refresh'")
    await LinkedAccountStore.encrypt_existing()
    assert (await LinkedAccountStore.get(server_key(), "1")).access_token == "legacy-access"
    assert (await Store.query("SELECT access_token FROM linked_accounts"))[0]["access_token"].startswith("encrypted:v1:")


@pytest.mark.asyncio
async def test_reader_key_auto_links_to_same_bound_metadata_account(metadata_db, monkeypatch):
    from unittest.mock import AsyncMock

    from grimmlink_adapter.state.linked_accounts import LinkedAccountStore, digest_md5_key

    payload = {"username": "reader", "access": "fresh-access", "refresh": "fresh-refresh", "source": "direct"}
    encrypted = metadata_cipher().encrypt(json.dumps(payload).encode()).decode()
    await Store.execute(
        "INSERT INTO metadata_accounts(server,user_id,encrypted_credentials) VALUES(?,?,?)",
        (server_key(), 17, encrypted),
    )
    monkeypatch.setattr(MetadataAutomation, "bearer", AsyncMock(return_value="fresh-access"))
    monkeypatch.setattr(
        OfficialGrimmoryClient,
        "get_current_user",
        AsyncMock(return_value={"id": 17, "username": "reader"}),
    )

    linked_user = await MetadataAutomation().link_reader_account("reader", "verified-md5")

    assert linked_user == 17
    linked = await LinkedAccountStore.get(server_key(), "17")
    assert linked is not None
    assert linked.matches("reader", "verified-md5")
    assert linked.md5_key_digest == digest_md5_key("verified-md5")
    saved = await Store.query(
        "SELECT encrypted_credentials FROM metadata_accounts WHERE server=? AND user_id=?",
        (server_key(), 17),
    )
    upgraded = json.loads(metadata_cipher().decrypt(saved[0]["encrypted_credentials"].encode()))
    assert upgraded["source"] == "linked"


@pytest.mark.asyncio
async def test_reader_key_auto_link_requires_exact_metadata_username(metadata_db, monkeypatch):
    payload = {"username": "different-user", "access": "access", "refresh": "refresh", "source": "direct"}
    encrypted = metadata_cipher().encrypt(json.dumps(payload).encode()).decode()
    await Store.execute(
        "INSERT INTO metadata_accounts(server,user_id,encrypted_credentials) VALUES(?,?,?)",
        (server_key(), 17, encrypted),
    )

    linked_user = await MetadataAutomation().link_reader_account("reader", "verified-md5")

    assert linked_user is None
    assert await Store.query("SELECT user_id FROM linked_accounts") == []


@pytest.mark.asyncio
async def test_diagnostics_does_not_create_missing_state_database(metadata_db, monkeypatch: pytest.MonkeyPatch):
    from grimmlink_adapter.official.identity_lookup import GrimmoryIdentityLookup
    from grimmlink_adapter.services.diagnostics import collect_diagnostics

    absent = metadata_db / "absent.db"
    monkeypatch.setattr(settings, "SQLITE_DB_PATH", str(absent))
    monkeypatch.setattr(OfficialGrimmoryClient, "check_health", AsyncMock(return_value={"version": "mock"}))
    monkeypatch.setattr(GrimmoryIdentityLookup, "diagnose", AsyncMock(return_value={"name": "identity", "status": "info", "summary": "mock"}))
    report = await collect_diagnostics()
    assert report["security"]["secretsIncluded"] is False
    assert not absent.exists()


def test_readonly_nas_is_ready_for_api_only_metadata(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import os

    from grimmlink_adapter.services import diagnostics

    original_access = diagnostics.os.access
    monkeypatch.setattr(settings, "METADATA_IMPORT_ROOTS", [str(tmp_path)])
    monkeypatch.setattr(settings, "METADATA_INGESTION_MODE", "api_only")
    monkeypatch.setattr(settings, "METADATA_FALLBACK", "none")
    monkeypatch.setattr(diagnostics.os, "access", lambda path, mode: False if mode == os.W_OK else original_access(path, mode))
    assert diagnostics._check_metadata_roots()["status"] == "ok"
    monkeypatch.setattr(settings, "METADATA_INGESTION_MODE", "sidecar_only")
    assert diagnostics._check_metadata_roots()["status"] == "warning"


@pytest_asyncio.fixture
async def configured_book(metadata_db, monkeypatch: pytest.MonkeyPatch):
    root = metadata_db / "nas"
    root.mkdir()
    (root / ".nas").write_text("available")
    (root / "Book.epub").write_bytes(b"original ebook bytes")
    (root / "Book.opf").write_text('<package><metadata><title>Source title</title><language>th</language></metadata></package>')
    monkeypatch.setattr(settings, "METADATA_IMPORT_ROOTS", [str(root)])
    policy = LibraryPolicy(mappings=[{"libraryPathId": 11, "rootIndex": 0, "localSubpath": ".", "marker": ".nas"}])
    book = {"id": 12, "libraryId": 9, "libraryPath": {"id": 11}, "title": "Old title", "addedOn": "2099-01-01T00:00:00Z", "primaryFile": {"id": 13, "filePath": "/books/Book.epub", "fileName": "Book.epub"}, "metadata": {"title": "Old title", "language": "en", "allMetadataLocked": False}}
    library = {"id": 9, "paths": [{"id": 11, "path": "/books"}]}
    await Store.execute("INSERT INTO metadata_libraries(server,library_id,owner_id,name,config,enrolled_at) VALUES(?,?,?,?,?,?)", (server_key(), 9, 1, "Library", policy.model_dump_json(), time.time()))
    row = (await Store.query("SELECT * FROM metadata_libraries"))[0]
    client = AsyncMock(spec=OfficialGrimmoryClient)
    client.get_book_by_id.side_effect = lambda *args: copy.deepcopy(book)

    async def write_metadata(book_id, bearer, payload):
        book["metadata"].update({key: value for key, value in payload["metadata"].items() if key != "bookId"})
        return copy.deepcopy(book["metadata"])

    client.update_book_metadata.side_effect = write_metadata

    async def identity(self, *args):
        return {"book_id": 12, "book_file_id": 13}, copy.deepcopy(book)

    monkeypatch.setattr(OPFIngestionService, "_resolve_identity", identity)
    monkeypatch.setattr(OPFIngestionService, "_source_file_writes_disabled", AsyncMock(return_value=True))
    worker = MetadataAutomation()
    await worker.process(client, "token", row, policy, library, copy.deepcopy(book), "check")
    item = await Store.item(server_key(), 9, 12)
    item["observation"]["stable_since"] -= 40
    await Store.save_item(server_key(), 9, 12, 13, item)
    return worker, client, row, policy, library, book, root


@pytest.mark.asyncio
async def test_manual_run_without_auto_updates_and_verifies(configured_book):
    worker, client, row, policy, library, book, root = configured_book
    assert policy.autoEnabled is False
    state = await worker.process(client, "token", row, policy, library, copy.deepcopy(book), "check")
    assert state == "updated"
    assert book["metadata"]["title"] == "Source title"
    assert (root / "Book.epub").read_bytes() == b"original ebook bytes"
    item = await Store.item(server_key(), 9, 12)
    assert item["baseline"]["title"] == "Source title" and not item["intent"]
    reads = client.get_book_by_id.await_count
    await worker.process(client, "token", row, policy, library, copy.deepcopy(book), "check")
    assert client.update_book_metadata.await_count == 1
    assert client.get_book_by_id.await_count == reads


@pytest.mark.asyncio
async def test_preview_never_writes_metadata_or_adopts_baseline(configured_book):
    worker, client, row, policy, library, book, root = configured_book
    assert await worker.process(client, "token", row, policy, library, book, "preview") == "preview"
    client.update_book_metadata.assert_not_awaited()
    assert (await Store.item(server_key(), 9, 12))["baseline"] == {}


@pytest.mark.asyncio
async def test_unsafe_persistence_blocks_write(configured_book, monkeypatch: pytest.MonkeyPatch):
    worker, client, row, policy, library, book, root = configured_book
    monkeypatch.setattr(OPFIngestionService, "_source_file_writes_disabled", AsyncMock(return_value=False))
    with pytest.raises(MetadataBlocked, match="disable_grimmory"):
        await worker.process(client, "token", row, policy, library, book, "check")
    client.update_book_metadata.assert_not_awaited()


@pytest.mark.asyncio
async def test_source_change_preserves_manual_grimmory_change(configured_book):
    worker, client, row, policy, library, book, root = configured_book
    await worker.process(client, "token", row, policy, library, copy.deepcopy(book), "check")
    book["metadata"]["title"] = "User edit"
    (root / "Book.opf").write_text('<package><metadata><title>Changed source</title></metadata></package>')
    assert await worker.process(client, "token", row, policy, library, copy.deepcopy(book), "check") == "waiting_stable"
    item = await Store.item(server_key(), 9, 12)
    item["observation"]["stable_since"] -= 40
    await Store.save_item(server_key(), 9, 12, 13, item)
    assert await worker.process(client, "token", row, policy, library, copy.deepcopy(book), "check") == "needs_review"
    assert book["metadata"]["title"] == "User edit"
    assert client.update_book_metadata.await_count == 1


@pytest.mark.asyncio
async def test_interrupted_write_is_read_back_before_replay(configured_book):
    worker, client, row, policy, library, book, root = configured_book
    item = await Store.item(server_key(), 9, 12)
    item["intent"] = {"title": {"before": "Old title", "after": "Source title"}, "language": {"before": "en", "after": "th"}}
    book["metadata"].update(title="Source title", language="th")
    await Store.save_item(server_key(), 9, 12, 13, item)
    assert await worker.process(client, "token", row, policy, library, book, "check") == "in_sync"
    client.update_book_metadata.assert_not_awaited()
    assert not (await Store.item(server_key(), 9, 12))["intent"]


@pytest.mark.asyncio
async def test_discovery_reuses_only_page_roots_and_keeps_compact_keys(configured_book, monkeypatch):
    import grimmlink_adapter.services.metadata_automation as module

    _, _, _, policy, library, book, _ = configured_book
    roots = check_storage(policy)
    known: set[bytes] = set()
    calls = 0
    original = module.mapped_root

    def count(*args):
        nonlocal calls
        calls += 1
        return original(*args)

    monkeypatch.setattr(module, "mapped_root", count)
    page = [dict(book, primaryFile={"filePath": f"/books/{i}.epub"}) for i in range(100)]
    page.append(dict(book, primaryFile={"filePath": "/books/../outside.epub"}))
    remember_book_paths(known, page, library, policy, roots)
    assert calls == 1
    assert len(known) == 100 and all(isinstance(k, bytes) and len(k) == 16 for k in known)
    remember_book_paths(known, [book], library, policy, roots)
    assert calls == 2 and pending_sources(known, roots, policy) == []
    before = calls
    assert inspect_sources(book, library, policy, roots)["state"] == "ready"
    assert calls > before


@pytest.mark.asyncio
async def test_sources_wait_until_book_is_in_library(configured_book):
    worker, client, row, policy, library, book, root = configured_book
    roots = check_storage(policy)
    known: set[bytes] = set()
    assert pending_sources(known, roots, policy) == ["Book.epub"]
    remember_book_paths(known, [book], library, policy, roots)
    assert pending_sources(known, roots, policy) == []
    wrong = copy.deepcopy(book)
    wrong["primaryFile"]["filePath"] = "/elsewhere/Book.epub"
    with pytest.raises(ValueError):
        inspect_sources(wrong, library, policy)


def test_source_preference_uses_one_opf_then_json_fallback(tmp_path):
    import json

    from grimmlink_adapter.models.automation import LibraryPolicy

    book_path = tmp_path / "Book.pdf"
    book_path.write_bytes(b"pdf")
    (tmp_path / "Book.opf").write_text(
        '<package><metadata><title>OPF title</title></metadata></package>', encoding="utf-8",
    )
    if not (tmp_path / "Book.OPF").exists():
        (tmp_path / "Book.OPF").write_text(
            '<package><metadata><title>Second OPF title</title></metadata></package>', encoding="utf-8",
        )
    (tmp_path / "Book.metadata.json").write_text(
        json.dumps({"metadata": {"title": "JSON title"}}), encoding="utf-8",
    )
    policy = LibraryPolicy(mappings=[{"libraryPathId": 1, "rootIndex": 0, "localSubpath": ".", "marker": ".nas"}])
    book = {"id": 7, "libraryPath": {"id": 1}, "primaryFile": {"id": 8, "filePath": "/books/Book.pdf", "fileName": "Book.pdf"}}
    library = {"paths": [{"id": 1, "path": "/books"}]}

    selected = inspect_sources(book, library, policy, roots={0: tmp_path})

    assert Path(selected["source_path"]).name == "Book.opf"
    assert selected["source"]["title"] == "OPF title"

    (tmp_path / "Book.opf").write_text("malformed", encoding="utf-8")
    fallback = inspect_sources(book, library, policy, roots={0: tmp_path})
    assert Path(fallback["source_path"]).name == "Book.metadata.json"
    assert fallback["source"]["title"] == "JSON title"


def test_invalid_metadata_is_reported_instead_of_missing(tmp_path: Path):
    (tmp_path / "Book.pdf").write_bytes(b"pdf")
    (tmp_path / "Book.opf").write_text("not valid xml", encoding="utf-8")
    policy = LibraryPolicy(mappings=[{"libraryPathId": 1, "rootIndex": 0, "localSubpath": ".", "marker": ".nas"}])
    book = {"id": 7, "libraryPath": {"id": 1}, "primaryFile": {"id": 8, "filePath": "/books/Book.pdf", "fileName": "Book.pdf"}}
    library = {"paths": [{"id": 1, "path": "/books"}]}

    assert inspect_sources(book, library, policy, roots={0: tmp_path}) == {
        "state": "needs_review", "reason": "metadata_source_invalid",
    }


def test_missing_book_error_is_classified_without_leaking_path():
    from grimmlink_adapter.services.metadata_automation import metadata_failure_reason

    error = FileNotFoundError("/private/nas/secret-title.epub")
    assert metadata_failure_reason(error) == "book_file_not_found"


@pytest.mark.asyncio
async def test_partial_readback_keeps_unverified_intent(configured_book):
    worker, client, row, policy, library, book, root = configured_book

    async def partial_write(*args):
        book["metadata"]["language"] = "th"

    client.update_book_metadata.side_effect = partial_write
    assert await worker.process(client, "token", row, policy, library, copy.deepcopy(book), "check") == "partial"
    item = await Store.item(server_key(), 9, 12)
    assert "title" not in item["baseline"]
    assert item["baseline"]["language"] == "th"
    assert set(item["intent"]) == {"title"}


@pytest.mark.asyncio
async def test_preview_preserves_pending_write_and_baseline(configured_book):
    worker, client, row, policy, library, book, _ = configured_book
    item = await Store.item(server_key(), 9, 12)
    item["baseline"] = {"title": "Old title"}
    item["intent"] = {"title": {"before": "Old title", "after": "Source title"}}
    book["metadata"]["title"] = "Source title"
    await Store.save_item(server_key(), 9, 12, 13, item)
    assert await worker.process(client, "token", row, policy, library, book, "preview") == "preview"
    saved = await Store.item(server_key(), 9, 12)
    assert saved["intent"] == item["intent"]
    assert saved["baseline"] == item["baseline"]
    client.update_book_metadata.assert_not_awaited()


def staged_worker(configured_book, monkeypatch, books):
    import grimmlink_adapter.services.metadata_automation as module

    worker, client, _, _, library, _, _ = configured_book
    worker.bearer = AsyncMock(return_value="token")
    client.__aenter__.return_value = client
    client.get_library.return_value = library

    async def pages(*_):
        yield books

    client.iter_library_book_pages.side_effect = pages
    monkeypatch.setattr(module, "OfficialGrimmoryClient", lambda: client)
    return worker


@pytest.mark.asyncio
async def test_identity_timeout_resumes_same_book_without_rediscovery(configured_book, monkeypatch):
    from grimmlink_adapter.services.opf_ingestion import OPFIdentityError

    book = configured_book[5]
    worker = staged_worker(configured_book, monkeypatch, [book])
    run_id = await Store.enqueue(server_key(), 9, 1, "check", "manual")

    async def unavailable(*args):
        raise OPFIdentityError("unverified") from OfficialTimeoutError("timeout")

    with monkeypatch.context() as patch:
        patch.setattr(OPFIngestionService, "_resolve_identity", unavailable)
        await worker.run((await Store.query("SELECT * FROM metadata_runs WHERE id=?", (run_id,)))[0])
    run = (await Store.query("SELECT * FROM metadata_runs WHERE id=?", (run_id,)))[0]
    result = json.loads(run["result"])
    assert run["state"] == "queued" and run["available_at"] > time.time()
    assert result["phase"] == "processing" and result["position"] == 0
    assert result["reason"] == "grimmory_unavailable"
    assert not await Store.run_results(run_id)
    await worker.run(run)
    assert configured_book[1].iter_library_book_pages.call_count == 1
    assert (await Store.run_results(run_id))[0]["result"]["state"] == "updated"


@pytest.mark.asyncio
async def test_disabling_auto_during_scheduling_prevents_stale_run(configured_book, monkeypatch):
    worker, _, _, policy, _, _, _ = configured_book
    await Store.execute(
        "INSERT INTO metadata_accounts(server,user_id,encrypted_credentials) VALUES(?,1,'test')",
        (server_key(),),
    )
    enabled = policy.model_copy(update={"autoEnabled": True}).model_dump_json()
    await Store.execute("UPDATE metadata_libraries SET config=?", (enabled,))
    query = Store.query

    async def turn_off_after_read(sql, args=()):
        rows = await query(sql, args)
        if "FROM metadata_libraries AS library" in sql:
            assert rows
            await Store.execute("UPDATE metadata_libraries SET config=?", (policy.model_dump_json(),))
        return rows

    monkeypatch.setattr(Store, "query", staticmethod(turn_off_after_read))
    worker.run = AsyncMock()
    assert not await worker.tick()
    worker.run.assert_not_awaited()
    assert not await query("SELECT * FROM metadata_runs")
    assert (await query("SELECT next_due FROM metadata_libraries"))[0]["next_due"] == 0


@pytest.mark.asyncio
async def test_dashboard_assets_are_local_and_allowlisted(test_client):
    base = "/api/grimmlink/v2/local/"
    page = await test_client.get(base + "metadata")
    assert page.status_code == 200
    assert "assets/live.js" in page.text and "assets/dashboard.css" in page.text
    for name, mime in (
        ("live.js", "text/javascript"), ("dashboard.css", "text/css"),
        ("anton.woff2", "font/woff2"), ("noto-thai.woff2", "font/woff2"),
        ("noto-latin.woff2", "font/woff2"),
    ):
        response = await test_client.get(base + "assets/" + name)
        assert response.status_code == 200 and response.content
        assert response.headers["content-type"].startswith(mime)
    assert (await test_client.get(base + "assets/metadata.html")).status_code == 404
    assert (await test_client.get(base + "automation/schedule")).status_code == 401


@pytest.mark.asyncio
async def test_dashboard_rates_decay_and_never_cross_accounts(metadata_db, monkeypatch):
    from types import SimpleNamespace

    from fastapi import Response

    from grimmlink_adapter import performance
    from grimmlink_adapter.api.automation import schedule

    now = 100
    monkeypatch.setattr(performance, "time", SimpleNamespace(monotonic=lambda: now))
    performance.record_activity(907, scans=20)
    performance.record_activity(907, scans=1, syncs=2)
    now += 2
    performance.record_activity(907, writes=3)
    assert (await schedule(Response(), 907))["rates"] == {"scan": 2.1, "sync": .2, "write": .3}
    assert not any((await schedule(Response(), 908))["rates"].values())
    now += 8
    assert (await schedule(Response(), 907))["rates"] == {"scan": 0, "sync": 0, "write": .3}
    now += 2
    assert not any((await schedule(Response(), 907))["rates"].values())


@pytest.mark.asyncio
async def test_dashboard_counts_real_scan_and_verified_write_only_once(configured_book, monkeypatch):
    from grimmlink_adapter.performance import _activity, activity_rates

    _activity(1).clear()
    book = configured_book[5]
    book["metadata"].update(title=None, language=None)
    worker = staged_worker(configured_book, monkeypatch, [book])
    for mode in ("backfill_missing", "check"):
        run_id = await Store.enqueue(server_key(), 9, 1, mode, "manual")
        await worker.run((await Store.query("SELECT * FROM metadata_runs WHERE id=?", (run_id,)))[0])
    assert activity_rates(1) == {"scan": .2, "sync": .1, "write": .1}
    configured_book[1].update_book_metadata.assert_awaited_once()


@pytest.mark.asyncio
async def test_dashboard_activity_is_scoped_and_released_on_cancel(metadata_db):
    from fastapi import Response

    from grimmlink_adapter.api.automation import schedule
    from grimmlink_adapter.performance import reader_transfer

    await Store.execute("INSERT INTO paired_readers VALUES('test',?,1,'hash','reader',1,1)", (server_key(),))
    for index, state in enumerate(("pending", "failed", "conflict", "done")):
        await Store.execute(
            """INSERT INTO reader_uploads(device,op,kind,target,state,due,created)
               VALUES('test',?,'progress','book',?,0,0)""", (str(index), state),
        )
    with reader_transfer(1):
        with pytest.raises(asyncio.CancelledError), reader_transfer(1):
            assert (await schedule(Response(), 1))["reader"] == {"active": 2, "pending": 1, "issues": 2}
            assert (await schedule(Response(), 2))["reader"] == {"active": 0, "pending": 0, "issues": 0}
            raise asyncio.CancelledError
        assert (await schedule(Response(), 1))["reader"]["active"] == 1
    assert (await schedule(Response(), 1))["reader"]["active"] == 0


@pytest.mark.asyncio
async def test_auto_spaces_five_libraries_and_defers_for_active_reader(configured_book, monkeypatch):
    from fastapi import Response

    from grimmlink_adapter.api.automation import schedule

    worker, _, _, policy, *_ = configured_book
    assert policy.intervalSeconds == 900
    await Store.execute("INSERT INTO metadata_accounts(server,user_id,encrypted_credentials) VALUES(?,1,'test')",
                        (server_key(),))
    for library_id in range(10, 15):
        enabled = policy.model_copy(update={"autoEnabled": True}).model_dump_json()
        await Store.execute("INSERT INTO metadata_libraries VALUES(?,?,1,'test',?,0,0)",
                            (server_key(), library_id, enabled))
    worker.run = AsyncMock()
    monkeypatch.setattr("grimmlink_adapter.services.metadata_automation.reader_sync_active", lambda: True)
    assert not await worker.tick()
    worker.run.assert_not_awaited()
    rows = await Store.query("SELECT next_due FROM metadata_libraries WHERE next_due>0 ORDER BY next_due")
    assert len(rows) == 5
    assert all(b["next_due"] - a["next_due"] == 180 for a, b in zip(rows, rows[1:], strict=False))
    monkeypatch.setattr("grimmlink_adapter.services.metadata_automation.reader_sync_active", lambda: False)
    assert await worker.tick()
    assert worker.run.await_args.args[0]["library_id"] == 10
    snapshot = (await schedule(Response(), 1))["schedules"]
    assert len(snapshot) == 6
    assert [r["libraryId"] for r in snapshot if r["state"] == "queued"] == [10]
    assert not (await schedule(Response(), 2))["schedules"]


@pytest.mark.asyncio
async def test_auto_staggers_libraries_enabled_in_separate_requests(configured_book):
    worker, _, _, policy, *_ = configured_book
    await Store.execute("INSERT INTO metadata_accounts(server,user_id,encrypted_credentials) VALUES(?,1,'test')",
                        (server_key(),))
    policy.autoEnabled = True
    await Store.execute("UPDATE metadata_libraries SET config=?", (policy.model_dump_json(),))
    await worker.schedule_due(time.time())
    first = (await Store.query("SELECT created_at FROM metadata_runs"))[0]["created_at"]
    await Store.execute("INSERT INTO metadata_libraries VALUES(?,10,1,'test',?,0,0)",
                        (server_key(), policy.model_dump_json()))
    await worker.schedule_due(first + 1)
    assert len(await Store.query("SELECT id FROM metadata_runs")) == 1
    due = (await Store.query("SELECT next_due FROM metadata_libraries WHERE library_id=10"))[0]["next_due"]
    assert due == first + 60
    await worker.schedule_due(due)
    assert len(await Store.query("SELECT id FROM metadata_runs")) == 2


@pytest.mark.asyncio
async def test_auto_waits_for_streaming_download_and_recovers_from_disconnect(configured_book):
    from grimmlink_adapter.performance import RequestTimingMiddleware, reader_sync_active

    worker = configured_book[0]
    worker.run = AsyncMock()
    await Store.enqueue(server_key(), 9, 1, "check", "auto")
    streaming = asyncio.Event()

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"chunk", "more_body": True})
        streaming.set()
        await asyncio.Event().wait()

    scope = {"type": "http", "method": "GET", "path": "/api/grimmlink/v2/device/download/12"}
    task = asyncio.create_task(RequestTimingMiddleware(app)(scope, AsyncMock(), AsyncMock()))
    try:
        await asyncio.wait_for(streaming.wait(), 2)
        assert reader_sync_active()
        assert not await worker.tick()
        worker.run.assert_not_awaited()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not reader_sync_active()
    assert await worker.tick()
    worker.run.assert_awaited_once()


@pytest.mark.asyncio
async def test_idle_catalog_removal_and_return_trigger_new_check(configured_book, monkeypatch):
    _, _, _, policy, _, book, root = configured_book
    (root / "Book.opf").unlink()
    books = [book]
    worker = staged_worker(configured_book, monkeypatch, books)
    policy.autoEnabled = True
    await Store.execute("UPDATE metadata_libraries SET config=?", (policy.model_dump_json(),))

    async def interval():
        run_id = await Store.enqueue(server_key(), 9, 1, "check", "auto")
        await worker.run((await Store.query("SELECT * FROM metadata_runs WHERE id=?", (run_id,)))[0])
        row = (await Store.query("SELECT * FROM metadata_runs WHERE id=?", (run_id,)))[0]
        assert row["state"] == "completed", row["result"]
        return json.loads(row["result"])["interval"]

    assert await interval() == 900
    assert await interval() == 1800
    books.clear()
    assert await interval() == 900
    assert await interval() == 1800
    books.append(book)
    assert await interval() == 900


@pytest.mark.asyncio
async def test_auto_bulk_hits_preserve_history_and_read_only_changed_source(configured_book, monkeypatch):
    import grimmlink_adapter.services.metadata_automation as module

    _, _, _, policy, _, book, root = configured_book
    book["metadata"].update(title="Source title", language="th")
    books = [book]
    for number in (2, 3, 4):
        name = f"Other{number}.epub"
        (root / name).write_bytes(b"book")
        books.append(dict(book, id=number, primaryFile={"filePath": f"/books/{name}", "fileName": name, "id": number}))
    worker = staged_worker(configured_book, monkeypatch, books)
    policy.autoEnabled = True
    await Store.execute("UPDATE metadata_libraries SET config=?", (policy.model_dump_json(),))

    async def cycle():
        run_id = await Store.enqueue(server_key(), 9, 1, "check", "auto")
        await worker.run((await Store.query("SELECT * FROM metadata_runs WHERE id=?", (run_id,)))[0])
        run = (await Store.query("SELECT * FROM metadata_runs WHERE id=?", (run_id,)))[0]
        assert run["state"] == "completed", run["result"]
        assert len(await Store.run_results(run_id)) == len(books)
        result = json.loads(run["result"])
        assert result["position"] == result["checked"] == len(books)
        return result

    first = await cycle()
    write = AsyncMock(wraps=Store.record_run_batch)
    monkeypatch.setattr(Store, "record_run_batch", write)
    second = await cycle()
    assert second["unchanged"] == 4 and second["interval"] == 1800
    assert second["counts"] == first["counts"]
    assert second["missingMetadata"] == first["missingMetadata"]
    write.assert_awaited_once()
    source = root / "Other3.metadata.json"
    source.write_text('{"generatedBy":"grimmlink-adapter"}')
    calls = []
    parse = module.read_source

    def count(path):
        calls.append(path)
        return parse(path)

    monkeypatch.setattr(module, "read_source", count)
    changed = await cycle()
    assert changed["unchanged"] == 3 and changed["interval"] == 900
    assert calls == [source]


@pytest.mark.asyncio
async def test_idle_auto_uses_stamps_and_resets_on_sidecar_change(configured_book, monkeypatch):
    import grimmlink_adapter.services.metadata_automation as module

    _, client, _, policy, _, book, root = configured_book
    worker = staged_worker(configured_book, monkeypatch, [book])
    policy.autoEnabled = True
    await Store.execute("UPDATE metadata_libraries SET config=?", (policy.model_dump_json(),))
    book["metadata"].update(title="Source title", language="th")

    async def cycle():
        run_id = await Store.enqueue(server_key(), 9, 1, "check", "auto")
        await worker.run((await Store.query("SELECT * FROM metadata_runs WHERE id=?", (run_id,)))[0])
        run = (await Store.query("SELECT * FROM metadata_runs WHERE id=?", (run_id,)))[0]
        assert run["state"] == "completed", run["result"]
        result = json.loads(run["result"])
        due = (await Store.query("SELECT next_due FROM metadata_libraries"))[0]["next_due"]
        assert abs(due - run["updated_at"] - result["interval"]) < 1
        return result

    assert (await cycle())["interval"] == 900
    parse = module.read_source
    calls = []

    def count(path):
        calls.append(path)
        return parse(path)

    monkeypatch.setattr(module, "read_source", count)
    for expected in (1800, 3600, 3600):
        result = await cycle()
        assert result["interval"] == expected and result["unchanged"] == 1
    assert not calls
    (root / "Book.opf").unlink()
    assert (await cycle())["interval"] == 900
    (root / "Book.metadata.json").write_text('{"generatedBy":"grimmlink-adapter"}')
    assert (await cycle())["interval"] == 900
    assert calls == [root / "Book.metadata.json"]
    client.update_book_metadata.assert_not_awaited()


@pytest.mark.asyncio
async def test_auto_revalidates_stale_stamps_and_outstanding_writes(configured_book, monkeypatch):
    import grimmlink_adapter.services.metadata_automation as module

    worker, client, row, policy, library, book, root = configured_book
    book["metadata"].update(title="Source title", language="th")
    roots = check_storage(policy)
    async def check():
        return await worker.process(client, "token", row, policy, library, book, "check", roots=roots, scan={})

    assert await check() == "in_sync"
    calls = []
    parse = module.read_source
    def count(path):
        calls.append(path)
        return parse(path)
    monkeypatch.setattr(module, "read_source", count)
    for reason in ("expired", "intent", "policy"):
        item = await Store.item(server_key(), 9, 12)
        if reason == "expired":
            item["observation"]["scan_at"] -= 86401
        elif reason == "intent":
            item["intent"] = {"title": {"before": "Old title", "after": "Source title"}}
        else:
            policy.fields = ["title"]
        await Store.save_item(server_key(), 9, 12, 13, item)
        await check()
        assert calls == [root / "Book.opf"]
        calls.clear()
        assert not (await Store.item(server_key(), 9, 12))["intent"]
    client.update_book_metadata.assert_not_awaited()


@pytest.mark.asyncio
async def test_auto_tick_deduplicates_and_preserves_manual_priority(configured_book):
    worker, _, _, policy, _, _, _ = configured_book
    await Store.execute(
        "INSERT INTO metadata_accounts(server,user_id,encrypted_credentials) VALUES(?,1,'test')",
        (server_key(),),
    )
    enabled = policy.model_copy(update={"autoEnabled": True}).model_dump_json()
    await Store.execute("UPDATE metadata_libraries SET config=?", (enabled,))
    manual = await Store.enqueue(server_key(), 9, 1, "check", "manual")
    worker.run = AsyncMock()
    assert await worker.tick()
    rows = await Store.query("SELECT id,requested_by FROM metadata_runs")
    assert rows == [{"id": manual, "requested_by": "manual"}]
    due = (await Store.query("SELECT next_due FROM metadata_libraries"))[0]["next_due"]
    assert due > time.time() + policy.intervalSeconds - 5
    await Store.execute("UPDATE metadata_runs SET state='completed'")
    assert not await worker.tick()
    await Store.execute("UPDATE metadata_libraries SET next_due=0")
    assert await worker.tick()
    assert worker.run.await_args.args[0]["requested_by"] == "auto"


@pytest.mark.asyncio
async def test_auto_claim_rolls_back_if_enqueue_fails(configured_book, monkeypatch):
    worker, _, _, policy, _, _, _ = configured_book
    await Store.execute(
        "INSERT INTO metadata_accounts(server,user_id,encrypted_credentials) VALUES(?,1,'test')",
        (server_key(),),
    )
    enabled = policy.model_copy(update={"autoEnabled": True}).model_dump_json()
    await Store.execute("UPDATE metadata_libraries SET config=?", (enabled,))
    with monkeypatch.context() as patch:
        patch.setattr(Store, "_enqueue_locked", AsyncMock(side_effect=RuntimeError("interrupted")))
        with pytest.raises(RuntimeError, match="interrupted"):
            await worker.tick()
    assert (await Store.query("SELECT next_due FROM metadata_libraries"))[0]["next_due"] == 0
    worker.run = AsyncMock()
    assert await worker.tick()
    assert len(await Store.query("SELECT id FROM metadata_runs")) == 1


@pytest.mark.asyncio
async def test_disable_auto_cancels_only_matching_automatic_work(configured_book, monkeypatch):
    from grimmlink_adapter.api.automation import save_policy

    _, _, _, policy, library, _, _ = configured_book
    monkeypatch.setattr(OfficialGrimmoryClient, "get_library", AsyncMock(return_value=library))
    auto = await Store.enqueue(server_key(), 9, 1, "check", "auto")
    manual = await Store.enqueue(server_key(), 9, 1, "preview", "manual")
    other = await Store.enqueue(server_key(), 9, 2, "check", "auto")
    await save_policy(9, policy, 1, ClientCredentials(bearer_token="token"))
    states = {r["id"]: r["state"] for r in await Store.query("SELECT id,state FROM metadata_runs")}
    assert states == {auto: "cancelled", manual: "queued", other: "queued"}


@pytest.mark.asyncio
async def test_restart_retains_stop_request_and_other_servers(metadata_db, monkeypatch):
    monkeypatch.setattr(settings, "METADATA_WORKER_ENABLED", False)
    stopped = await Store.enqueue(server_key(), 9, 1, "check", "manual")
    other = await Store.enqueue("https://other.test", 9, 1, "check", "manual")
    await Store.execute("UPDATE metadata_runs SET state='running',cancel_requested=1")
    await Store.add_book_page(stopped, 0, [{"id": 12}])
    await Store.add_book_page(other, 0, [{"id": 13}])
    worker = MetadataAutomation()
    await worker.start()
    states = {r["id"]: r["state"] for r in await Store.query("SELECT id,state FROM metadata_runs")}
    assert states == {stopped: "cancelled", other: "running"}
    assert not await Store.book_batch(stopped, 0, 1)
    assert await Store.book_batch(other, 0, 1) == [{"id": 13}]


@pytest.mark.asyncio
async def test_auto_batch_yields_to_reader_queue_and_resumes(configured_book, monkeypatch):
    worker = staged_worker(configured_book, monkeypatch, [{"id": i} for i in range(1, 10)])
    worker.process = AsyncMock(return_value="in_sync")
    await Store.execute("INSERT INTO paired_readers VALUES('test',?,1,'hash','reader',1,1)", (server_key(),))
    await Store.execute("""INSERT INTO reader_uploads(device,op,kind,target,due,created)
                         VALUES('test','op','progress','book',0,0)""")
    run_id = await Store.enqueue(server_key(), 9, 1, "check", "auto")
    await worker.run((await Store.query("SELECT * FROM metadata_runs WHERE id=?", (run_id,)))[0])
    run = (await Store.query("SELECT * FROM metadata_runs WHERE id=?", (run_id,)))[0]
    assert run["state"] == "queued" and json.loads(run["result"])["position"] == 5
    await Store.execute("UPDATE reader_uploads SET state='done'")
    await worker.run(run)
    assert [call.args[5]["id"] for call in worker.process.await_args_list] == list(range(1, 10))
    assert configured_book[1].iter_library_book_pages.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("requester", ["manual", "auto"])
async def test_batch_deadline_yields_only_after_committed_book(configured_book, monkeypatch, requester):
    from types import SimpleNamespace

    import grimmlink_adapter.services.metadata_automation as module

    worker = staged_worker(configured_book, monkeypatch, [{"id": 1}, {"id": 2}])
    clock = SimpleNamespace(time=time.time, monotonic=lambda: 0.0)
    monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(settings, "METADATA_BATCH_SECONDS", 2.0)

    async def slow_book(*args, **kwargs):
        clock.monotonic = lambda: 3.0
        return "in_sync"

    async def slow_cache_miss(*args):
        clock.monotonic = lambda: 3.0
        return 0

    worker.unchanged_prefix = AsyncMock(side_effect=slow_cache_miss)
    worker.process = AsyncMock(side_effect=slow_book)
    run_id = await Store.enqueue(server_key(), 9, 1, "check", requester)
    await worker.run((await Store.query("SELECT * FROM metadata_runs WHERE id=?", (run_id,)))[0])
    run = (await Store.query("SELECT * FROM metadata_runs WHERE id=?", (run_id,)))[0]
    assert run["state"] == "queued" and json.loads(run["result"])["position"] == 1
    assert [r["book_id"] for r in await Store.run_results(run_id)] == [1]
    await worker.run(run)
    assert [r["book_id"] for r in await Store.run_results(run_id)] == [1, 2]


@pytest.mark.asyncio
async def test_worker_yields_between_libraries_and_honors_stop(configured_book, monkeypatch: pytest.MonkeyPatch):
    import grimmlink_adapter.services.metadata_automation as module

    worker, client, row, policy, library, book, root = configured_book
    worker.bearer = AsyncMock(return_value="token")
    worker.process = AsyncMock(return_value="in_sync")
    client.__aenter__.return_value = client
    client.get_library.return_value = library
    async def pages(*_):
        yield [{"id": value, "libraryId": 9} for value in range(1, 26)]

    client.iter_library_book_pages.side_effect = pages
    monkeypatch.setattr(module, "OfficialGrimmoryClient", lambda: client)
    first = await Store.enqueue(server_key(), 9, 1, "check", "manual")
    second = await Store.enqueue(server_key(), 10, 1, "check", "manual")
    run = (await Store.query("SELECT * FROM metadata_runs WHERE id=?", (first,)))[0]
    await worker.run(run)
    assert worker.process.await_count == 20
    client.get_book_by_id.assert_not_awaited()
    assert len(await Store.book_batch(first, 20, 20)) == 5
    queued = await Store.query("SELECT * FROM metadata_runs WHERE state='queued' ORDER BY updated_at")
    assert queued[0]["id"] == second
    await Store.execute("UPDATE metadata_runs SET cancel_requested=1 WHERE id=?", (first,))
    await worker.run((await Store.query("SELECT * FROM metadata_runs WHERE id=?", (first,)))[0])
    assert (await Store.query("SELECT state FROM metadata_runs WHERE id=?", (first,)))[0]["state"] == "cancelled"
    assert worker.process.await_count == 20
    assert not await Store.book_batch(first, 0, 20)


@pytest.mark.asyncio
async def test_worker_resumes_staged_books_after_restart(configured_book, monkeypatch: pytest.MonkeyPatch):
    import grimmlink_adapter.services.metadata_automation as module

    worker, client, _, _, library, _, _ = configured_book
    worker.bearer = AsyncMock(return_value="token")
    worker.process = AsyncMock(return_value="no_source")
    client.__aenter__.return_value = client
    client.get_library.return_value = library
    monkeypatch.setattr(module, "OfficialGrimmoryClient", lambda: client)
    run_id = await Store.enqueue(server_key(), 9, 1, "check", "manual")
    await Store.add_book_page(run_id, 0, [{"id": 12, "libraryId": 9}, {"id": 13, "libraryId": 9, "title": "Missing metadata book"}])
    progress = {"checked": 1, "total": 2, "position": 1, "phase": "processing", "counts": {"no_source": 1}}
    await Store.execute("UPDATE metadata_runs SET result=? WHERE id=?", (json.dumps(progress), run_id))
    await worker.run((await Store.query("SELECT * FROM metadata_runs WHERE id=?", (run_id,)))[0])
    worker.process.assert_awaited_once()
    assert worker.process.await_args.args[5]["id"] == 13
    client.iter_library_book_pages.assert_not_called()
    final = (await Store.query("SELECT state,result FROM metadata_runs WHERE id=?", (run_id,)))[0]
    assert final["state"] == "completed"
    assert json.loads(final["result"])["checked"] == 2
    assert json.loads(final["result"])["missingMetadata"] == [{"bookId": 13, "title": "Missing metadata book"}]
    assert not await Store.book_batch(run_id, 0, 20)


@pytest.mark.asyncio
async def test_restart_recovers_running_queue_without_discarding_intent(metadata_db, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "METADATA_WORKER_ENABLED", False)
    run_id = await Store.enqueue(server_key(), 9, 1, "check", "manual")
    await Store.execute("UPDATE metadata_runs SET state='running' WHERE id=?", (run_id,))
    await Store.save_item(server_key(), 9, 12, 13, {"intent": {"title": {"before": "old", "after": "new"}}})
    worker = MetadataAutomation()
    await worker.start()
    assert (await Store.query("SELECT state FROM metadata_runs WHERE id=?", (run_id,)))[0]["state"] == "queued"
    assert (await Store.item(server_key(), 9, 12))["intent"]["title"]["after"] == "new"
    await worker.stop()


@pytest.mark.asyncio
async def test_library_api_never_reveals_other_owners_activity(metadata_db, test_client):
    from grimmlink_adapter.api.automation import operator

    test_client._transport.app.dependency_overrides[operator] = lambda: 2
    test_client._transport.app.dependency_overrides[require_v2_credentials] = lambda: ClientCredentials(bearer_token="token")
    await Store.execute("INSERT INTO metadata_libraries VALUES(?,?,?,?,?,?,?)", (server_key(), 9, 1, "Private", "{}", 0, time.time()))
    try:
        response = await test_client.get("/api/grimmlink/v2/local/automation/activity?library_id=9")
        assert response.status_code == 404
    finally:
        test_client._transport.app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_paginated_library_uses_grimmory_metadata_title():
    def handle(_request):
        return httpx.Response(200, json={
            "content": [{"id": 28, "libraryId": 4, "metadata": {"title": "Real book title"},
                         "primaryFile": {"id": 29, "filePath": "/books/Book.epub", "fileName": "Book.epub"}}],
            "page": {"totalElements": 1},
        })

    async with httpx.AsyncClient(base_url="http://metadata.test", transport=httpx.MockTransport(handle)) as transport:
        async with OfficialGrimmoryClient(base_url="http://metadata.test", client=transport) as client:
            books = await client.get_library_books(4, "token")
    assert books[0]["title"] == "Real book title"


@pytest.mark.asyncio
async def test_paginated_library_rejects_duplicate_or_incomplete_snapshot():
    calls = []

    def handle(request):
        calls.append(str(request.url))
        return httpx.Response(200, json={"content": [{"id": 1, "libraryId": 9}], "page": {"totalElements": 2}, "links": [{"rel": ["next"], "href": "https://other-host.invalid/api/v1/books/page?cursor=next"}]})

    async with httpx.AsyncClient(base_url="http://metadata.test", transport=httpx.MockTransport(handle)) as transport:
        async with OfficialGrimmoryClient(base_url="http://metadata.test", client=transport) as client:
            with pytest.raises(OfficialBadResponseError):
                await client.get_library_books(9, "token")
    assert len(calls) == 2 and all(url.startswith("http://metadata.test/") for url in calls)


@pytest.mark.asyncio
async def test_incomplete_discovery_does_not_apply_staged_books(configured_book, monkeypatch: pytest.MonkeyPatch):
    import grimmlink_adapter.services.metadata_automation as module

    worker, client, _, _, library, book, _ = configured_book
    worker.bearer = AsyncMock(return_value="token")
    worker.process = AsyncMock()
    await Store.save_item(server_key(), 9, 99, 100, {"result": {"state": "failed", "title": "Previous"}})
    client.__aenter__.return_value = client
    client.get_library.return_value = library

    async def incomplete(*_):
        yield [book]
        raise OfficialBadResponseError("Incomplete library snapshot")

    client.iter_library_book_pages.side_effect = incomplete
    monkeypatch.setattr(module, "OfficialGrimmoryClient", lambda: client)
    run_id = await Store.enqueue(server_key(), 9, 1, "check", "manual")
    await worker.run((await Store.query("SELECT * FROM metadata_runs WHERE id=?", (run_id,)))[0])
    worker.process.assert_not_awaited()
    assert not await Store.book_batch(run_id, 0, 20)
    assert (await Store.query("SELECT state FROM metadata_runs WHERE id=?", (run_id,)))[0]["state"] == "failed"
    assert (await Store.item(server_key(), 9, 99))["is_present"] == 1


@pytest.mark.asyncio
async def test_complete_catalog_hides_removed_books_preserves_history_and_restores_reappeared(
    configured_book, test_client, monkeypatch: pytest.MonkeyPatch,
):
    import grimmlink_adapter.services.metadata_automation as module
    from grimmlink_adapter.api.automation import operator

    worker, client, _, _, library, book, _ = configured_book
    worker.bearer = AsyncMock(return_value="token")
    worker.process = AsyncMock(return_value="in_sync")
    client.__aenter__.return_value = client
    client.get_library.return_value = library
    pages_now = [[book]]
    async def pages(*_):
        for page in pages_now:
            yield page
    client.iter_library_book_pages.side_effect = pages
    monkeypatch.setattr(module, "OfficialGrimmoryClient", lambda: client)
    monkeypatch.setattr(OfficialGrimmoryClient, "get_library", AsyncMock(return_value=library))
    await Store.save_item(server_key(), 9, 12, 13, {"result": {"state": "failed", "title": "Present"}})
    old = {"baseline": {"title": "old"}, "intent": {"title": {"before": "old", "after": "new"}}, "result": {"state": "failed", "title": "Removed"}}
    await Store.save_item(server_key(), 9, 99, 100, old)
    await Store.save_item(server_key(), 10, 98, 101, {"result": {"state": "failed", "title": "Other library"}})
    previous = await Store.enqueue(server_key(), 9, 1, "check", "manual")
    await Store.record_run_book(previous, 99, old["result"], {"checked": 1})
    await Store.execute("UPDATE metadata_runs SET state='completed' WHERE id=?", (previous,))
    run_id = await Store.enqueue(server_key(), 9, 1, "check", "manual")
    await worker.run((await Store.query("SELECT * FROM metadata_runs WHERE id=?", (run_id,)))[0])
    item = await Store.item(server_key(), 9, 99)
    assert item["is_present"] == 0 and item["baseline"] == old["baseline"] and item["intent"] == old["intent"]
    assert (await Store.item(server_key(), 10, 98))["is_present"] == 1
    assert (await Store.run_results(previous))[0]["book_id"] == 99
    overrides = test_client._transport.app.dependency_overrides
    overrides[operator] = lambda: 1
    overrides[require_v2_credentials] = lambda: ClientCredentials(bearer_token="token")
    try:
        base = "/api/grimmlink/v2/local/automation/activity?library_id=9"
        for suffix in ("", "&compact=true"):
            response = await test_client.get(base + suffix)
            assert response.status_code == 200
            assert {row["book_id"] for row in response.json()["items"]} == {12}
    finally:
        overrides.clear()
    pages_now[:] = [[book, {"id": 99, "libraryId": 9, "title": "Returned"}]]
    next_run = await Store.enqueue(server_key(), 9, 1, "check", "manual")
    await worker.run((await Store.query("SELECT * FROM metadata_runs WHERE id=?", (next_run,)))[0])
    assert (await Store.item(server_key(), 9, 99))["is_present"] == 1


@pytest.mark.asyncio
async def test_cancelled_catalog_discovery_preserves_visible_items(configured_book, monkeypatch: pytest.MonkeyPatch):
    import grimmlink_adapter.services.metadata_automation as module

    worker, client, _, _, library, book, _ = configured_book
    worker.bearer = AsyncMock(return_value="token")
    client.__aenter__.return_value = client
    client.get_library.return_value = library
    await Store.save_item(server_key(), 9, 99, 100, {"result": {"state": "failed", "title": "Previous"}})
    run_id = await Store.enqueue(server_key(), 9, 1, "check", "manual")
    async def pages(*_):
        yield [book]
        await Store.execute("UPDATE metadata_runs SET cancel_requested=1 WHERE id=?", (run_id,))
    client.iter_library_book_pages.side_effect = pages
    monkeypatch.setattr(module, "OfficialGrimmoryClient", lambda: client)
    await worker.run((await Store.query("SELECT * FROM metadata_runs WHERE id=?", (run_id,)))[0])
    assert (await Store.item(server_key(), 9, 99))["is_present"] == 1


@pytest.mark.asyncio
async def test_empty_complete_catalog_hides_old_items_without_deleting_them(configured_book, monkeypatch: pytest.MonkeyPatch):
    import grimmlink_adapter.services.metadata_automation as module

    worker, client, _, _, library, _, _ = configured_book
    worker.bearer = AsyncMock(return_value="token")
    worker.process = AsyncMock()
    client.__aenter__.return_value = client
    client.get_library.return_value = library
    async def pages(*_):
        yield []
    client.iter_library_book_pages.side_effect = pages
    monkeypatch.setattr(module, "OfficialGrimmoryClient", lambda: client)
    await Store.save_item(server_key(), 9, 99, 100, {"result": {"state": "failed", "title": "Removed"}})
    run_id = await Store.enqueue(server_key(), 9, 1, "check", "manual")
    await worker.run((await Store.query("SELECT * FROM metadata_runs WHERE id=?", (run_id,)))[0])
    worker.process.assert_not_awaited()
    assert (await Store.item(server_key(), 9, 99))["is_present"] == 0
    assert (await Store.item(server_key(), 9, 99))["result"]["title"] == "Removed"


@pytest.mark.asyncio
async def test_activity_summary_and_compact_defer_large_diffs(configured_book, test_client, monkeypatch: pytest.MonkeyPatch):
    from grimmlink_adapter.api.automation import operator

    _, _, _, _, library, _, _ = configured_book
    monkeypatch.setattr(OfficialGrimmoryClient, "get_library", AsyncMock(return_value=library))
    overrides = test_client._transport.app.dependency_overrides
    overrides[operator] = lambda: 1
    overrides[require_v2_credentials] = lambda: ClientCredentials(bearer_token="token")
    result = {"state": "needs_review", "title": "Book", "conflicts": {"description": {"source": "a" * 50_000}}}
    await Store.save_item(server_key(), 9, 12, 13, {"result": result})
    base = "/api/grimmlink/v2/local/automation"
    try:
        summary = await test_client.get(base + "/activity?library_id=9&summary=true")
        assert summary.status_code == 200 and set(summary.json()) == {"runs"}
        compact = await test_client.get(base + "/activity?library_id=9&compact=true")
        assert compact.status_code == 200 and len(compact.content) < 1_000
        assert compact.json()["items"][0]["result"]["state"] == "needs_review"
        detail = await test_client.get(base + "/libraries/9/books/12/activity")
        assert detail.status_code == 200 and detail.json()["result"] == result
    finally:
        overrides.clear()


@pytest.mark.asyncio
async def test_compact_activity_prioritizes_problem_books(configured_book, test_client, monkeypatch: pytest.MonkeyPatch):
    from grimmlink_adapter.api.automation import operator

    _, _, _, _, library, _, _ = configured_book
    monkeypatch.setattr(OfficialGrimmoryClient, "get_library", AsyncMock(return_value=library))
    overrides = test_client._transport.app.dependency_overrides
    overrides[operator] = lambda: 1
    overrides[require_v2_credentials] = lambda: ClientCredentials(bearer_token="token")
    await Store.save_item(server_key(), 9, 20, 21, {"result": {"state": "failed", "reason": "book_file_not_found", "title": "Missing"}})
    await Store.save_item(server_key(), 9, 22, 23, {"result": {"state": "in_sync", "title": "OK"}})
    await Store.execute("UPDATE metadata_items SET updated_at=? WHERE server=? AND library_id=? AND book_id=?", (1, server_key(), 9, 20))
    try:
        response = await test_client.get("/api/grimmlink/v2/local/automation/activity?library_id=9&compact=true")
        assert response.status_code == 200
        assert response.json()["items"][0]["book_id"] == 20
    finally:
        overrides.clear()


@pytest.mark.asyncio
async def test_run_history_is_independent_of_latest_book_state(metadata_db):
    run_id = await Store.enqueue(server_key(), 9, 1, "check", "manual")
    await Store.record_run_book(run_id, 12, {"state": "failed", "title": "Old title", "reason": "book_file_not_found"}, {"checked": 1})
    await Store.save_item(server_key(), 9, 12, 13, {"result": {"state": "in_sync", "title": "New title"}})
    history = await Store.run_results(run_id)
    assert history == [{"book_id": 12, "result": {"state": "failed", "title": "Old title", "reason": "book_file_not_found"}}]


@pytest.mark.asyncio
async def test_run_history_retention_keeps_recent_results_and_old_summaries(metadata_db):
    run_ids = []
    for _index in range(21):
        run_id = await Store.enqueue(server_key(), 9, 1, "check", "manual")
        run_ids.append(run_id)
        await Store.record_run_book(run_id, 12, {"state": "failed"}, {"checked": 1, "historyComplete": True})
        await Store.execute("UPDATE metadata_runs SET state='completed' WHERE id=?", (run_id,))
    assert await Store.run_results(run_ids[0]) == []
    assert await Store.run_results(run_ids[-1])
    old = (await Store.query("SELECT result FROM metadata_runs WHERE id=?", (run_ids[0],)))[0]
    assert json.loads(old["result"])["historyExpired"] is True


@pytest.mark.asyncio
async def test_retry_run_targets_only_problem_books_and_preserves_source(metadata_db):
    run_id = await Store.enqueue(server_key(), 9, 1, "check", "manual")
    for book_id, state in ((12, "failed"), (13, "needs_review"), (14, "in_sync")):
        await Store.record_run_book(run_id, book_id, {"state": state, "title": str(book_id)}, {"checked": book_id})
    await Store.execute("UPDATE metadata_runs SET state='completed' WHERE id=?", (run_id,))
    retry_id = await Store.enqueue_retry(server_key(), 9, 1, run_id)
    targets = await Store.retry_targets(retry_id)
    assert set(targets) == {12, 13}
    assert len(await Store.run_results(run_id)) == 3


@pytest.mark.asyncio
async def test_worker_reports_current_book_and_records_its_result(configured_book, monkeypatch: pytest.MonkeyPatch):
    import grimmlink_adapter.services.metadata_automation as module

    worker, client, _, _, library, book, _ = configured_book
    worker.bearer = AsyncMock(return_value="token")
    client.__aenter__.return_value = client
    client.get_library.return_value = library
    async def pages(*_):
        yield [book]
    client.iter_library_book_pages.side_effect = pages
    async def process(*args, **kwargs):
        row = (await Store.query("SELECT result FROM metadata_runs WHERE id=?", (args[7],)))[0]
        assert json.loads(row["result"])["currentBook"]["bookId"] == book["id"]
        return "in_sync"
    worker.process = AsyncMock(side_effect=process)
    monkeypatch.setattr(module, "OfficialGrimmoryClient", lambda: client)
    run_id = await Store.enqueue(server_key(), 9, 1, "check", "manual")
    await worker.run((await Store.query("SELECT * FROM metadata_runs WHERE id=?", (run_id,)))[0])
    run = (await Store.query("SELECT state,result FROM metadata_runs WHERE id=?", (run_id,)))[0]
    assert run["state"] == "completed"
    assert "currentBook" not in json.loads(run["result"])
    assert (await Store.run_results(run_id))[0]["result"]["state"] == "in_sync"


@pytest.mark.asyncio
async def test_retry_worker_processes_only_selected_books_and_reports_removed(configured_book, monkeypatch: pytest.MonkeyPatch):
    import grimmlink_adapter.services.metadata_automation as module

    worker, client, _, _, library, book, _ = configured_book
    worker.bearer = AsyncMock(return_value="token")
    worker.process = AsyncMock(return_value="in_sync")
    client.__aenter__.return_value = client
    client.get_library.return_value = library
    async def pages(*_):
        yield [book, {"id": 99, "libraryId": 9, "title": "Unrelated"}]
    client.iter_library_book_pages.side_effect = pages
    monkeypatch.setattr(module, "OfficialGrimmoryClient", lambda: client)
    source = await Store.enqueue(server_key(), 9, 1, "check", "manual")
    await Store.record_run_book(source, 12, {"state": "failed", "title": "Present"}, {"checked": 1})
    await Store.record_run_book(source, 13, {"state": "failed", "title": "Removed"}, {"checked": 2})
    await Store.record_run_book(source, 14, {"state": "failed", "title": "Never saved"}, {"checked": 3})
    await Store.save_item(server_key(), 9, 13, 14, {"result": {"state": "failed", "title": "Removed"}})
    await Store.save_item(server_key(), 9, 99, 100, {"result": {"state": "failed", "title": "Not selected"}})
    await Store.execute("UPDATE metadata_runs SET state='completed' WHERE id=?", (source,))
    retry_id = await Store.enqueue_retry(server_key(), 9, 1, source)
    await worker.run((await Store.query("SELECT * FROM metadata_runs WHERE id=?", (retry_id,)))[0])
    worker.process.assert_awaited_once()
    assert worker.process.await_args.args[5]["id"] == 12
    results = {item["book_id"]: item["result"] for item in await Store.run_results(retry_id)}
    assert results[12]["state"] == "in_sync"
    assert results[13]["reason"] == "book_not_in_library"
    assert results[14]["reason"] == "book_not_in_library"
    assert 99 not in results
    assert (await Store.item(server_key(), 9, 13))["is_present"] == 0
    assert (await Store.item(server_key(), 9, 99))["is_present"] == 1
    assert not await Store.query("SELECT book_id FROM metadata_items WHERE server=? AND library_id=? AND book_id=?", (server_key(), 9, 14))


@pytest.mark.asyncio
async def test_run_results_and_retry_enforce_owner_and_terminal_history(configured_book, test_client, monkeypatch: pytest.MonkeyPatch):
    import grimmlink_adapter.api.automation as api

    _, _, _, _, library, _, _ = configured_book
    monkeypatch.setattr(OfficialGrimmoryClient, "get_library", AsyncMock(return_value=library))
    monkeypatch.setattr(settings, "METADATA_WORKER_ENABLED", True)
    monkeypatch.setattr(api.metadata_automation, "bearer", AsyncMock(return_value="token"))
    overrides = test_client._transport.app.dependency_overrides
    overrides[api.operator] = lambda: 1
    overrides[require_v2_credentials] = lambda: ClientCredentials(bearer_token="token")
    source = await Store.enqueue(server_key(), 9, 1, "check", "manual")
    await Store.record_run_book(source, 12, {"state": "failed", "title": "Lost", "reason": "book_file_not_found"}, {"checked": 1, "historyComplete": True})
    base = f"/api/grimmlink/v2/local/automation/runs/{source}"
    try:
        assert (await test_client.post(base + "/retry")).status_code == 409
        await Store.execute("UPDATE metadata_runs SET state='completed' WHERE id=?", (source,))
        assert (await test_client.get(base + "/results")).json()["items"][0]["book_id"] == 12
        retry = await test_client.post(base + "/retry")
        assert retry.status_code == 202
        assert set(await Store.retry_targets(retry.json()["runId"])) == {12}
        overrides[api.operator] = lambda: 2
        assert (await test_client.get(base + "/results")).status_code == 404
        assert (await test_client.post(base + "/retry")).status_code == 404
    finally:
        overrides.clear()


@pytest.mark.parametrize(("href", "reason"), [
    ("missing.jpg", "cover_file_missing"),
    (".", "cover_not_a_file"),
    ("../outside.jpg", "source_path_escape"),
])
def test_opf_cover_diagnostics(tmp_path: Path, href: str, reason: str):
    (tmp_path / "Book.pdf").write_bytes(b"pdf")
    (tmp_path / "Book.opf").write_text(
        '<package><metadata><title>Book</title></metadata>'
        f'<manifest><item properties="cover-image" href="{href}"/></manifest></package>',
        encoding="utf-8",
    )
    policy = LibraryPolicy(mappings=[{"libraryPathId": 1, "rootIndex": 0, "localSubpath": ".", "marker": ".nas"}])
    book = {"id": 7, "libraryPath": {"id": 1}, "primaryFile": {"id": 8, "filePath": "/books/Book.pdf", "fileName": "Book.pdf"}}
    library = {"paths": [{"id": 1, "path": "/books"}]}
    if reason == "source_path_escape":
        assert inspect_sources(book, library, policy, roots={0: tmp_path})["reason"] == reason
    else:
        with pytest.raises(MetadataBlocked, match=reason):
            inspect_sources(book, library, policy, roots={0: tmp_path})


def test_metadata_failure_codes_exclude_private_details():
    from grimmlink_adapter.official.exceptions import OfficialBadResponseError
    from grimmlink_adapter.services.metadata_automation import metadata_failure_reason

    assert metadata_failure_reason(ValueError("metadata_source_too_large")) == "metadata_source_too_large"
    assert metadata_failure_reason(ValueError("/private/path")) == "ValueError"
    assert metadata_failure_reason(OfficialBadResponseError("private", status_code=422)) == "grimmory_http_422"


def test_long_optional_sidecars_and_stale_generic_cover(tmp_path: Path, monkeypatch):
    import errno

    (tmp_path / "Book.pdf").write_bytes(b"pdf")
    (tmp_path / "Book.opf").write_text(
        '<package><metadata><title>Book</title></metadata>'
        '<manifest><item properties="cover-image" href="cover.jpg"/></manifest></package>',
        encoding="utf-8",
    )
    cover = tmp_path / "Book.cover.jpg"
    cover.write_bytes(b"image")
    original = Path.exists

    def limited(path):
        if path.name.endswith(".metadata.json"):
            raise OSError(errno.ENAMETOOLONG, "name too long")
        return original(path)

    monkeypatch.setattr(Path, "exists", limited)
    policy = LibraryPolicy(mappings=[{"libraryPathId": 1, "rootIndex": 0, "localSubpath": ".", "marker": ".nas"}])
    book = {"id": 7, "libraryPath": {"id": 1}, "primaryFile": {"id": 8, "filePath": "/books/Book.pdf", "fileName": "Book.pdf"}}
    selected = inspect_sources(book, {"paths": [{"id": 1, "path": "/books"}]}, policy, roots={0: tmp_path})
    assert selected["cover_path"] == str(cover)
    assert selected["state"] == "ready"


def test_flat_series_sidecar(tmp_path: Path):
    from grimmlink_adapter.services.metadata_planner import read_source

    path = tmp_path / "Book.metadata.json"
    path.write_text('{"metadata":{"title":"Book","seriesName":"Set","seriesNumber":2}}')
    document, _ = read_source(path)
    assert document.metadata.series.name == "Set"
    assert document.metadata.series.number == 2
