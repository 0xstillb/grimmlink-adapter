"""A MariaDB hash match can lack a format even when the file ID is known."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from grimmlink_adapter.security.auth_extractor import ClientCredentials
from grimmlink_adapter.services.progress_service import ProgressService
from grimmlink_adapter.services.prose_converter import ConversionUnavailable, ProseConverter


@pytest.fixture
async def converter():
    instance = ProseConverter()
    try:
        yield instance
    finally:
        directory = instance._directory
        await instance.aclose()
        assert not instance._files and instance._directory is None
        if directory:
            from pathlib import Path

            assert not Path(directory.name).exists()


@pytest.mark.asyncio
async def test_idle_prose_releases_only_inactive_worker(converter):
    import time

    worker = MagicMock(returncode=None)
    worker.wait = AsyncMock()
    converter._worker = worker
    converter._last_used = time.monotonic()
    await converter.release_idle_worker()
    worker.kill.assert_not_called()
    converter._last_used -= 121
    async with converter._lock:
        await converter.release_idle_worker()
    worker.kill.assert_not_called()
    await converter.release_idle_worker()
    worker.kill.assert_called_once()
    worker.wait.assert_awaited_once()
    assert converter._worker is None


@pytest.mark.asyncio
async def test_cancelled_conversion_discards_late_worker_reply(converter, tmp_path):
    waiting = asyncio.Event()

    async def wait_for_reply():
        waiting.set()
        await asyncio.Event().wait()

    worker = MagicMock(returncode=None)
    worker.stdin.drain = AsyncMock()
    worker.stdout.readline = wait_for_reply
    worker.wait = AsyncMock()
    converter._worker = worker
    converter._download = AsyncMock(return_value=tmp_path / "example.epub")
    task = asyncio.create_task(converter.convert("hash", "cfi", "position", ClientCredentials()))
    await asyncio.wait_for(waiting.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    worker.kill.assert_called_once()
    worker.wait.assert_awaited_once()
    assert converter._worker is None


@pytest.mark.asyncio
@pytest.mark.parametrize("file_id,kind,extension", [(12, "EPUB", None), (12, None, "epub"),
                                                    (13, "EPUB", None), (12, "PDF", "epub")])
async def test_missing_format_requires_exact_primary_epub(file_id, kind, extension, converter):
    client = AsyncMock()
    client.get_book_by_id.return_value = {
        "id": 7, "primaryFile": {"id": file_id, "bookType": kind, "extension": extension},
    }
    client.download_book_stream.return_value = httpx.Response(200, content=b"test stream")
    creds = ClientCredentials(bearer_token="reader", paired=True)
    with patch.object(ProgressService, "_resolve_bearer_book", return_value=("reader", 7, 12, None)), patch(
        "grimmlink_adapter.services.prose_converter.OfficialGrimmoryClient", return_value=client
    ):
        if file_id != 12 or kind == "PDF":
            with pytest.raises(ConversionUnavailable):
                await converter._download("hash", creds)
            client.download_book_stream.assert_not_awaited()
        else:
            path = await converter._download("hash", creds)
            assert path.read_bytes() == b"test stream"
            assert await converter._download("hash", creds) == path
            client.download_book_stream.assert_awaited_once_with(7, "reader")
        client.get_book_by_id.assert_awaited_once_with(7, "reader")
        client.aclose.assert_awaited_once()
