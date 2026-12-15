"""A compact reader view of the authenticated Grimmory Book API."""

from datetime import datetime
from typing import Any

from grimmlink_adapter.official.client import OfficialGrimmoryClient
from grimmlink_adapter.official.exceptions import OfficialBadResponseError
from grimmlink_adapter.services.shelf_service import _normalize_book

_PROGRESS = {
    "PDF": "pdfProgress", "DJVU": "pdfProgress",
    "CBZ": "cbxProgress", "CBR": "cbxProgress", "CB7": "cbxProgress",
    "EPUB": "epubProgress", "FB2": "epubProgress", "MOBI": "epubProgress", "AZW3": "epubProgress",
}


def _item(book: dict[str, Any]) -> dict[str, Any] | None:
    primary = book.get("primaryFile")
    if (book.get("readStatus") not in ("READING", "RE_READING") or not book.get("lastReadTime")
            or book.get("isPhysical") or not primary):
        return None
    if not isinstance(primary, dict) or type(primary.get("id")) is not int or primary["id"] <= 0:
        raise OfficialBadResponseError("Invalid primary file in Continue Reading")
    if primary.get("bookId") not in (None, book["id"]):
        raise OfficialBadResponseError("Mismatched primary file in Continue Reading")
    if primary.get("folderBased"):
        return None
    try:
        last_read = datetime.fromisoformat(book["lastReadTime"])
        if not last_read.tzinfo:
            raise ValueError
    except (TypeError, ValueError) as exc:
        raise OfficialBadResponseError("Invalid reading time") from exc
    summary = _normalize_book(book, "regular")
    fmt = summary.fileFormat or (summary.extension or "").upper()
    if fmt == "CBX":
        fmt = (summary.extension or "").upper()
    if fmt not in _PROGRESS:
        return None
    # Do not transfer server paths, raw locators or unrelated personal metadata.
    result: dict[str, Any] = {
        "bookId": summary.bookId, "bookFileId": summary.bookFileId,
        "title": (summary.title or f"Book {summary.bookId}")[:512],
        "fileFormat": fmt, "readStatus": book["readStatus"], "lastRead": int(last_read.timestamp()),
    }
    if summary.author:
        result["author"] = summary.author[:256]
    if summary.fileSizeKb and summary.fileSizeKb > 0:
        result["fileSizeKb"] = summary.fileSizeKb
    progress = book.get(_PROGRESS[fmt])
    if isinstance(progress, dict):
        percent = progress.get("percentage")
        if isinstance(percent, (int, float)) and not isinstance(percent, bool) and 0 <= percent <= 100:
            result["percentage"] = percent
        page = progress.get("page")
        if type(page) is int and page > 0 and _PROGRESS[fmt] != "epubProgress":
            result["page"] = page
    return result


async def continue_reading_page(client: OfficialGrimmoryClient, bearer: str, limit: int) -> dict[str, object]:
    # One bounded, permission-filtered request. No per-book hash lookups until selection.
    data = await client.metadata_read("/api/v1/books/page", bearer, {
        "facet": ["read_status:READING", "read_status:RE_READING"], "facet_logic": "or",
        "sort": "-lastReadTime", "size": 100,
    })
    if not isinstance(data, dict) or not isinstance(data.get("content"), list) or not isinstance(data.get("page"), dict):
        raise OfficialBadResponseError("Invalid Continue Reading page")
    total = data["page"].get("totalElements")
    rows = data["content"]
    if type(total) is not int or len(rows) != min(100, total):
        raise OfficialBadResponseError("Incomplete Continue Reading page")
    items = []
    seen: set[int] = set()
    for book in rows:
        if not isinstance(book, dict) or type(book.get("id")) is not int or book["id"] <= 0 or book["id"] in seen:
            raise OfficialBadResponseError("Invalid or duplicate book in Continue Reading")
        seen.add(book["id"])
        item = _item(book)
        if item:
            items.append(item)
    items.sort(key=lambda row: row["lastRead"], reverse=True)
    return {"items": items[:limit], "truncated": len(items) > limit or total > len(rows)}
