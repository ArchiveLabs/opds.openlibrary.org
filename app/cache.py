from __future__ import annotations

import asyncio
import hashlib
import json
import random
import time
import zlib
from typing import Any, Callable, Coroutine, Protocol, runtime_checkable

from pymemcache.client.base import PooledClient

from app.config import CACHE_ENABLED, MEMCACHE_HOST, MEMCACHE_PORT
from app.logger import get_logger

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# TTL constants (module-level — pure data)
# ---------------------------------------------------------------------------

# Ten minutes: Trending is an hourly sum, and nothing on the front page moves
# faster than that. The warmer (app/routes/opds.py) re-renders the pages
# readers asked for every eight, so a page read once a day stays warm.
TTL_HOME_DEFAULT_SECONDS    = 10 * 60
TTL_HOME_NONDEFAULT_SECONDS = 10 * 60
TTL_BOOK_SECONDS            = 6 * 60 * 60
TTL_AUTHOR_INFO_SECONDS     = 24 * 60 * 60
# A day: an author's list moves slowly, and the author routes are what
# crawlers walk, so every hour they are not cached is a crawl upstream.
TTL_AUTHOR_CATALOG_SECONDS  = 24 * 60 * 60
# A genre's authors (/genres/authors): who its readers read moves slowly.
TTL_GENRE_AUTHORS_SECONDS   = 24 * 60 * 60
TTL_LANG_OPTIONS_SECONDS    = 7 * 24 * 60 * 60   # 7 days
# Language facet counts (ebook_edition_count per language) come from
# ``languages.json`` and change glacially — at most a few new languages or
# count jumps per week. 7 days is plenty; users still get fresh counts well
# within a typical content-rotation cycle.
TTL_LANG_COUNTS_SECONDS     = 7 * 24 * 60 * 60

# How long an author's record and the language counts stay in the cache after
# they are out of date. A reader gets the old value at once and a refresh
# starts in the background, so a slow or failing Open Library (a 503 after
# 9 s, a timeout after 10 s) never holds a page. Memcached reads an expiry
# above 30 days as a Unix timestamp, and ``_jitter`` adds up to 10 %, so
# keep these below 27 days.
TTL_AUTHOR_INFO_STALE_SECONDS = 21 * 24 * 60 * 60
TTL_LANG_COUNTS_STALE_SECONDS = 21 * 24 * 60 * 60

# A search's answer (the books, in their order) is kept for six hours and
# served a day more while it is fetched again: what Open Library answers moves
# slowly, and a search is 4 to 6 seconds of Solr. Whether a copy is out on
# loan does not ride in it: that is the loan table's (app/loans.py), read at
# every serve. Before, the answer was fresh for two minutes because the loan
# states were in it, and a reader on a quiet service waited for Solr at each
# launch.
TTL_SEARCH_ANSWER_SECONDS       = 6 * 60 * 60
TTL_SEARCH_ANSWER_STALE_SECONDS = 24 * 60 * 60
# In the order of trending the answer itself moves: an hourly sum, as on the
# front page, so ten minutes as there.
TTL_SEARCH_TRENDING_SECONDS     = 10 * 60
# A search of public domain books alone (ebook_access:public, as the readers'
# Classic shelves ask for them): the list changes slowly, so five hours in
# every order, trending too.
TTL_SEARCH_PUBLIC_SECONDS       = 5 * 60 * 60
# A feed as rendered for one answer and one set of loan states. An hour: a
# set of states that came once comes again only while the same copies are
# out, and the entry is found by what it was rendered from, so it cannot be
# out of date.
TTL_SEARCH_FEED_SECONDS         = 60 * 60
# The loan state of one Archive item. Ninety seconds: a borrow elsewhere
# shows up at the next serve after that, and until then every feed that
# lists the item reads it here and asks nobody.
TTL_LOAN_SECONDS                = 90
# A work's editions feed (/works/{olid}/editions). The loan states in it come
# from /search/editions.json, not from the loan table, so the list is kept
# for five minutes only. The order of the best offer needs the full list, so
# the full list is kept. A miss costs about 4 s (one call for each 100
# editions): for an hour after the five minutes, a reader gets the old list
# at once and a refresh starts in the background.
TTL_WORK_EDITIONS_SECONDS       = 5 * 60
TTL_WORK_EDITIONS_STALE_SECONDS = 60 * 60

# Stale-while-revalidate window: after fresh_ttl elapses, served value is
# returned immediately and a background refresh kicks off. stale_ttl caps how
# long the stale value survives if no traffic triggers refresh.
TTL_HOME_DEFAULT_STALE_SECONDS = 30 * 60

LANG_OPTIONS_KEY = "opds:lang_options"

_COMPRESSION_THRESHOLD = 10240  # 10 KB

# Backoff window after a memcached op fails. Prevents per-request reconnect storms
# when memcached is down. New connection attempts gated by monotonic clock.
_MEMCACHE_RECONNECT_BACKOFF_SECONDS = 5.0


# ---------------------------------------------------------------------------
# Pure helpers (module-level — no state)
# ---------------------------------------------------------------------------

def _jitter(ttl: int, pct: float = 0.10) -> int:
    delta = int(ttl * pct)
    return ttl + random.randint(-delta, delta)


def make_key(endpoint: str, params: dict[str, Any]) -> str:
    """Build opds:{endpoint}:{sha1(sorted_params)} — always include `access` param for security."""
    canonical = json.dumps(params, sort_keys=True, separators=(",", ":"), default=str)
    digest = hashlib.sha1(canonical.encode()).hexdigest()
    return f"opds:{endpoint}:{digest}"


# ---------------------------------------------------------------------------
# CacheBackend Protocol (interface)
# ---------------------------------------------------------------------------

@runtime_checkable
class CacheBackend(Protocol):
    """Minimal interface all cache backends must satisfy."""

    def get(self, key: str) -> dict | None: ...

    def set(self, key: str, value: dict, ttl: int) -> None: ...

    def get_many(self, keys: list[str]) -> dict[str, dict]: ...

    def set_many(self, values: dict[str, dict], ttl: int) -> None: ...

    async def cached(
        self,
        key: str,
        ttl: int,
        fetch: Callable[[], Coroutine[Any, Any, dict]],
        is_valid: Callable[[dict], bool] | None = None,
    ) -> dict: ...

    async def cached_swr(
        self,
        key: str,
        fresh_ttl: int,
        stale_ttl: int,
        fetch: Callable[[], Coroutine[Any, Any, dict]],
        is_valid: Callable[[dict], bool] | None = None,
    ) -> dict: ...

    async def refresh_swr(
        self,
        key: str,
        fresh_ttl: int,
        stale_ttl: int,
        fetch: Callable[[], Coroutine[Any, Any, dict]],
        is_valid: Callable[[dict], bool] | None = None,
    ) -> None: ...

    def claim(self, name: str, seconds: int) -> bool: ...


# ---------------------------------------------------------------------------
# NullCacheBackend — no-op, used when CACHE_ENABLED=false or in tests
# ---------------------------------------------------------------------------

class NullCacheBackend:
    """No-op cache backend. All reads miss; writes are discarded. fetch() always called."""

    def get(self, key: str) -> dict | None:
        return None

    def set(self, key: str, value: dict, ttl: int) -> None:
        return

    def get_many(self, keys: list[str]) -> dict[str, dict]:
        return {}

    def set_many(self, values: dict[str, dict], ttl: int) -> None:
        return

    async def cached(
        self,
        key: str,
        ttl: int,
        fetch: Callable[[], Coroutine[Any, Any, dict]],
        is_valid: Callable[[dict], bool] | None = None,
    ) -> dict:
        return await fetch()

    async def cached_swr(
        self,
        key: str,
        fresh_ttl: int,
        stale_ttl: int,
        fetch: Callable[[], Coroutine[Any, Any, dict]],
        is_valid: Callable[[dict], bool] | None = None,
    ) -> dict:
        return await fetch()

    async def refresh_swr(
        self,
        key: str,
        fresh_ttl: int,
        stale_ttl: int,
        fetch: Callable[[], Coroutine[Any, Any, dict]],
        is_valid: Callable[[dict], bool] | None = None,
    ) -> None:
        return

    def claim(self, name: str, seconds: int) -> bool:
        return True


# ---------------------------------------------------------------------------
# MemcachedBackend — production backend with stampede protection
# ---------------------------------------------------------------------------

class MemcachedBackend:
    """Memcached-backed cache with two-layer stampede protection.

    Layer 1 — asyncio.Lock: coalesces concurrent coroutines within one worker.
    Layer 2 — Memcached add-lock: prevents multiple worker processes from
               fetching the same key simultaneously on expiry.
    """

    def __init__(self) -> None:
        self._client: PooledClient | None = None
        self._reconnect_after: float = 0.0
        self._locks: dict[str, asyncio.Lock] = {}
        self._refreshing: set[str] = set()

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _get_client(self) -> PooledClient | None:
        if self._client is not None:
            return self._client
        if time.monotonic() < self._reconnect_after:
            return None
        logger.info("memcached connecting to %s:%s", MEMCACHE_HOST, MEMCACHE_PORT)
        try:
            self._client = PooledClient(
                (MEMCACHE_HOST, MEMCACHE_PORT),
                max_pool_size=10,
                connect_timeout=1.0,
                timeout=1.0,
                ignore_exc=True,
            )
            return self._client
        except Exception as exc:
            self._invalidate_client(exc)
            return None

    def _invalidate_client(self, exc: BaseException) -> None:
        """Drop the cached client and arm reconnect backoff after an op failure.

        ``PooledClient(ignore_exc=True)`` does not catch raw socket errors like
        ``ConnectionRefusedError`` raised by ``_connect``. When memcached is
        unreachable, every request retries the same broken pool. Resetting the
        client forces a rebuild after the backoff window — calls in between
        skip memcached and run uncached.
        """
        was_active = self._client is not None
        self._client = None
        self._reconnect_after = time.monotonic() + _MEMCACHE_RECONNECT_BACKOFF_SECONDS
        if was_active:
            logger.warning(
                "Memcached op failed (%s:%s): %s — disabling cache for %.1fs",
                MEMCACHE_HOST, MEMCACHE_PORT, exc, _MEMCACHE_RECONNECT_BACKOFF_SECONDS,
            )

    def _serialize(self, value: dict) -> bytes:
        raw = json.dumps(value, separators=(",", ":")).encode()
        if len(raw) > _COMPRESSION_THRESHOLD:
            return b"z:" + zlib.compress(raw, level=6)
        return b"j:" + raw

    def _deserialize(self, data: bytes) -> dict | None:
        try:
            if data.startswith(b"z:"):
                return json.loads(zlib.decompress(data[2:]))
            if data.startswith(b"j:"):
                return json.loads(data[2:])
        except Exception:
            pass
        return None

    def _acquire_distributed_lock(self, key: str, expire: int = 30) -> bool:
        """Try to acquire a cross-process lock via Memcached add. Returns True if acquired."""
        client = self._get_client()
        if client is None:
            return True  # no Memcached → act as if we own the lock
        try:
            return bool(client.add(f"{key}:lock", b"1", expire=expire))
        except Exception as exc:
            self._invalidate_client(exc)
            return True  # unexpected failure → fall through, accept possible double-fetch

    def _release_distributed_lock(self, key: str) -> None:
        client = self._get_client()
        if client is None:
            return
        try:
            client.delete(f"{key}:lock")
        except Exception as exc:
            self._invalidate_client(exc)  # TTL will clean up the lock entry

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def get(self, key: str) -> dict | None:
        client = self._get_client()
        if client is None:
            return None
        try:
            raw = client.get(key)
        except Exception as exc:
            logger.warning("cache get error key=%s: %s", key, exc)
            self._invalidate_client(exc)
            return None
        if raw is None:
            logger.info("cache MISS key=%s", key)
            return None
        result = self._deserialize(raw)
        if result is None:
            logger.error("cache decode error key=%s", key)
            return None
        logger.info("cache HIT key=%s", key)
        return result

    def set(self, key: str, value: dict, ttl: int) -> None:
        client = self._get_client()
        if client is None:
            return
        try:
            client.set(key, self._serialize(value), expire=_jitter(ttl))
        except Exception as exc:
            logger.warning("cache set error key=%s: %s", key, exc)
            self._invalidate_client(exc)

    def get_many(self, keys: list[str]) -> dict[str, dict]:
        """The entries of *keys* that are there, in one round trip."""
        client = self._get_client()
        if client is None or not keys:
            return {}
        try:
            found = client.get_many(keys) or {}
        except Exception as exc:
            logger.warning("cache get_many error (%d keys): %s", len(keys), exc)
            self._invalidate_client(exc)
            return {}
        out: dict[str, dict] = {}
        for key, raw in found.items():
            value = self._deserialize(raw)
            if value is not None:
                out[key.decode() if isinstance(key, bytes) else key] = value
        return out

    def set_many(self, values: dict[str, dict], ttl: int) -> None:
        """Stores every entry of *values* for *ttl*, in one round trip."""
        client = self._get_client()
        if client is None or not values:
            return
        try:
            client.set_many({k: self._serialize(v) for k, v in values.items()}, expire=_jitter(ttl))
        except Exception as exc:
            logger.warning("cache set_many error (%d keys): %s", len(values), exc)
            self._invalidate_client(exc)

    def _delete(self, key: str) -> None:
        """Best-effort delete used to evict invalid cache entries."""
        client = self._get_client()
        if client is None:
            return
        try:
            client.delete(key)
        except Exception as exc:
            logger.warning("cache delete error key=%s: %s", key, exc)
            self._invalidate_client(exc)

    async def cached(
        self,
        key: str,
        ttl: int,
        fetch: Callable[[], Coroutine[Any, Any, dict]],
        is_valid: Callable[[dict], bool] | None = None,
    ) -> dict:
        """Cache-or-fetch with optional value validation.

        When ``is_valid`` is supplied it gates both cache reads and writes:
        a HIT that fails validation is treated as a MISS (and discarded so
        future requests don't keep returning the poisoned entry), and a
        fetched value that fails validation is returned to the caller but
        never written to memcached. Prevents blank/error responses (e.g.
        ``groups=[]`` from a transient upstream outage) from being pinned
        for the full TTL.
        """

        def _valid(v: dict) -> bool:
            return is_valid is None or is_valid(v)

        try:
            result = self.get(key)
            if result is not None and _valid(result):
                return result
            if result is not None:
                logger.info("cache invalid entry, discarding key=%s", key)
                self._delete(key)

            async with self._locks.setdefault(key, asyncio.Lock()):
                result = self.get(key)
                if result is not None and _valid(result):
                    return result
                if result is not None:
                    self._delete(key)

                got_distributed_lock = self._acquire_distributed_lock(key)
                if not got_distributed_lock:
                    # Another worker holds the lock — poll until it fills the cache or times out.
                    # 15 × 200ms = 3s max wait, covers typical OL API response times.
                    for _ in range(15):
                        await asyncio.sleep(0.2)
                        result = self.get(key)
                        if result is not None and _valid(result):
                            return result
                    # Lock holder took >3s or crashed — fall through and fetch.

                try:
                    result = await fetch()
                    if _valid(result):
                        self.set(key, result, ttl)
                    else:
                        logger.info("cache skip write (invalid result) key=%s", key)
                    return result
                finally:
                    if got_distributed_lock:
                        self._release_distributed_lock(key)
        except Exception as exc:
            logger.warning("cache layer failed key=%s: %s — fetching uncached", key, exc)
            return await fetch()

    # ------------------------------------------------------------------
    # Stale-while-revalidate
    # ------------------------------------------------------------------

    def _set_swr(self, key: str, value: dict, fresh_ttl: int, stale_ttl: int) -> None:
        self.set(key, {"v": value, "exp": time.time() + fresh_ttl}, stale_ttl)

    async def _refresh_in_background(
        self,
        key: str,
        fresh_ttl: int,
        stale_ttl: int,
        fetch: Callable[[], Coroutine[Any, Any, dict]],
        is_valid: Callable[[dict], bool] | None = None,
    ) -> None:
        try:
            if not self._acquire_distributed_lock(key, expire=max(fresh_ttl, 30)):
                return
            try:
                fresh = await fetch()
                if is_valid is None or is_valid(fresh):
                    self._set_swr(key, fresh, fresh_ttl, stale_ttl)
                else:
                    logger.info("cache swr skip write (invalid refresh) key=%s", key)
            finally:
                self._release_distributed_lock(key)
        except Exception as exc:
            logger.warning("cache swr refresh failed key=%s: %s", key, exc)
        finally:
            self._refreshing.discard(key)

    async def cached_swr(
        self,
        key: str,
        fresh_ttl: int,
        stale_ttl: int,
        fetch: Callable[[], Coroutine[Any, Any, dict]],
        is_valid: Callable[[dict], bool] | None = None,
    ) -> dict:
        """Stale-while-revalidate. Hot/stale hits return immediately; stale hits
        spawn a background refresh. Misses block-fetch with stampede protection.

        When ``is_valid`` is supplied, cache entries failing validation are
        discarded on read and never written, so blank responses cannot poison
        the cache for the full TTL.
        """

        def _valid(v: dict) -> bool:
            return is_valid is None or is_valid(v)

        try:
            wrapped = self.get(key)
            if isinstance(wrapped, dict) and "v" in wrapped:
                if _valid(wrapped["v"]):
                    if time.time() < wrapped.get("exp", 0):
                        return wrapped["v"]
                    if key not in self._refreshing:
                        self._refreshing.add(key)
                        asyncio.create_task(
                            self._refresh_in_background(key, fresh_ttl, stale_ttl, fetch, is_valid)
                        )
                    return wrapped["v"]
                # Cached value is invalid (e.g. previously-poisoned blank entry) — evict and refetch.
                logger.info("cache swr invalid entry, discarding key=%s", key)
                self._delete(key)

            async with self._locks.setdefault(key, asyncio.Lock()):
                wrapped = self.get(key)
                if isinstance(wrapped, dict) and "v" in wrapped and _valid(wrapped["v"]):
                    return wrapped["v"]
                if isinstance(wrapped, dict) and "v" in wrapped:
                    self._delete(key)

                got_lock = self._acquire_distributed_lock(key)
                if not got_lock:
                    for _ in range(15):
                        await asyncio.sleep(0.2)
                        wrapped = self.get(key)
                        if isinstance(wrapped, dict) and "v" in wrapped and _valid(wrapped["v"]):
                            return wrapped["v"]

                try:
                    result = await fetch()
                    if _valid(result):
                        self._set_swr(key, result, fresh_ttl, stale_ttl)
                    else:
                        logger.info("cache swr skip write (invalid result) key=%s", key)
                    return result
                finally:
                    if got_lock:
                        self._release_distributed_lock(key)
        except Exception as exc:
            logger.warning("cache swr failed key=%s: %s — fetching uncached", key, exc)
            return await fetch()


    async def refresh_swr(
        self,
        key: str,
        fresh_ttl: int,
        stale_ttl: int,
        fetch: Callable[[], Coroutine[Any, Any, dict]],
        is_valid: Callable[[dict], bool] | None = None,
    ) -> None:
        """Fetch and store now, however fresh the entry is: a warmer's door
        into ``cached_swr``'s entries. Skipped while a refresh of the key is
        already running in this worker or another."""
        if key in self._refreshing:
            return
        self._refreshing.add(key)
        await self._refresh_in_background(key, fresh_ttl, stale_ttl, fetch, is_valid)

    def claim(self, name: str, seconds: int) -> bool:
        """True for the one caller across every worker that gets ``name``
        for ``seconds``; the claim is not released, it lapses."""
        return self._acquire_distributed_lock(f"opds:claim:{name}", expire=seconds)


# ---------------------------------------------------------------------------
# Module-level singleton + FastAPI dependency
# ---------------------------------------------------------------------------

_backend: CacheBackend = MemcachedBackend() if CACHE_ENABLED else NullCacheBackend()


def get_cache() -> CacheBackend:
    """FastAPI dependency — returns the active cache backend singleton."""
    return _backend
