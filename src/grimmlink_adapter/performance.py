"""Request budgets and timing without logging URLs, credentials or book data."""

import asyncio
import logging
import time
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from grimmlink_adapter.config import settings

logger = logging.getLogger(__name__)
deadline: ContextVar[float | None] = ContextVar("upstream_deadline", default=None)
timings: ContextVar[dict[str, float] | None] = ContextVar("request_timings", default=None)
_active_spans: ContextVar[frozenset[str]] = ContextVar("active_spans", default=frozenset())
_reader_requests = 0
_active_transfers: dict[int, int] = {}
_WINDOW_SECONDS = 10


@lru_cache(maxsize=128)
def _activity(owner: int) -> deque[tuple[int, int, int, int]]:
    # The Adapter has one event loop. Keep counts only, never titles, paths or device IDs.
    return deque(maxlen=_WINDOW_SECONDS)


def record_activity(
    owner: int | None, *, scans: int = 0, syncs: int = 0, writes: int = 0,
) -> None:
    """Record completed work in one-second buckets, independently of dashboard visits."""
    if owner is None or not (scans or syncs or writes):
        return
    buckets = _activity(owner)
    now = int(time.monotonic())
    if buckets and buckets[-1][0] == now:
        _, previous_scans, previous_syncs, previous_writes = buckets.pop()
        scans += previous_scans
        syncs += previous_syncs
        writes += previous_writes
    buckets.append((now, scans, syncs, writes))


def activity_rates(owner: int) -> dict[str, float]:
    cutoff = int(time.monotonic()) - _WINDOW_SECONDS
    scans = syncs = writes = 0
    for tick, checked, synced, written in _activity(owner):
        if tick > cutoff:
            scans += checked
            syncs += synced
            writes += written
    return {"scan": scans / _WINDOW_SECONDS, "sync": syncs / _WINDOW_SECONDS, "write": writes / _WINDOW_SECONDS}


@contextmanager
def reader_transfer(owner: int) -> Iterator[None]:
    """Count concurrent, authenticated transfers without storing book or device IDs."""
    _active_transfers[owner] = _active_transfers.get(owner, 0) + 1
    try:
        yield
    finally:
        _active_transfers[owner] -= 1
        if not _active_transfers[owner]:
            del _active_transfers[owner]


def active_transfers(owner: int) -> int:
    return _active_transfers.get(owner, 0)


def reader_sync_active() -> bool:
    return _reader_requests > 0


def remaining_budget() -> float:
    end = deadline.get()
    return max(0.0, end - time.monotonic()) if end is not None else settings.OFFICIAL_CLIENT_TOTAL_TIMEOUT


@contextmanager
def measure(name: str) -> Iterator[None]:
    active = _active_spans.get()
    if name in active:
        yield
        return
    span_token = _active_spans.set(active | {name})
    start = time.monotonic()
    try:
        yield
    finally:
        values = timings.get()
        if values is not None:
            values[name] = values.get(name, 0.0) + (time.monotonic() - start) * 1000
        _active_spans.reset(span_token)


class MetadataPacer:
    """Yield between units of work when CPU time is high relative to elapsed time."""

    def __init__(self) -> None:
        self.target = settings.METADATA_CPU_TARGET_PERCENT / 100
        self.wall = time.monotonic()
        self.cpu = time.process_time()

    def delay(self) -> float:
        # Count CPU consumed by the adapter including SQLite and filesystem threads.
        # A busy foreground sync should slow the background worker too.
        now = time.monotonic()
        elapsed = now - self.wall
        if elapsed < 0.05 or self.target >= 1:
            return 0.0
        cpu = time.process_time()
        pause = min(0.25, max(0.0, (cpu - self.cpu) / self.target - elapsed))
        self.wall, self.cpu = now + pause, cpu
        return pause

    async def checkpoint(self) -> None:
        if pause := self.delay():
            await asyncio.sleep(pause)


class RequestTimingMiddleware:
    """Share an upstream time budget across auth, retries and service calls.

    The deadline bounds upstream calls, not streamed download bodies. Timings
    overlap (e.g. auth includes HTTP); they are diagnostic, not additive.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        start = time.monotonic()
        end_token = deadline.set(start + settings.OFFICIAL_CLIENT_TOTAL_TIMEOUT)
        values: dict[str, float] = {}
        timing_token = timings.set(values)
        status = 500
        first_byte_ms: float | None = None

        async def timed_send(message: Message) -> None:
            nonlocal status, first_byte_ms
            if message["type"] == "http.response.start":
                status = message["status"]
                if status == 401:
                    from grimmlink_adapter.state.adapter_sessions import AdapterSessionStore

                    for name, value in scope.get("headers", []):
                        if name.lower() == b"authorization" and value.lower().startswith(b"bearer "):
                            await AdapterSessionStore.invalidate_reader_bearer(value[7:].decode("latin-1").strip())
                            break
            elif message["type"] == "http.response.body" and message.get("body") and first_byte_ms is None:
                first_byte_ms = (time.monotonic() - start) * 1000
            await send(message)

        global _reader_requests
        reader = scope.get("path", "").startswith((
            "/api/grimmlink/v2/device/", "/api/grimmlink/v2/progress/",
            "/api/grimmlink/v2/syncs/", "/api/grimmlink/v2/books/",
            "/api/grimmlink/v2/shelf-sync/", "/api/grimmlink/v2/shelves/",
        ))
        if reader:
            _reader_requests += 1
        try:
            await self.app(scope, receive, timed_send)
        finally:
            if reader:
                _reader_requests -= 1
            elapsed = (time.monotonic() - start) * 1000
            route = getattr(scope.get("route"), "path", "unmatched")
            log = logger.info if elapsed >= settings.SLOW_REQUEST_MS else logger.debug
            log(
                "Request timing method=%s route=%s status=%s total_ms=%.1f auth_ms=%.1f "
                "auth_wait_ms=%.1f upstream_ms=%.1f db_ms=%.1f first_byte_ms=%.1f",
                scope["method"], route, status, elapsed, values.get("auth", 0),
                values.get("auth_wait", 0), values.get("upstream", 0), values.get("db", 0),
                first_byte_ms if first_byte_ms is not None else -1.0,
            )
            timings.reset(timing_token)
            deadline.reset(end_token)
