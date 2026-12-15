"""A MariaDB hash match can lack a format even when the file ID is known."""

from unittest.mock import AsyncMock, patch

import httpx
import pytest

from grimmlink_adapter.security.auth_extractor import ClientCredentials
from grimmlink_adapter.services.progress_service import ProgressService
from grimmlink_adapter.services.prose_converter import ConversionUnavailable, ProseConverter


@pytest.mark.asyncio
@pytest.mark.parametrize("file_id,kind,extension", [(12, "EPUB", None), (12, None, "epub"),
                                                    (13, "EPUB", None), (12, "PDF", "epub")])
async def test_missing_format_requires_exact_primary_epub(file_id, kind, extension):
    client = AsyncMock()
    client.get_book_by_id.return_value = {
        "id": 7, "primaryFile": {"id": file_id, "bookType": kind, "extension": extension},
    }
    client.download_book_stream.return_value = httpx.Response(200, content=b"test stream")
    creds = ClientCredentials(bearer_token="reader", paired=True)
    converter = ProseConverter()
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
