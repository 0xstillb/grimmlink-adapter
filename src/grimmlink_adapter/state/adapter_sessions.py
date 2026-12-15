"""Short-lived Adapter bearer sessions for v2 clients.

Session secrets, KOReader MD5 credentials, and management UI JWT credentials
are kept in process memory only. A restart revokes all sessions.
"""

from __future__ import annotations

import asyncio
import hashlib
import secrets
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta


@dataclass(frozen=True, repr=False)
class AdapterSession:
    username: str
    md5_key: str | None
    user_id: int
    expires_at: datetime
    official_access_token: str | None = None
    official_refresh_token: str | None = None
    scope: str = "api"
    interactive: bool = False

    def __repr__(self) -> str:
        return (
            f"AdapterSession(username={self.username!r}, credentials=[REDACTED], "
            f"user_id={self.user_id}, expires_at={self.expires_at.isoformat()!r})"
        )


class AdapterSessionStore:
    """In-memory session store keyed by a one-way hash of the bearer token."""

    _sessions: dict[str, AdapterSession] = {}
    _reader_bearers: dict[str, tuple[str, float]] = {}
    _lock = asyncio.Lock()
    DEFAULT_TTL_SECONDS = 8 * 60 * 60

    @classmethod
    async def get_reader_bearer(cls, token: str, session: AdapterSession) -> str | None:
        key = hashlib.sha256(token.encode("utf-8")).hexdigest()
        async with cls._lock:
            entry = cls._reader_bearers.get(key)
            if cls._sessions.get(key) != session or session.expires_at <= datetime.now(UTC):
                cls._reader_bearers.pop(key, None)
                return None
            if entry and entry[1] > time.monotonic():
                return entry[0]
            cls._reader_bearers.pop(key, None)
            return None

    @classmethod
    async def cache_reader_bearer(cls, token: str, session: AdapterSession, bearer: str) -> None:
        from grimmlink_adapter.official.auth import parse_jwt_expiry

        expiry = parse_jwt_expiry(bearer)
        ttl = min(60.0, max(0.0, expiry - time.time() - 60)) if expiry is not None else 60.0
        key = hashlib.sha256(token.encode("utf-8")).hexdigest()
        async with cls._lock:
            if ttl > 0 and cls._sessions.get(key) == session and session.expires_at > datetime.now(UTC):
                cls._reader_bearers[key] = (bearer, time.monotonic() + ttl)

    @classmethod
    async def invalidate_reader_bearer(cls, token: str) -> None:
        key = hashlib.sha256(token.encode("utf-8")).hexdigest()
        async with cls._lock:
            cls._reader_bearers.pop(key, None)

    @classmethod
    async def create(
        cls, username: str, md5_key: str, user_id: int,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
    ) -> tuple[str, AdapterSession]:
        token = secrets.token_urlsafe(32)
        expires_at = datetime.now(UTC) + timedelta(seconds=ttl_seconds)
        session = AdapterSession(username, md5_key, user_id, expires_at)
        async with cls._lock:
            cls._purge_expired()
            cls._sessions[hashlib.sha256(token.encode("utf-8")).hexdigest()] = session
        return token, session

    @classmethod
    async def create_official(
        cls, username: str, user_id: int, access_token: str, refresh_token: str | None,
        *, scope: str = "api", interactive: bool = False,
    ) -> tuple[str, AdapterSession]:
        token = secrets.token_urlsafe(32)
        session = AdapterSession(
            username, None, user_id,
            datetime.now(UTC) + timedelta(seconds=cls.DEFAULT_TTL_SECONDS),
            access_token, refresh_token, scope, interactive,
        )
        async with cls._lock:
            cls._purge_expired()
            cls._sessions[hashlib.sha256(token.encode("utf-8")).hexdigest()] = session
        return token, session

    @classmethod
    async def update_official(
        cls, token: str, current: AdapterSession, access_token: str, refresh_token: str | None,
    ) -> AdapterSession:
        from dataclasses import replace

        updated = replace(current, official_access_token=access_token, official_refresh_token=refresh_token)
        async with cls._lock:
            key = hashlib.sha256(token.encode("utf-8")).hexdigest()
            if cls._sessions.get(key) != current or current.expires_at <= datetime.now(UTC):
                raise ValueError("Adapter session is invalid or expired")
            cls._sessions[key] = updated
        return updated

    @classmethod
    async def get(cls, token: str) -> AdapterSession | None:
        key = hashlib.sha256(token.encode("utf-8")).hexdigest()
        async with cls._lock:
            cls._purge_expired()
            return cls._sessions.get(key)

    @classmethod
    async def revoke(cls, token: str) -> bool:
        key = hashlib.sha256(token.encode("utf-8")).hexdigest()
        async with cls._lock:
            cls._reader_bearers.pop(key, None)
            return cls._sessions.pop(key, None) is not None

    @classmethod
    def _purge_expired(cls) -> None:
        now = datetime.now(UTC)
        for key, session in list(cls._sessions.items()):
            if session.expires_at <= now:
                del cls._sessions[key]
                cls._reader_bearers.pop(key, None)
