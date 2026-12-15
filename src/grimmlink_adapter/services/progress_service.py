"""EPUB/PDF progress normalization and the Official KOReader bridge."""

from __future__ import annotations

import hashlib
import json
import logging
import math
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException, status

from grimmlink_adapter.models.grimmlink import KoreaderProgressPayload
from grimmlink_adapter.models.internal import ProgressSnapshot
from grimmlink_adapter.official.client import OfficialGrimmoryClient
from grimmlink_adapter.official.exceptions import (
    OfficialAuthError,
    OfficialClientError,
    OfficialPermissionError,
)
from grimmlink_adapter.security.auth_extractor import ClientCredentials
from grimmlink_adapter.services.request_auth import get_official_bearer
from grimmlink_adapter.state.book_identity import BookIdentityStore
from grimmlink_adapter.state.cache import ProgressStateCache

REFLOWABLE_FORMATS = frozenset({"EPUB", "MOBI", "AZW3", "FB2", "HTML"})
FIXED_PAGE_FORMATS = frozenset({"PDF", "CBZ", "CBR", "DJVU"})
logger = logging.getLogger(__name__)


def calculate_display_percentage(current_page: int, total_pages: int) -> float:
    """Return a UI percentage from page numbers, never a 0..1 fraction."""
    if total_pages <= 0 or current_page < 0:
        return 0.0
    pct = (current_page / total_pages) * 100.0
    return round(min(100.0, max(0.0, pct)), 4)


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def normalize_grimmlink_percent(value: Any) -> float | None:
    """Normalize a GrimmLink wire percentage (already expressed as 0..100)."""
    number = _finite_number(value)
    if number is None:
        return None
    return round(min(100.0, max(0.0, number)), 4)


def official_fraction_to_display_percent(value: Any) -> float | None:
    """Convert Official's 0..1 fraction to the GrimmLink 0..100 display value.

    Values above one are accepted as legacy Official percent values so old
    rows can be read without turning 33% into 3300%.
    """
    number = _finite_number(value)
    if number is None:
        return None
    if 0.0 <= number <= 1.0:
        return round(number * 100.0, 4)
    return normalize_grimmlink_percent(number)


def grimmlink_percent_to_official_fraction(value: Any) -> float | None:
    """Convert a GrimmLink 0..100 display value to Official's 0..1 fraction."""
    display = normalize_grimmlink_percent(value)
    return round(display / 100.0, 8) if display is not None else None


def _parse_timestamp(value: Any) -> tuple[int | None, datetime | None]:
    if isinstance(value, bool) or value is None:
        return None, None
    if isinstance(value, (int, float)) and math.isfinite(float(value)):
        epoch = int(value)
        return epoch, datetime.fromtimestamp(epoch, tz=UTC)
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None, None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        parsed = parsed.astimezone(UTC)
        return int(parsed.timestamp()), parsed
    return None, None


def _native_location(progress: str | None, location: str | None, *, reflowable: bool) -> str | None:
    for candidate in (location, progress):
        if candidate is None or not str(candidate).strip():
            continue
        value = str(candidate).strip()
        if reflowable:
            try:
                float(value)
            except ValueError:
                return value
        else:
            return value
    return None


def _format(payload: dict[str, Any]) -> str | None:
    value = payload.get("fileFormat") or payload.get("format") or payload.get("bookType")
    return str(value).upper() if value is not None and str(value).strip() else None


def _page(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


def snapshot_from_grimmlink(payload: KoreaderProgressPayload) -> ProgressSnapshot:
    """Normalize an incoming GrimmLink payload before talking to Official."""
    raw = payload.model_dump(by_alias=True, exclude_none=True)
    book_hash = payload.bookHash or payload.document
    if not book_hash or not book_hash.strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="bookHash or document is required")
    fmt = _format(raw)
    reflowable = (fmt or "").upper() in REFLOWABLE_FORMATS
    native = _native_location(payload.progress, payload.location, reflowable=reflowable)
    if reflowable and native is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="KOReader-native location is required for reflowable progress",
        )

    current_page = _page(payload.currentPage)
    total_pages = _page(payload.totalPages)
    if current_page is not None and total_pages is not None and total_pages > 0:
        display_percent: float | None = calculate_display_percentage(current_page, total_pages)
    else:
        display_percent = normalize_grimmlink_percent(payload.percentage)
        if display_percent is None and not reflowable and native is not None:
            try:
                page_from_progress = int(float(native))
            except ValueError:
                page_from_progress = None
            if page_from_progress is not None and total_pages and total_pages > 0:
                current_page = page_from_progress
                display_percent = calculate_display_percentage(current_page, total_pages)

    epoch, updated_at = _parse_timestamp(payload.updatedAt or payload.timestamp)
    return ProgressSnapshot(
        book_hash=book_hash.strip(),
        book_id=payload.bookId,
        book_file_id=payload.bookFileId,
        format=fmt,
        native_location=native,
        cfi=payload.cfi or (native if native and native.lower().startswith("epubcfi(") else None),
        xpointer=payload.xpointer or payload.rawKoreaderLocation or (
            native if native and not native.lower().startswith("epubcfi(") and reflowable else None
        ),
        href=payload.href,
        current_page=current_page,
        total_pages=total_pages,
        display_percent=display_percent,
        official_fraction=grimmlink_percent_to_official_fraction(display_percent),
        device=payload.device,
        device_id=payload.device_id,
        timestamp_epoch=epoch,
        updated_at=updated_at,
        source=payload.source or payload.device,
        expected_updated_at=payload.expectedUpdatedAt,
        force=payload.force is True,
    )


def snapshot_from_official(payload: dict[str, Any], requested_hash: str) -> ProgressSnapshot | None:
    """Normalize Official's KOReader response at the adapter boundary."""
    if not isinstance(payload, dict) or not payload:
        return None
    fmt = _format(payload)
    reflowable = (fmt or "").upper() in REFLOWABLE_FORMATS
    native = _native_location(
        payload.get("progress"), payload.get("location"), reflowable=reflowable,
    )
    raw_current_page = payload["currentPage"] if "currentPage" in payload else payload.get("current_page")
    raw_total_pages = payload["totalPages"] if "totalPages" in payload else payload.get("total_pages")
    current_page = _page(raw_current_page)
    total_pages = _page(raw_total_pages)
    if current_page is not None and total_pages is not None and total_pages > 0:
        display_percent: float | None = calculate_display_percentage(current_page, total_pages)
    else:
        display_percent = official_fraction_to_display_percent(payload.get("percentage"))
    epoch, updated_at = _parse_timestamp(payload.get("updatedAt") or payload.get("timestamp"))
    return ProgressSnapshot(
        book_hash=str(payload.get("bookHash") or payload.get("document") or requested_hash),
        book_id=payload.get("bookId"),
        book_file_id=payload.get("bookFileId"),
        format=fmt,
        native_location=native,
        cfi=native if native and native.lower().startswith("epubcfi(") else None,
        xpointer=native if native and reflowable and not native.lower().startswith("epubcfi(") else None,
        href=payload.get("href"),
        current_page=current_page,
        total_pages=total_pages,
        display_percent=display_percent,
        official_fraction=grimmlink_percent_to_official_fraction(display_percent),
        device=payload.get("device"),
        device_id=payload.get("deviceId") or payload.get("device_id"),
        timestamp_epoch=epoch,
        updated_at=updated_at,
        source=payload.get("source") or payload.get("device"),
    )


def snapshot_to_grimmlink(snapshot: ProgressSnapshot) -> KoreaderProgressPayload:
    """Project a canonical snapshot onto the frozen GrimmLink wire DTO."""
    return KoreaderProgressPayload(
        timestamp=snapshot.timestamp_epoch,
        document=snapshot.book_hash,
        bookHash=snapshot.book_hash,
        bookId=snapshot.book_id,
        bookFileId=snapshot.book_file_id,
        fileFormat=snapshot.format,
        percentage=snapshot.display_percent,
        progress=snapshot.native_location,
        location=snapshot.native_location if snapshot.is_reflowable else None,
        cfi=snapshot.cfi,
        xpointer=snapshot.xpointer,
        href=snapshot.href,
        currentPage=snapshot.current_page,
        totalPages=snapshot.total_pages,
        updatedAt=snapshot.updated_at.isoformat().replace("+00:00", "Z") if snapshot.updated_at else None,
        device=snapshot.device,
        device_id=snapshot.device_id,
        source=snapshot.source,
    )


def progress_revision(
    book_hash: str, book: KoreaderProgressPayload | None, native: ProgressSnapshot | None,
) -> str:
    """Compare both sources, including locator changes within the same second."""
    values = [
        book_hash,
        [book.updatedAt, book.currentPage, book.progress, book.cfi, book.xpointer,
         book.percentage, book.bookFileId] if book else None,
        [native.timestamp_epoch, native.native_location, native.current_page,
         native.display_percent, native.cfi] if native else None,
    ]
    return hashlib.sha256(json.dumps(values, default=str).encode()).hexdigest()


class ProgressService:
    """Translate GrimmLink progress to and from Official's KOReader API."""

    def __init__(self, official_client: OfficialGrimmoryClient | None = None) -> None:
        self.official_client = official_client or OfficialGrimmoryClient()

    @staticmethod
    def _owner_key(creds: ClientCredentials) -> str:
        if creds.username:
            return f"user:{creds.username}"
        token = creds.bearer_token or "anonymous"
        return f"token:{hashlib.sha256(token.encode()).hexdigest()[:24]}"

    @staticmethod
    def _require_md5(creds: ClientCredentials | None) -> tuple[str, str]:
        if creds is None or not creds.username or not creds.md5_key:
            raise HTTPException(
                status_code=status.HTTP_501_NOT_IMPLEMENTED,
                detail="Progress bridge requires KOReader MD5 credentials for Official Grimmory.",
            )
        return creds.username, creds.md5_key

    @staticmethod
    async def _resolve_bearer_book(
        creds: ClientCredentials, book_hash: str, requested_book_id: int | None = None,
    ) -> tuple[str, int, int | None, str | None]:
        """Resolve a verified Bearer identity and its scoped hash mapping."""
        from grimmlink_adapter.config import settings

        bearer = await get_official_bearer(creds)
        user_id = str(getattr(bearer, "user_id", ""))
        if not user_id:
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Bearer identity was not verified.")
        server = settings.GRIMMORY_BASE_URL.rstrip("/")
        rows = await BookIdentityStore.lookup_by_current_hash(server, user_id, book_hash)
        if not rows:
            rows = await BookIdentityStore.lookup_by_initial_hash(server, user_id, book_hash)
        if not rows:
            # A paired-reader upload can arrive before this hash has been seen
            # by a shelf or book lookup. Resolve it through the same verified
            # hash service used by the book API, which checks the current
            # Grimmory identity and persists the scoped mapping.
            from grimmlink_adapter.services.book_service import (
                AmbiguousBookError,
                BookInaccessibleError,
                BookNotFoundError,
                BookResolutionUnavailableError,
                BookService,
                BookVerificationError,
            )

            try:
                row = await BookService().resolve_book_by_hash(
                    server=server, user=user_id, book_hash=book_hash, creds=creds,
                )
            except BookNotFoundError as exc:
                raise HTTPException(status_code=404, detail="No verified book matches this progress hash.") from exc
            except AmbiguousBookError as exc:
                raise HTTPException(status_code=409, detail="Progress hash matches multiple books.") from exc
            except BookInaccessibleError as exc:
                raise HTTPException(status_code=403, detail="The matched book is not accessible to this account.") from exc
            except BookVerificationError as exc:
                raise HTTPException(status_code=502, detail="Could not verify the book mapping with Grimmory.") from exc
            except BookResolutionUnavailableError as exc:
                raise HTTPException(
                    status_code=501,
                    detail="A verified hash-to-book mapping is required for Bearer progress.",
                ) from exc
            if requested_book_id is not None and row.book_id != requested_book_id:
                raise HTTPException(status_code=409, detail="The submitted bookId does not match the verified progress hash.")
            return bearer, row.book_id, row.book_file_id or None, row.format
        if requested_book_id is not None and not any(row.book_id == requested_book_id for row in rows):
            raise HTTPException(status_code=409, detail="The submitted bookId does not match the verified progress hash.")
        if len(rows) != 1:
            code = status.HTTP_409_CONFLICT if len(rows) > 1 else status.HTTP_501_NOT_IMPLEMENTED
            detail = "Book hash mapping is ambiguous." if len(rows) > 1 else "A verified hash-to-book mapping is required for Bearer progress."
            raise HTTPException(status_code=code, detail=detail)
        row = rows[0]
        return bearer, row.book_id, row.book_file_id or None, row.format

    @staticmethod
    def _reconcile_identity(
        snapshot: ProgressSnapshot, mapped_file_id: int | None, mapped_format: str | None,
    ) -> None:
        if mapped_file_id is not None and snapshot.book_file_id not in (None, mapped_file_id):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="bookFileId does not match the verified book mapping.")
        if mapped_format and snapshot.format and snapshot.format.upper() != mapped_format.upper():
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="fileFormat does not match the verified book mapping.")
        snapshot.book_file_id = mapped_file_id or snapshot.book_file_id
        snapshot.format = (mapped_format or snapshot.format or "").upper() or None
        if snapshot.is_reflowable and snapshot.native_location is not None:
            try:
                float(snapshot.native_location)
            except ValueError:
                return
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Numeric-only location is invalid for reflowable progress.")

    @staticmethod
    def _book_progress_snapshot(
        payload: dict[str, Any], requested_hash: str, book_id: int, book_file_id: int | None,
        prior: ProgressSnapshot | None = None,
    ) -> ProgressSnapshot | None:
        """Project Official's enriched Book DTO into the canonical snapshot."""
        if not isinstance(payload, dict):
            return None
        raw: dict[str, Any] = {
            "bookHash": requested_hash, "bookId": book_id, "bookFileId": book_file_id,
            "updatedAt": payload.get("lastReadTime"),
        }
        pdf = payload.get("pdfProgress")
        cbx = payload.get("cbxProgress")
        epub = payload.get("epubProgress")
        if isinstance(pdf, dict) and pdf.get("page") is not None:
            raw.update({
                "fileFormat": "PDF", "progress": str(pdf.get("page")),
                "currentPage": pdf.get("page"), "percentage": pdf.get("percentage"),
            })
            if prior is not None and prior.total_pages is not None:
                raw["totalPages"] = prior.total_pages
        elif isinstance(cbx, dict) and cbx.get("page") is not None:
            raw.update({
                "fileFormat": prior.format if prior and prior.is_fixed_page else "CBZ",
                "progress": str(cbx.get("page")),
                "currentPage": cbx.get("page"), "percentage": cbx.get("percentage"),
            })
            if prior is not None and prior.total_pages is not None:
                raw["totalPages"] = prior.total_pages
        elif isinstance(epub, dict):
            raw.update({
                "fileFormat": "EPUB", "progress": epub.get("cfi"),
                "location": epub.get("cfi"), "href": epub.get("href"),
                "percentage": epub.get("percentage"),
            })
        else:
            koreader = payload.get("koreaderProgress")
            if isinstance(koreader, dict):
                raw.update(koreader)
                raw["bookHash"] = requested_hash
                raw["bookId"] = book_id
                raw["bookFileId"] = book_file_id
        snapshot = snapshot_from_official(raw, requested_hash)
        if snapshot is not None:
            # The Book API projection omits reader/device identity. Preserve a
            # cached identity only when time and native locator still describe
            # the exact same progress event; otherwise it may belong to an
            # older device write and must not suppress a real conflict.
            same_cached_event = bool(
                prior is not None
                and snapshot.timestamp_epoch is not None
                and prior.timestamp_epoch == snapshot.timestamp_epoch
                and (
                    (snapshot.cfi is not None and snapshot.cfi == prior.cfi)
                    or (
                        snapshot.current_page is not None
                        and snapshot.current_page == prior.current_page
                    )
                )
            )
            if same_cached_event and prior is not None:
                snapshot.device = prior.device
                snapshot.device_id = prior.device_id
            # App/WebUI DTO percentages are already 0..100 display values;
            # fraction conversion is reserved for the KOReader endpoint.
            if isinstance(pdf, dict) and pdf.get("percentage") is not None:
                snapshot.display_percent = normalize_grimmlink_percent(pdf.get("percentage"))
                snapshot.official_fraction = grimmlink_percent_to_official_fraction(snapshot.display_percent)
            elif isinstance(cbx, dict) and cbx.get("percentage") is not None:
                snapshot.display_percent = normalize_grimmlink_percent(cbx.get("percentage"))
                snapshot.official_fraction = grimmlink_percent_to_official_fraction(snapshot.display_percent)
            elif isinstance(epub, dict) and epub.get("percentage") is not None:
                snapshot.display_percent = normalize_grimmlink_percent(epub.get("percentage"))
                snapshot.official_fraction = grimmlink_percent_to_official_fraction(snapshot.display_percent)
            if isinstance(epub, dict):
                snapshot.cfi = epub.get("cfi") or snapshot.cfi
                snapshot.href = epub.get("href") or snapshot.href
        return snapshot

    @staticmethod
    def _projection_payload(snapshot: ProgressSnapshot) -> dict[str, Any]:
        if snapshot.display_percent is None:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Progress percentage is required.")
        if snapshot.book_file_id is None:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="bookFileId is required for the current Book API progress contract.")

        def file_progress(position_data: str | None) -> dict[str, Any]:
            data: dict[str, Any] = {
                "bookFileId": snapshot.book_file_id,
                "progressPercent": snapshot.display_percent,
            }
            if position_data is not None:
                data["positionData"] = position_data
            if snapshot.href is not None:
                data["positionHref"] = snapshot.href
            return {"fileProgress": data}

        if snapshot.is_fixed_page:
            page = snapshot.current_page
            if page is None and snapshot.native_location is not None:
                page = _page(snapshot.native_location)
            if page is None:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Fixed-page position is required.")
            return file_progress(str(page))
        if snapshot.is_reflowable:
            cfi = snapshot.cfi or (
                snapshot.native_location
                if snapshot.native_location and snapshot.native_location.lower().startswith("epubcfi(")
                else None
            )
            if cfi is None:
                raise HTTPException(
                    status_code=status.HTTP_501_NOT_IMPLEMENTED,
                    detail="Grimmory Book API projection requires a verified EPUB CFI; use KOReader native sync for XPointer locations.",
                )
            return file_progress(cfi)
        return file_progress(snapshot.native_location)

    @staticmethod
    def _koreader_payload(snapshot: ProgressSnapshot) -> dict[str, Any]:
        """Build the native KOReader payload used by Official's sync route."""
        native_location = snapshot.xpointer or snapshot.native_location
        if snapshot.is_fixed_page:
            page = snapshot.current_page
            if page is None and native_location is not None:
                page = _page(native_location)
            native_location = str(page) if page is not None else native_location
        payload: dict[str, Any] = {
            "document": snapshot.book_hash,
            "bookHash": snapshot.book_hash,
            "bookId": snapshot.book_id,
            "bookFileId": snapshot.book_file_id,
            "fileFormat": snapshot.format,
            "progress": native_location,
            "location": native_location if snapshot.is_reflowable else None,
            "percentage": snapshot.official_fraction,
            "currentPage": snapshot.current_page,
            "totalPages": snapshot.total_pages,
            "device": snapshot.device,
            "deviceId": snapshot.device_id,
            "timestamp": snapshot.timestamp_epoch,
        }
        return {key: value for key, value in payload.items() if value is not None}

    @staticmethod
    def _upstream_error(exc: OfficialClientError) -> HTTPException:
        if isinstance(exc, OfficialAuthError) or exc.status_code == 401:
            return HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Upstream authentication failed.")
        if isinstance(exc, OfficialPermissionError) or exc.status_code == 403:
            return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Progress access was denied by Official Grimmory.")
        return HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Official progress service is unavailable.")

    @staticmethod
    async def _verify_dual_credentials(creds: ClientCredentials) -> None:
        """Reject a request whose MD5 and Bearer identities differ."""
        if creds.bearer_token and creds.username and creds.md5_key:
            await get_official_bearer(creds)

    async def get_native_progress(
        self, book_hash: str, creds: ClientCredentials | None = None,
    ) -> dict[str, Any]:
        """Fetch the unmodified Official KOReader progress DTO."""
        assert creds is not None
        username, md5_key = self._require_md5(creds)
        try:
            raw = await self.official_client.get_koreader_progress(book_hash, username, md5_key)
        except OfficialClientError as exc:
            raise self._upstream_error(exc) from exc
        if not raw or (raw.get("progress") is None and raw.get("percentage") is None):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No progress found for book hash.")
        return raw

    async def get_progress(
        self, book_hash: str, creds: ClientCredentials | None = None,
    ) -> KoreaderProgressPayload:
        assert creds is not None
        owner_key = self._owner_key(creds)
        if creds.bearer_token:
            await self._verify_dual_credentials(creds)
            bearer, book_id, book_file_id, _ = await self._resolve_bearer_book(creds, book_hash)
            owner_key = f"user:{getattr(bearer, 'user_id', '')}"
            prior = await ProgressStateCache.get(owner_key, book_hash)
            try:
                raw = await self.official_client.get_book_by_id(book_id, bearer)
            except OfficialClientError as exc:
                raise self._upstream_error(exc) from exc
            snapshot = self._book_progress_snapshot(raw, book_hash, book_id, book_file_id, prior)
        else:
            username, md5_key = self._require_md5(creds)
            try:
                raw = await self.official_client.get_koreader_progress(book_hash, username, md5_key)
            except OfficialClientError as exc:
                raise self._upstream_error(exc) from exc
            snapshot = snapshot_from_official(raw, book_hash)
            prior = await ProgressStateCache.get(owner_key, book_hash)
            if snapshot is not None and prior is not None:
                # Official's stock native DTO omits the fork's identity/format
                # fields. Restore only the verified local metadata; never use
                # the cache to replace the remote native location.
                snapshot.book_id = snapshot.book_id or prior.book_id
                snapshot.book_file_id = snapshot.book_file_id or prior.book_file_id
                snapshot.format = snapshot.format or prior.format
        if snapshot is None or (snapshot.display_percent is None and snapshot.native_location is None):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No progress found for book hash.")
        await ProgressStateCache.put(owner_key, snapshot)
        return snapshot_to_grimmlink(snapshot)

    async def update_progress(
        self, progress: KoreaderProgressPayload, creds: ClientCredentials | None = None,
        *, expected_revision: str | None = None,
    ) -> dict[str, Any]:
        assert creds is not None
        snapshot = snapshot_from_grimmlink(progress)
        md5_identity_required = not creds.bearer_token
        if expected_revision and (md5_identity_required or snapshot.force):
            raise HTTPException(422, "Guarded writes require a linked account and cannot be forced.")
        md5_current: ProgressSnapshot | None = None
        username: str | None = None
        md5_key: str | None = None
        if md5_identity_required:
            username, md5_key = self._require_md5(creds)
            # Fixed-page progress is written through Official's native
            # KOReader endpoint below.  Do not spend an extra GET here: the
            # native endpoint is authoritative and this keeps page pushes
            # responsive for PDF readers.
            if not snapshot.is_fixed_page:
                try:
                    md5_current = snapshot_from_official(
                        await self.official_client.get_koreader_progress(
                            snapshot.book_hash, username, md5_key,
                        ),
                        snapshot.book_hash,
                    )
                except OfficialClientError as exc:
                    raise self._upstream_error(exc) from exc
        verified_bearer: str | None = None
        resolved_bearer: str | None = None
        resolved_book_id: int | None = snapshot.book_id
        if creds.bearer_token:
            await self._verify_dual_credentials(creds)
            verified_bearer = await get_official_bearer(creds)
            owner_key = f"user:{getattr(verified_bearer, 'user_id', '')}"
            resolved_bearer, resolved_book_id, resolved_file_id, resolved_format = await self._resolve_bearer_book(
                creds, snapshot.book_hash, snapshot.book_id,
            )
            snapshot.book_id = resolved_book_id
            self._reconcile_identity(snapshot, resolved_file_id, resolved_format)
        else:
            owner_key = self._owner_key(creds)
            if snapshot.is_fixed_page:
                if await ProgressStateCache.manual_status_is_newer(
                    owner_key, snapshot.book_hash, snapshot.timestamp_epoch, snapshot.book_id,
                ):
                    return {
                        "status": "conflict",
                        "updated": False,
                        "conflictDetected": True,
                        "message": "A newer manual read status is preserved over this progress update.",
                    }
                assert username is not None and md5_key is not None
                try:
                    result = await self.official_client.update_koreader_progress(
                        self._koreader_payload(snapshot), username, md5_key,
                    )
                except OfficialClientError as exc:
                    raise self._upstream_error(exc) from exc
                projection = "koreader-native"
                read_status = "failed"
                try:
                    projection_bearer, resolved_book_id, resolved_file_id, resolved_format = await self._resolve_bearer_book(
                        creds, snapshot.book_hash, snapshot.book_id,
                    )
                    snapshot.book_id = resolved_book_id
                    snapshot.book_file_id = snapshot.book_file_id or resolved_file_id
                    self._reconcile_identity(snapshot, resolved_file_id, resolved_format)
                    page = snapshot.current_page
                    if page is None and snapshot.native_location is not None:
                        page = _page(snapshot.native_location)
                    if page is None:
                        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Fixed-page position is required.")
                    snapshot.current_page = page
                    await self.official_client.update_book_progress(
                        resolved_book_id,
                        self._projection_payload(snapshot),
                        projection_bearer,
                    )
                    read_status = await self._mark_reading_if_started(
                        resolved_book_id,
                        projection_bearer,
                        snapshot.current_page is not None or bool(snapshot.native_location),
                    )
                    if read_status == "updated":
                        projection = "koreader-native+official-book-api+reading-status"
                    else:
                        projection = "koreader-native+official-book-api"
                except (HTTPException, OfficialClientError) as exc:
                    # Native KOReader sync already succeeded. Keep that result
                    # visible to the device, but make a Book API projection failure
                    # explicit in the Adapter log instead of hiding it.
                    logger.warning("PDF Book API progress projection failed after native sync: %s", type(exc).__name__)
                await ProgressStateCache.put(owner_key, snapshot)
                extras = {key: value for key, value in result.items() if key in {"updated", "message"}}
                return {
                    "status": "progress updated",
                    "projection": projection,
                    "readStatus": {
                        "status": read_status,
                        "value": "READING" if read_status == "updated" else None,
                        "source": "position",
                    },
                    **extras,
                }
            # A newer manual status must win without requiring a network lookup.
            if snapshot.is_fixed_page and snapshot.book_id is None and await ProgressStateCache.manual_status_is_newer(
                owner_key, snapshot.book_hash, snapshot.timestamp_epoch, snapshot.book_id,
            ):
                return {
                    "status": "conflict",
                    "updated": False,
                    "conflictDetected": True,
                    "message": "A newer manual read status is preserved over this progress update.",
                }
            # Fixed-page formats (especially PDF) must use the Official app
            # projection. KOReader may omit bookId while still providing a
            # verified bookHash; resolve that hash before requiring a numeric ID.
            if snapshot.book_id is not None or snapshot.format is None or snapshot.is_fixed_page:
                try:
                    _, resolved_book_id, resolved_file_id, resolved_format = await self._resolve_bearer_book(
                        creds, snapshot.book_hash, snapshot.book_id,
                    )
                    snapshot.book_id = resolved_book_id
                    self._reconcile_identity(snapshot, resolved_file_id, resolved_format)
                except HTTPException:
                    if snapshot.book_id is not None or snapshot.format is None or snapshot.is_fixed_page:
                        raise
        if await ProgressStateCache.manual_status_is_newer(
            owner_key, snapshot.book_hash, snapshot.timestamp_epoch, snapshot.book_id,
        ):
            return {
                "status": "conflict",
                "updated": False,
                "conflictDetected": True,
                "message": "A newer manual read status is preserved over this progress update.",
            }
        if creds.bearer_token:
            bearer = resolved_bearer or verified_bearer
            if bearer is None or snapshot.book_id is None:
                raise HTTPException(status_code=status.HTTP_501_NOT_IMPLEMENTED, detail="Bearer book mapping is required.")
            owner_key = f"user:{getattr(bearer, 'user_id', '')}"
            prior = await ProgressStateCache.get(owner_key, snapshot.book_hash)
            try:
                current_book = self._book_progress_snapshot(
                    await self.official_client.get_book_by_id(snapshot.book_id, bearer),
                    snapshot.book_hash, snapshot.book_id, snapshot.book_file_id, prior,
                )
            except OfficialClientError as exc:
                if getattr(exc, "status_code", None) == 404:
                    current_book = None
                else:
                    raise self._upstream_error(exc) from exc
            if expected_revision:
                native = None
                if creds.username and creds.md5_key:
                    try:
                        native = snapshot_from_official(
                            await self.get_native_progress(snapshot.book_hash, creds), snapshot.book_hash,
                        )
                    except HTTPException as exc:
                        if exc.status_code != 404:
                            raise
                book = snapshot_to_grimmlink(current_book) if current_book and (
                    current_book.display_percent is not None or current_book.native_location is not None
                ) else None
                if progress_revision(snapshot.book_hash, book, native) != expected_revision:
                    return {
                        "status": "conflict", "updated": False, "conflictDetected": True,
                        "conflictReason": "position_changed",
                        "message": "Progress changed since the last pull. Review both positions again.",
                    }
            conflict = self._timestamp_conflict(snapshot, current_book)
            if conflict is not None:
                return conflict
            if snapshot.is_reflowable and not snapshot.cfi and not snapshot.xpointer:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="EPUB progress requires a CFI or KOReader XPointer.",
                )
            has_official_projection = not (
                snapshot.is_reflowable
                and not snapshot.cfi
                and not (snapshot.native_location or "").lower().startswith("epubcfi(")
            )
            if has_official_projection:
                try:
                    await self.official_client.update_book_progress(
                        snapshot.book_id, self._projection_payload(snapshot), bearer,
                    )
                except OfficialClientError as exc:
                    raise self._upstream_error(exc) from exc
            native_sync = "not-requested"
            if creds.username and creds.md5_key:
                if snapshot.is_fixed_page or snapshot.xpointer:
                    try:
                        await self.official_client.update_koreader_progress(
                            self._koreader_payload(snapshot), creds.username, creds.md5_key,
                        )
                        native_sync = "synced"
                    except OfficialClientError as exc:
                        logger.warning("Native KOReader progress sync failed after Book API projection=%s: %s", has_official_projection, type(exc).__name__)
                        native_sync = "failed"
                        if not has_official_projection:
                            raise self._upstream_error(exc) from exc
                elif snapshot.is_reflowable:
                    native_sync = "skipped-xpointer-required"
            elif not has_official_projection:
                raise HTTPException(
                    status_code=status.HTTP_501_NOT_IMPLEMENTED,
                    detail="This EPUB update contains only a KOReader XPointer; a linked KOSync identity is required.",
                )
            read_status = await self._mark_reading_if_started(
                snapshot.book_id,
                bearer,
                (has_official_projection or native_sync == "synced")
                and (snapshot.current_page is not None or bool(snapshot.native_location)),
            )
            await ProgressStateCache.put(owner_key, snapshot)
            return {
                "status": "progress updated",
                "projection": (
                    "official-book-api+reading-status" if read_status == "updated" and has_official_projection
                    else "official-book-api" if has_official_projection
                    else "koreader-native+reading-status" if read_status == "updated"
                    else "koreader-native"
                ),
                "nativeSync": native_sync,
                "readStatus": {
                    "status": read_status,
                    "value": "READING" if read_status == "updated" else None,
                    "source": "position",
                },
            }

        assert username is not None and md5_key is not None
        if snapshot.is_fixed_page:
            if snapshot.book_id is None:
                raise HTTPException(
                    status_code=status.HTTP_501_NOT_IMPLEMENTED,
                    detail="A verified bookId is required for PDF projection.",
                )
            try:
                projection_bearer, resolved_book_id, resolved_file_id, resolved_format = await self._resolve_bearer_book(
                    creds, snapshot.book_hash, snapshot.book_id,
                )
                snapshot.book_id = resolved_book_id
                snapshot.book_file_id = snapshot.book_file_id or resolved_file_id
                self._reconcile_identity(snapshot, resolved_file_id, resolved_format)
                if creds.bearer_token:
                    owner_key = f"user:{getattr(projection_bearer, 'user_id', '')}"
                prior = await ProgressStateCache.get(owner_key, snapshot.book_hash)
                current_book = self._book_progress_snapshot(
                    await self.official_client.get_book_by_id(
                        snapshot.book_id, projection_bearer,
                    ),
                    snapshot.book_hash, snapshot.book_id, snapshot.book_file_id, prior,
                )
            except OfficialClientError as exc:
                if getattr(exc, "status_code", None) == 404:
                    current_book = None
                else:
                    raise self._upstream_error(exc) from exc
            conflict = self._timestamp_conflict(snapshot, current_book)
            if conflict is not None:
                return conflict
            try:
                await self.official_client.update_book_progress(
                    snapshot.book_id, self._projection_payload(snapshot), projection_bearer,
                )
            except OfficialClientError as exc:
                raise self._upstream_error(exc) from exc
            await ProgressStateCache.put(owner_key, snapshot)
            return {"status": "progress updated", "projection": "official-book-api"}

        current = md5_current

        current_epoch = current.timestamp_epoch if current else None
        if not snapshot.force and current_epoch is not None:
            if snapshot.expected_updated_at is not None and snapshot.expected_updated_at != current_epoch:
                return self._conflict(current_epoch)
            if snapshot.timestamp_epoch is not None and snapshot.timestamp_epoch < current_epoch:
                return self._conflict(current_epoch)

        payload: dict[str, Any] = {
            "document": snapshot.book_hash,
            "bookHash": snapshot.book_hash,
            "bookId": snapshot.book_id,
            "bookFileId": snapshot.book_file_id,
            "fileFormat": snapshot.format,
            "progress": snapshot.native_location,
            "location": snapshot.native_location if snapshot.is_reflowable else None,
            "percentage": snapshot.official_fraction,
            "currentPage": snapshot.current_page,
            "totalPages": snapshot.total_pages,
            "device": snapshot.device,
            "deviceId": snapshot.device_id,
            "timestamp": snapshot.timestamp_epoch,
        }
        payload = {key: value for key, value in payload.items() if value is not None}
        try:
            result = await self.official_client.update_koreader_progress(payload, username, md5_key)
        except OfficialClientError as exc:
            raise self._upstream_error(exc) from exc

        read_status = "skipped"
        if snapshot.current_page is not None or snapshot.native_location:
            try:
                projection_bearer, resolved_book_id, _, _ = await self._resolve_bearer_book(
                    creds, snapshot.book_hash, snapshot.book_id,
                )
                read_status = await self._mark_reading_if_started(
                    resolved_book_id,
                    projection_bearer,
                    snapshot.current_page is not None or bool(snapshot.native_location),
                )
            except (HTTPException, OfficialClientError) as exc:
                logger.warning("Could not resolve EPUB identity for first-progress status: %s", type(exc).__name__)
                read_status = "failed"
        await ProgressStateCache.put(owner_key, snapshot)
        extras = {key: value for key, value in result.items() if key in {"updated", "message"}}
        response = {"status": "progress updated", **extras} if isinstance(result, dict) else {"status": "progress updated"}
        response["readStatus"] = {
            "status": read_status,
            "value": "READING" if read_status == "updated" else None,
            "source": "position",
        }
        if read_status == "updated":
            response["projection"] = "koreader-native+reading-status"
        return response

    async def _mark_reading_if_started(
        self, book_id: int, bearer: str, has_position: bool,
    ) -> str:
        """Mark an untouched book as READING after its first real position."""
        if not has_position:
            return "skipped"
        try:
            current = await self.official_client.get_book_by_id(book_id, bearer)
            if not isinstance(current, dict) or not isinstance(current.get("readStatus"), str):
                return "failed"
            if current.get("readStatus") != "UNREAD":
                return "unchanged"
            await self.official_client.update_read_status(book_id, "READING", bearer)
            confirmed = await self.official_client.get_book_by_id(book_id, bearer)
            if isinstance(confirmed, dict) and confirmed.get("readStatus") == "READING":
                return "updated"
            if isinstance(confirmed, dict) and confirmed.get("readStatus") in {
                "RE_READING", "READ", "PARTIALLY_READ", "PAUSED", "WONT_READ", "ABANDONED",
            }:
                return "unchanged"
            return "failed"
        except OfficialClientError as exc:
            logger.warning("Could not mark first reading position as READING: %s", type(exc).__name__)
            return "failed"

    @staticmethod
    def _timestamp_conflict(
        incoming: ProgressSnapshot, current: ProgressSnapshot | None,
    ) -> dict[str, Any] | None:
        current_epoch = current.timestamp_epoch if current else None
        if incoming.force or current_epoch is None:
            return None
        if incoming.expected_updated_at is not None and incoming.expected_updated_at != current_epoch:
            return ProgressService._conflict(current_epoch)
        if incoming.timestamp_epoch is not None and incoming.timestamp_epoch < current_epoch:
            return ProgressService._conflict(current_epoch)
        return None

    @staticmethod
    def _conflict(current_epoch: int) -> dict[str, Any]:
        return {
            "status": "conflict",
            "updated": False,
            "conflictDetected": True,
            "conflictReason": "position_changed",
            "expectedUpdatedAt": current_epoch,
            "message": "Remote progress is newer; retry with force=true to overwrite it.",
        }
