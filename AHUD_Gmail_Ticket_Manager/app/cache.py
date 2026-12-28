from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, TypeVar

from .settings import settings

logger = logging.getLogger("ahud.cache")

T = TypeVar("T")


class _CacheEntry:
    __slots__ = ("value", "created_at", "expires_at", "stale_until")

    def __init__(self, value: Any, ttl_seconds: float, swr_seconds: float) -> None:
        now = time.monotonic()
        self.value = value
        self.created_at = now
        self.expires_at = now + ttl_seconds
        self.stale_until = self.expires_at + swr_seconds


class ScopedTTLCache:
    """Thread-safe in-memory TTL cache with stale-while-revalidate & single-flight locks.

    Every key MUST include the authenticated user's scope/identity so admin and
    employee responses are never shared across authorization boundaries.
    """

    def __init__(self, default_ttl: float = 30.0, swr_seconds: float = 15.0) -> None:
        self._default_ttl = max(1.0, float(default_ttl))
        self._swr_seconds = max(0.0, float(swr_seconds))
        self._store: dict[str, _CacheEntry] = {}
        self._lock = threading.RLock()
        self._key_locks: dict[str, threading.Lock] = {}
        self._refreshing: set[str] = set()
        self._version = 0

    def _get_key_lock(self, key: str) -> threading.Lock:
        with self._lock:
            lock = self._key_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._key_locks[key] = lock
            return lock

    def get_or_compute(
        self,
        key: str,
        loader: Callable[[], T],
        ttl_seconds: float | None = None,
    ) -> T:
        ttl = self._default_ttl if ttl_seconds is None else max(1.0, float(ttl_seconds))
        now = time.monotonic()

        with self._lock:
            entry = self._store.get(key)
            if entry is not None:
                if now < entry.expires_at:
                    logger.info("CACHE HIT key=%s", key)
                    return entry.value
                if now < entry.stale_until:
                    logger.info("CACHE STALE-HIT (revalidating) key=%s", key)
                    if key not in self._refreshing:
                        self._refreshing.add(key)
                        version_snapshot = self._version
                        t = threading.Thread(
                            target=self._background_refresh,
                            args=(key, loader, ttl, version_snapshot),
                            daemon=True,
                        )
                        t.start()
                    return entry.value

        # Single-flight protection against duplicate simultaneous DB queries.
        key_lock = self._get_key_lock(key)
        with key_lock:
            now = time.monotonic()
            with self._lock:
                entry = self._store.get(key)
                if entry is not None and now < entry.expires_at:
                    logger.info("CACHE HIT (post-lock) key=%s", key)
                    return entry.value
                version_snapshot = self._version

            logger.info("CACHE MISS key=%s", key)
            value = loader()

            with self._lock:
                # Only store if cache was not invalidated while loading.
                if self._version == version_snapshot:
                    self._store[key] = _CacheEntry(value, ttl, self._swr_seconds)
            return value

    def _background_refresh(
        self,
        key: str,
        loader: Callable[[], Any],
        ttl: float,
        version_snapshot: int,
    ) -> None:
        try:
            value = loader()
            with self._lock:
                if self._version == version_snapshot:
                    self._store[key] = _CacheEntry(value, ttl, self._swr_seconds)
                    logger.info("CACHE REVALIDATED key=%s", key)
        except Exception as exc:
            logger.warning("CACHE REVALIDATE FAILED key=%s err=%s", key, exc)
        finally:
            with self._lock:
                self._refreshing.discard(key)

    def invalidate_all(self, reason: str = "mutation") -> int:
        with self._lock:
            count = len(self._store)
            self._store.clear()
            self._refreshing.clear()
            self._version += 1
        logger.info("CACHE INVALIDATED reason=%s cleared=%d", reason, count)
        return count

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "entries": len(self._store),
                "ttl_seconds": self._default_ttl,
                "swr_seconds": self._swr_seconds,
                "version": self._version,
            }


def make_user_scope_key(user: Any) -> str:
    """Build a unique authorization scope key for the authenticated user."""
    if getattr(user, "is_admin", False):
        return f"admin:{getattr(user, 'username', '')}:{getattr(user, 'role', '')}"
    ids = ",".join(sorted(getattr(user, "assignee_ids", ()) or ()))
    return f"emp:{getattr(user, 'username', '')}:{ids}"


app_cache = ScopedTTLCache(default_ttl=float(getattr(settings, "cache_ttl_seconds", 30)))
