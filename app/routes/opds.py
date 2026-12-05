from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Literal, Optional
import asyncio
import copy
import dataclasses
import hashlib
import json
import re
import time
import inspect

import httpx
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from fastapi.responses import JSONResponse, Response

from pyopds2 import Catalog, Link, Metadata, Navigation
from pyopds2_openlibrary import (
    AuthorInfo,
    GenreAuthor,
    GenreNavigation,
    OpenLibraryDataProvider,
    REL_SORT_POPULAR,
    author_photo_links,
    author_portrait_link,
    browse_target,
    category_navigation,
    featured_genre,
    genre_query,
    fetch_author_info,
    fetch_genre_authors,
    interleave_genre_authors,
    reading_interest,
    READING_INTERESTS,
    apply_loan_states,
    loan_items,
    loan_states_of,
    public_domain_only,
    search_response_data,
    search_response_of,
)

import pyopds2_openlibrary as _ol_module

try:
    from pyopds2_openlibrary import canonical_language
except ImportError:  # an older pyopds2_openlibrary: one code, passed through as is
    def canonical_language(raw: Optional[str]) -> Optional[str]:
        return raw or None

from pyopds2_openlibrary import canonical_provider, lists_recordings

try:
    from pyopds2_openlibrary import canonical_media_type, canonical_mode
except ImportError:  # an older pyopds2_openlibrary: one value, passed through as is
    def canonical_mode(raw: Optional[str]) -> str:
        return raw or "everything"

    def canonical_media_type(raw: Optional[str]) -> Optional[str]:
        return raw or None
from app.cache import (
    CacheBackend,
    LANG_OPTIONS_KEY,
    TTL_AUTHOR_INFO_SECONDS,
    TTL_AUTHOR_INFO_STALE_SECONDS,
    TTL_GENRE_AUTHORS_SECONDS,
    TTL_AUTHOR_CATALOG_SECONDS,
    TTL_BOOK_SECONDS,
    TTL_HOME_DEFAULT_SECONDS,
    TTL_HOME_DEFAULT_STALE_SECONDS,
    TTL_HOME_NONDEFAULT_SECONDS,
    TTL_LANG_COUNTS_SECONDS,
    TTL_LANG_COUNTS_STALE_SECONDS,
    TTL_LANG_OPTIONS_SECONDS,
    TTL_SEARCH_ANSWER_SECONDS,
    TTL_SEARCH_ANSWER_STALE_SECONDS,
    TTL_SEARCH_FEED_SECONDS,
    TTL_SEARCH_PUBLIC_SECONDS,
    TTL_SEARCH_TRENDING_SECONDS,
    TTL_WORK_EDITIONS_SECONDS,
    TTL_WORK_EDITIONS_STALE_SECONDS,
    get_cache,
    make_key,
)
from app.config import (
    CACHE_ENABLED,
    ENVIRONMENT,
    OL_BASE_URL,
    OL_REQUEST_TIMEOUT,
    OL_USER_AGENT,
    OPDS_BASE_URL,
    OPDS_MEDIA_TYPE,
    OPDS_PUB_MEDIA_TYPE,
)
import sentry_sdk

from app.author_descriptions import author_description, author_item
from app.exceptions import AuthorNotFound, EditionNotFound, UpstreamBusy, UpstreamError, WorkNotFound
from app import loans
from app.logger import get_logger

logger = get_logger(__name__)

router = APIRouter()


def _safe_total(value: object) -> int:
    """Return a non-negative integer total for pagination safety."""
    if isinstance(value, int) and value >= 0:
        return value
    return 0


def _base_url(request: Request) -> str:
    if OPDS_BASE_URL:
        return OPDS_BASE_URL.rstrip("/")
    return str(request.base_url).rstrip("/")


def _common_links(base: str) -> list[Link]:
    """Links shared across catalog responses (search template, shelf, profile)."""
    return [
        Link(rel="search", href=f"{base}/search{{?query,language,mode,media_type,limit}}", type=OPDS_MEDIA_TYPE, templated=True),
        Link(rel="http://opds-spec.org/shelf",
             href="https://archive.org/services/loans/loan/?action=user_bookshelf",
             type=OPDS_MEDIA_TYPE),
        Link(rel="profile",
             href="https://archive.org/services/loans/loan/?action=user_profile",
             type="application/opds-profile+json"),
    ]


# Sorts an author page accepts: Open Library search.json sort keys.
AuthorSort = Literal[
    "rating", "readinglog", "want_to_read", "already_read",
    "editions", "trending", "new", "old", "title",
]
# The Popular Books carousel on page 1 of an author page: the author's
# best-rated books, its self link the same page sorted that way.
POPULAR_SORT = "rating"
POPULAR_GROUP_TITLE = "Popular Books"
POPULAR_GROUP_DESCRIPTION = "The best-rated books by this author on Open Library."
# Solr rows asked for. Thirty: the carousel is a taste of the author, and its
# self link is the whole page sorted the same way for anyone who wants more.
# Fifty rows made the page 450 KB, most of it this carousel, and a page that
# size was being cut off in transit before the reader saw it; five felt thin
# in the reader's carousel. The provider keeps only works with an acquisition
# option, and of a popular author's best-rated works it often keeps half or
# fewer: ten rows gave Stephen King five books. Thirty rows give him
# eleven, and the page stays near 100 KB.
POPULAR_GROUP_LIMIT = 30
# Books the carousel shows at most, of the works the provider kept: a
# shelf of twelve, as the reader's other shelves are. The rest are on the
# group's self link.
POPULAR_GROUP_SHOWN = 12


def get_provider(base: str) -> OpenLibraryDataProvider:
    OpenLibraryDataProvider.OL_BASE_URL = OL_BASE_URL
    OpenLibraryDataProvider.USER_AGENT = OL_USER_AGENT
    OpenLibraryDataProvider.REQUEST_TIMEOUT = OL_REQUEST_TIMEOUT
    OpenLibraryDataProvider.SEARCH_URL = f"{base}/search"
    OpenLibraryDataProvider.OPDS_BASE_URL = base
    return OpenLibraryDataProvider()


# The Cache-Control of each feed, for the apps' HTTP caches and nginx. None
# of them is ``public``, ``private``, ``s-maxage`` or ``must-revalidate``:
# without these, a cache does not keep the answer to a request with an
# Authorization header, so the feeds of a signed-in reader are not kept.
#
# A book or a work is where a reader borrows and returns, and the reader
# fetches it again after a loan or a return (invalidateBookCache). So it is
# never fresh: the cache asks again each time, with the ETag, and gets a
# 304 if nothing changed. A cached answer thus never shows old availability.
CACHE_WORK = "no-cache"
# A search's loan states are read at each serve (app/loans.py): a minute.
CACHE_SEARCH = "max-age=60, stale-while-revalidate=300"
# The front page, as long as its memcached entry is fresh.
CACHE_HOME = "max-age=600, stale-while-revalidate=1800"
# The author pages and the genres' authors, which move slowly.
CACHE_AUTHOR = "max-age=3600, stale-while-revalidate=86400"


def _etag(body: bytes) -> str:
    """A weak ETag of *body*: weak, because gzip changes the bytes sent."""
    return f'W/"{hashlib.sha1(body).hexdigest()}"'


def _etag_matches(if_none_match: Optional[str], etag: str) -> bool:
    """Whether an If-None-Match header names *etag*, compared weakly."""
    if not if_none_match:
        return False
    tags = [t.strip() for t in if_none_match.split(",")]
    if "*" in tags:
        return True
    opaque = etag.removeprefix("W/")
    return any(t.removeprefix("W/") == opaque for t in tags)


def _feed_response(request: Request, data: dict, media_type: str, cache_control: str) -> Response:
    """The feed with its ETag and *cache_control*, or a 304 with no body when
    the request's If-None-Match names the ETag."""
    response = JSONResponse(content=_works_via_search(data), media_type=media_type)
    etag = _etag(response.body)
    headers = {"ETag": etag, "Cache-Control": cache_control}
    if _etag_matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers=headers)
    response.headers.update(headers)
    return response


def opds_response(request: Request, data: dict, cache_control: str) -> Response:
    return _feed_response(request, data, OPDS_MEDIA_TYPE, cache_control)


def opds_pub_response(request: Request, data: dict, cache_control: str) -> Response:
    return _feed_response(request, data, OPDS_PUB_MEDIA_TYPE, cache_control)


# ---------------------------------------------------------------------------
# TEMPORARY: works are served at /search?work=OL…W until the WAF admits
# /works/OL…W. Revert this commit once the allow-list has it.
#
# The WAF allow-list (WAF_ENDPOINTS.md) does not have /works/ yet, and
# /search is the one listed route that takes any query. So every work link
# this feed writes is rewritten on the way out, from /works/OL…W?<query> to
# /search?work=OL…W&<query>, and /search answers a `work` parameter with the
# work. The cache keeps the /works/ spelling; only responses change.
#
# Reverting is not quite deleting: clients persist these hrefs (a book on a
# reader's Want to Read list keeps the self it was saved with). After the
# revert, keep /search?work= answering — or redirecting to /works/ — until
# those have aged out.
# ---------------------------------------------------------------------------

_WORK_HREF = re.compile(r"^/works/(OL[0-9]+W)(?:\?(.*))?$")
# A work's editions feed, /works/OL…W/editions, is /search?work=OL…W&editions=all.
_WORK_EDITIONS_HREF = re.compile(r"^/works/(OL[0-9]+W)/editions(?:\?(.*))?$")


def _works_via_search(data):
    """The response with every work href of this feed spelled under /search."""
    base = (OpenLibraryDataProvider.OPDS_BASE_URL or "").rstrip("/")
    if not base:
        return data

    def rewrite(node):
        if isinstance(node, dict):
            out = {k: rewrite(v) for k, v in node.items()}
            href = out.get("href")
            if isinstance(href, str) and href.startswith(base + "/works/"):
                match = _WORK_HREF.match(href[len(base):])
                editions = _WORK_EDITIONS_HREF.match(href[len(base):])
                if match:
                    olid, query = match.groups()
                    out["href"] = f"{base}/search?work={olid}" + (f"&{query}" if query else "")
                elif editions:
                    olid, query = editions.groups()
                    out["href"] = f"{base}/search?work={olid}&editions=all" + (f"&{query}" if query else "")
            return out
        if isinstance(node, list):
            return [rewrite(item) for item in node]
        return node

    return rewrite(data)


def _search(provider: OpenLibraryDataProvider, **kwargs):
    logger.info("search query=%r limit=%s offset=%s sort=%s",
                kwargs.get("query"), kwargs.get("limit"),
                kwargs.get("offset", 0), kwargs.get("sort"))
    return _call_upstream(provider.search, **kwargs)


def _call_upstream(func, **kwargs):
    """Call a provider method, turning what Open Library does to us into an
    ``UpstreamError`` the app answers with."""
    try:
        return _call_provider_compat(func, **kwargs)
    except httpx.HTTPStatusError as exc:
        status_code = exc.response.status_code
        if status_code == 429:
            retry_after = exc.response.headers.get("Retry-After", "unknown")
            logger.warning("OL rate-limited OPDS request (Retry-After: %s) url=%s", retry_after, exc.request.url)
            with sentry_sdk.new_scope() as scope:
                scope.set_tag("ol_rate_limited", "true")
                scope.fingerprint = ["ol-rate-limited"]
                scope.set_extra("url", str(exc.request.url))
                scope.set_extra("retry_after", retry_after)
                scope.set_extra("query", kwargs.get("query", ""))
                sentry_sdk.capture_message(
                    "OL rate-limited OPDS request",
                    level="warning",
                )
        else:
            logger.error("upstream HTTP error status=%s url=%s", status_code, exc.request.url)
        raise UpstreamError(
            f"OpenLibrary returned {status_code}",
            status_code=status_code,
        ) from exc
    except httpx.PoolTimeout as exc:
        # No request went out: the pool's connections were all held, usually
        # by slow Open Library reads. One fingerprint, as a warning, so a
        # busy spell is one issue to watch rather than an error per request.
        try:
            url = exc.request.url
        except RuntimeError:
            url = None
        logger.warning("upstream pool full url=%s", url)
        with sentry_sdk.new_scope() as scope:
            scope.fingerprint = ["ol-pool-full"]
            scope.set_extra("url", str(url))
            sentry_sdk.capture_message("OL connection pool full", level="warning")
        raise UpstreamBusy("Too many requests to OpenLibrary in flight; try again shortly") from exc
    except httpx.RequestError as exc:
        # The type, not just the message: some say nothing (a PoolTimeout's
        # is empty), and the type is what tells a pool, a connect and a read
        # timeout apart.
        reason = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
        try:
            url = exc.request.url
        except RuntimeError:  # an error raised outside a request carries none
            url = None
        logger.error("upstream request error %s url=%s", reason, url)
        raise UpstreamError(f"Could not reach OpenLibrary: {reason}") from exc


def _call_provider_compat(func, **kwargs):
    """Call provider methods while tolerating older signatures.

    This keeps newer route parameters (like ``access``) from crashing when
    an older ``pyopds2_openlibrary`` version is imported at runtime.
    """
    signature = inspect.signature(func)
    if any(param.kind == inspect.Parameter.VAR_KEYWORD for param in signature.parameters.values()):
        return func(**kwargs)

    supported = {k: v for k, v in kwargs.items() if k in signature.parameters}
    skipped = sorted(set(kwargs) - set(supported))
    if skipped:
        logger.warning(
            "provider call %s does not support parameters %s; ignoring them",
            getattr(func, "__qualname__", getattr(func, "__name__", str(func))),
            skipped,
        )
    return func(**supported)


def _safe_fetch_language_counts(**kwargs) -> dict:
    """Call the provider's ``fetch_language_counts``, tolerating provider
    versions that lack the method entirely.

    Returns ``{}`` on a missing method or any error so the catalog degrades to
    an unfiltered language list instead of 500ing — the same graceful-skew
    philosophy as ``_call_provider_compat`` (which only covers signatures, not
    missing attributes).
    """
    func = getattr(OpenLibraryDataProvider, "fetch_language_counts", None)
    if func is None:
        logger.warning("provider lacks fetch_language_counts; omitting language counts")
        return {}
    try:
        return _call_provider_compat(func, **kwargs) or {}
    except Exception as exc:
        logger.warning("language count fetch failed, omitting: %s", exc)
        return {}


# Language facet counts (ebook_edition_count per language) are GLOBAL — they do
# not depend on the query/mode/media_type/access context (see the docstring on
# ``fetch_language_counts``). So they're cached under one service-wide key and
# shared by every home and search request, instead of re-fetching the identical
# ``languages.json`` payload per unique query. This turns a near-guaranteed
# per-query cache miss (a serial ~0.7-1.5s tax in front of every search) into a
# near-guaranteed hit.
#
# The entry is stale-while-revalidate, so an out-of-date entry never holds a
# search, and a failed fetch is not stored. The key name changed with the
# entry's shape (the ``swr`` suffix): an older worker reads only its own key.
GLOBAL_LANG_COUNTS_KEY = make_key("global_lang_counts_swr", {})


def _has_language_counts(payload: dict) -> bool:
    """A fetch that failed gives no counts: never store it."""
    return bool(payload.get("counts"))


async def _cached_language_counts(cache: CacheBackend) -> Optional[dict]:
    """Return the global ``{iso: ebook_count}`` map, cached service-wide.

    Returns ``None`` (not ``{}``) when unavailable so callers degrade to the
    unfiltered language list rather than hiding every language.
    """
    async def _fetch() -> dict:
        counts = await asyncio.to_thread(_safe_fetch_language_counts)
        return {"counts": counts or {}}

    payload = await cache.cached_swr(
        GLOBAL_LANG_COUNTS_KEY, TTL_LANG_COUNTS_SECONDS, TTL_LANG_COUNTS_STALE_SECONDS,
        _fetch, is_valid=_has_language_counts,
    )
    return payload.get("counts") or None


def _has_author_name(info: dict) -> bool:
    """``fetch_author_info`` gives an all-``None`` record when the fetch
    fails, and every author record has a name: store only a named one."""
    return info.get("name") is not None


async def _cached_author_info(cache: CacheBackend, olid: str) -> dict:
    """The author's record (``AuthorInfo`` as a dict), shared by the author
    page and the feed of their books. Stale-while-revalidate, so an
    out-of-date record never holds a page; a failed fetch is not stored.
    The key name changed with the entry's shape (the ``swr`` suffix)."""
    async def _fetch() -> dict:
        info = await asyncio.to_thread(fetch_author_info, olid)
        return info._asdict()

    return await cache.cached_swr(
        make_key("author_info_swr", {"olid": olid}),
        TTL_AUTHOR_INFO_SECONDS, TTL_AUTHOR_INFO_STALE_SECONDS,
        _fetch, is_valid=_has_author_name,
    )


try:
    from pyopds2_openlibrary import _GROUP_DESCRIPTIONS as _OL_GROUP_DESCRIPTIONS
except ImportError:
    _OL_GROUP_DESCRIPTIONS: dict = {}


def _home_job(cache: CacheBackend, params: dict):
    """The cache key, fresh TTL, fetch and validator of one front page, by
    the parameters it was asked with (canonical spellings): what the route
    serves and what the warmer re-renders."""
    is_default = (
        params["mode"] == "everything" and params["language"] is None and params["page"] == 1
        and params["media_type"] is None and params["access"] is None
    )
    ttl = TTL_HOME_DEFAULT_SECONDS if is_default else TTL_HOME_NONDEFAULT_SECONDS
    # Each page cached separately — page is included in the key.
    home_key = make_key("home", params)

    async def _fetch_full() -> dict:
        # Language facet counts are global (see _cached_language_counts) and
        # shared service-wide, so paging or switching mode/media_type/access
        # never re-fetches. The groups are chosen by them, so they come first;
        # a cached page never waits on them.
        language_counts = await _cached_language_counts(cache)
        get_provider(params["base"])
        data = await asyncio.to_thread(
            _call_provider_compat,
            OpenLibraryDataProvider.build_home_feed,
            base=params["base"],
            mode=params["mode"],
            language=params["language"],
            page=params["page"],
            media_type=params["media_type"],
            access=params["access"],
            language_counts=language_counts,
            limit=params["limit"],
        )
        # Refresh language options in Memcached while we have fresh in-process data.
        if _ol_module._languages_map_cache:
            cache.set(LANG_OPTIONS_KEY, {
                "map": _ol_module._languages_map_cache,
                "names": _ol_module._languages_names_cache,
            }, TTL_LANG_OPTIONS_SECONDS)
        return data

    # Reject empty payloads — a homepage with no groups means every upstream
    # group fetch failed (e.g. OL 403/500) and caching it would pin a blank
    # response for the full TTL.
    def _home_is_valid(d: dict) -> bool:
        return bool(d.get("groups"))

    return home_key, ttl, _fetch_full, _home_is_valid


# The front pages readers asked for in the last day, for the warmer: one
# memcached entry, {canonical params as JSON: when last asked}, shared by the
# workers. A worker writes a combination at most once per HOME_SEEN_REWRITE
# so a busy front page costs no write per request.
HOME_SEEN_KEY = "opds:home_seen"
HOME_SEEN_WINDOW_SECONDS = 24 * 60 * 60
HOME_SEEN_REWRITE_SECONDS = 10 * 60
# At most this many are kept warm, the most recently asked for. A cold render
# is about 28 Open Library calls, so this bounds the warmer's load upstream.
HOME_WARM_MAX = 20
# Under the fresh TTL, so a page the warmer keeps is never stale when read.
HOME_WARM_INTERVAL_SECONDS = 8 * 60
_home_seen_here: dict[str, float] = {}


def _note_home_seen(cache: CacheBackend, params: dict) -> None:
    combo = json.dumps(params, sort_keys=True)
    now = time.time()
    if now - _home_seen_here.get(combo, 0) < HOME_SEEN_REWRITE_SECONDS:
        return
    if len(_home_seen_here) > 10 * HOME_WARM_MAX:
        _home_seen_here.clear()
    _home_seen_here[combo] = now
    seen = cache.get(HOME_SEEN_KEY) or {}
    seen[combo] = now
    recent = sorted(
        ((c, t) for c, t in seen.items() if now - t < HOME_SEEN_WINDOW_SECONDS),
        key=lambda item: item[1], reverse=True,
    )[:HOME_WARM_MAX]
    cache.set(HOME_SEEN_KEY, dict(recent), HOME_SEEN_WINDOW_SECONDS)


async def warm_home_pages(cache: CacheBackend) -> int:
    """One pass of the warmer: re-render every front page asked for in the
    last day, one after another. Returns how many it rendered."""
    seen = cache.get(HOME_SEEN_KEY) or {}
    now = time.time()
    warmed = 0
    for combo, asked in seen.items():
        if now - asked >= HOME_SEEN_WINDOW_SECONDS:
            continue
        key, ttl, fetch, is_valid = _home_job(cache, json.loads(combo))
        await cache.refresh_swr(key, ttl, TTL_HOME_DEFAULT_STALE_SECONDS, fetch, is_valid)
        warmed += 1
    return warmed


async def home_warmer(cache: CacheBackend) -> None:
    """Keeps the front pages readers ask for rendered, so the first reader
    after a quiet spell never pays the cold render (6-16 s for a language
    list other than the default). One worker runs each pass."""
    while True:
        await asyncio.sleep(HOME_WARM_INTERVAL_SECONDS)
        try:
            if cache.claim("home_warm", HOME_WARM_INTERVAL_SECONDS - 30):
                warmed = await warm_home_pages(cache)
                logger.info("home warmer re-rendered %d front pages", warmed)
        except Exception as exc:
            logger.warning("home warmer pass failed: %s", exc)


@router.get("/", summary="OPDS 2.0 homepage")
async def opds_home(
    request: Request,
    mode: str = Query(default="everything", description="Availability filter: everything, or a comma-separated list of ebooks, open_access, buyable, print_disabled (any of them)."),
    language: Optional[str] = Query(default=None, description="Comma-separated ISO 639-1 language filter, the preferred one first (e.g. 'en' or 'en,fr'). Omit for all languages."),
    page: int = Query(default=1, ge=1, description="Group page (each page loads a batch of carousels)"),
    media_type: Optional[str] = Query(default=None, description="Media type filter: ebook, audiobook, or both comma-separated. Omit for all."),
    access: Optional[str] = Query(default=None, description="Access filter: general (default, without print-disabled books), or print_disabled (with them)."),
    limit: int = Query(default=0, ge=0, le=100, description="Per-carousel publication count (0 = language default: 25 EN / 100 non-EN)."),
    cache: CacheBackend = Depends(get_cache),
):
    logger.info("GET / client=%s language=%s page=%s media_type=%s access=%s limit=%s", request.client, language, page, media_type, access, limit)
    # One spelling of each list, so the cache key and every href agree.
    params = {
        "base": _base_url(request), "mode": canonical_mode(mode), "language": canonical_language(language),
        "page": page, "media_type": canonical_media_type(media_type), "access": access,
        "limit": limit,
    }
    key, ttl, fetch, is_valid = _home_job(cache, params)
    _note_home_seen(cache, params)

    # Full page served via stale-while-revalidate. Cold OL Solr hits cost
    # 30–40 s; serving the stale copy and refreshing in the background keeps
    # language/mode/facet switches snappy after the first hit.
    data = await cache.cached_swr(key, ttl, TTL_HOME_DEFAULT_STALE_SECONDS, fetch, is_valid=is_valid)
    return opds_response(request, data, CACHE_HOME)


# The provider whose printing a search's results lead with when the client
# names none: Standard Ebooks' editions are the best-made free ones, and a
# work otherwise leads with the Archive's printing that ranks first.
DEFAULT_PREFERRED_PROVIDER = "standard_ebooks"


def default_provider(prefer_provider: Optional[str], media_type: Optional[str]) -> Optional[str]:
    """The ``prefer_provider`` a search is made with: the client's, or
    ``DEFAULT_PREFERRED_PROVIDER`` when it names none. An empty value asks
    for no provider. Not for audiobooks alone, where the provider's
    printings are not listed and the extra edition calls find nothing."""
    if prefer_provider is not None:
        return prefer_provider
    return None if lists_recordings(media_type) else DEFAULT_PREFERRED_PROVIDER


# What /search searches when no query is given.
DEFAULT_SEARCH_QUERY = "trending_score_hourly_sum:[1 TO *]"


@router.get("/search", summary="OPDS 2.0 search")
async def opds_search(
    request: Request,
    query: str = Query(default=DEFAULT_SEARCH_QUERY, description="Solr search query"),
    limit: int = Query(default=25, ge=1, le=100),
    page: int = Query(default=1, ge=1),
    sort: Optional[str] = Query(default=None),
    mode: str = Query(default="everything", description="Availability filter: everything, or a comma-separated list of ebooks, open_access, buyable, print_disabled (any of them)."),
    title: Optional[str] = Query(default=None, description="Display title for the results page"),
    language: Optional[str] = Query(default=None, description="Comma-separated ISO 639-1 language filter, the preferred one first (e.g. 'en' or 'en,fr'). Omit for all languages."),
    media_type: Optional[str] = Query(default=None, description="Media type filter: ebook, audiobook, or both comma-separated. Omit for all."),
    access: Optional[str] = Query(default=None, description="Access filter: general (default, without print-disabled books), or print_disabled (with them)."),
    work: Optional[str] = Query(default=None, description="TEMPORARY: a work, OL…W, answered as GET /works/{olid} would be, until the WAF admits /works/."),
    edition: Optional[str] = Query(default=None, description="TEMPORARY, with `work`: the edition, OL…M, the work leads with."),
    editions: Optional[str] = Query(default=None, description="TEMPORARY, with `work`: `all` answers as GET /works/{olid}/editions would, paged by `page` and `limit`."),
    prefer_provider: Optional[str] = Query(default=None, description="A provider's name as Open Library spells it (e.g. 'standard_ebooks'): each work lists that provider's printing first, where it has one, and leads with it. Does not narrow the search; ask for the provider's books in `query` (ebook_provider:…). Omitted, standard_ebooks (none for audiobooks alone); empty, no provider."),
    category: Optional[str] = Query(default=None, description="A browsing category's code, as the front page's navigation names it (properties.code, e.g. 'fantasy'): its books, narrowed by `query` where one is given, titled with its name unless `title` is given. The page's navigation is All and the category's subcategories."),
    subcategory: Optional[str] = Query(default=None, description="With `category`: one of its subcategories' codes (e.g. 'epic'), the books of that subcategory alone."),
    interest: Optional[str] = Query(default=None, description="A reading interest's code, as the front page's Reading interests group names it (properties.code, e.g. 'true-crime'): its books, narrowed by `query` where one is given, titled with its name unless `title` is given. The page has no navigation: an interest is one category or one subcategory, with nothing to choose under it."),
    cache: CacheBackend = Depends(get_cache),
):
    if work is not None:
        # TEMPORARY (see _works_via_search): of the parameters a client's
        # filter adds to a /search URL, mode says nothing to a work, and
        # media_type does only as audiobooks alone (opds_works).
        if not re.fullmatch(r"OL[0-9]+W", work):
            raise WorkNotFound(work)
        if editions == "all":
            return await opds_work_editions(
                request, work, language=language, access=access, media_type=media_type,
                page=page, limit=limit, cache=cache,
            )
        return await opds_works(
            request, work, language=language, access=access, edition=edition, media_type=media_type, cache=cache,
        )
    logger.info("GET /search query=%r category=%s subcategory=%s interest=%s limit=%s page=%s sort=%s mode=%s language=%s media_type=%s access=%s", query, category, subcategory, interest, limit, page, sort, mode, language, media_type, access)
    base = _base_url(request)
    self_href = f"{base}/search?{request.url.query}" if request.url.query else f"{base}/search"
    address = None
    # A query asked for beside a category or an interest narrows its books
    # (a client's "Classic fantasy": Standard Ebooks' books in Fantasy), and
    # its facets keep it with the codes. The default query narrows nothing.
    narrowing = query if "query" in request.query_params else None
    if category is not None:
        # A browsing category is asked for by its codes: the catalogue's
        # query and title, which it can change without a client's release.
        target = browse_target(category, subcategory)
        if target is None:
            raise HTTPException(status_code=404, detail=f"Unknown category: {category}/{subcategory or ''}".rstrip("/"))
        query = _narrowed(genre_query(target), narrowing)
        # Titled with the category's name, unless the link names a title
        # of its own (a client's shelf of the category), which its facets
        # then keep with the codes.
        address = {
            "category": category,
            **({"subcategory": subcategory} if subcategory else {}),
            **({"query": narrowing} if narrowing else {}),
            **({"title": title} if title else {}),
        }
        title = title or browse_target(category)["presentable_name"]
    elif interest is not None:
        # A reading interest is asked for by its code, as a category is,
        # but its page is its books alone: a client's shelf of it ("Trending
        # in Crime") opened whole, with no category's All and subcategories.
        found = reading_interest(interest)
        if found is None:
            raise HTTPException(status_code=404, detail=f"Unknown interest: {interest}")
        query = _narrowed(genre_query(found), narrowing)
        address = {
            "interest": interest,
            **({"query": narrowing} if narrowing else {}),
            **({"title": title} if title else {}),
        }
        title = title or found["presentable_name"]
    data = await _search_feed(
        base, self_href, query=query, limit=limit, page=page, sort=sort, mode=mode, title=title,
        language=language, media_type=media_type, access=access, prefer_provider=prefer_provider,
        address=address, cache=cache,
    )
    _warm_next_page(cache, base, data)
    if category is not None:
        # Its navigation is All and its subcategories, each keeping the
        # page's order and filter, the one shown marked self. Added after
        # the cache, so a page cached before it gains it too.
        navigation = category_navigation(
            f"{base}/search", category, subcategory, sort=sort, mode=canonical_mode(mode),
            language=canonical_language(language), media_type=canonical_media_type(media_type),
            access=access,
        )
        if navigation:
            data = {**data, "navigation": [n.model_dump(exclude_none=True) for n in navigation]}
    return opds_response(request, data, CACHE_SEARCH)


def _narrowed(query: str, narrowing: Optional[str]) -> str:
    """A category's or an interest's query, and the one a client asked for
    beside it, both to hold."""
    return f"({query}) AND ({narrowing})" if narrowing else query


def _answer_is_valid(kept: dict) -> bool:
    """A search that says it has results and lists none is an upstream
    hiccup, not an answer: the same guard as the home page's, so it is never
    pinned."""
    response = kept.get("response") or {}
    return _safe_total(response.get("total")) == 0 or bool(response.get("records"))


def _kept_entry(response, extra: dict) -> dict:
    """A search's answer as the cache keeps it: its data, what the feed
    keeps with it, and when it was fetched."""
    return {"at": time.time(), "response": search_response_data(response), "extra": extra}


async def _kept_search(cache: CacheBackend, keep, search):
    """A search's answer with the loan states of now, and what the two are
    called together.

    *search* makes the search: it answers the response and whatever else the
    feed keeps with it, as a dict. *keep* is the cache call that keeps what
    it is given a fetch for (``cached`` or ``cached_swr`` with the key and
    the lifetimes). The answer is kept as data (``search_response_data``),
    not as the feed: the feed is rendered from it at each serve, because the
    loans on it are read again each time (``app/loans.py``) and a work leads
    with the copy that can be taken now.

    Answers ``(response, kept_with_it, version)``. Two serves with one
    version are the same feed, so the caller keeps its rendering under it.
    """
    fetched = False

    async def _fetch() -> dict:
        nonlocal fetched
        response, extra = await search()
        fetched = True
        return _kept_entry(response, extra)

    kept = await keep(_fetch)
    response = search_response_of(kept["response"])
    if fetched:
        # The search was made for this serve: it read the states itself.
        states = loan_states_of(response.records)
        loans.remember(cache, states)
    else:
        states = await loans.states(cache, loan_items(response.records))
        apply_loan_states(response, states)
    return response, kept.get("extra") or {}, f"{kept['at']}:{loans.fingerprint(states)}"


async def _search_feed(
    base: str,
    self_href: str,
    *,
    query: str,
    limit: int,
    page: int,
    sort: Optional[str],
    mode: str,
    title: Optional[str],
    language: Optional[str],
    media_type: Optional[str],
    access: Optional[str],
    prefer_provider: Optional[str],
    cache: CacheBackend,
    address: Optional[dict[str, str]] = None,
) -> dict:
    """A search's feed, as its data: the results of ``query`` under
    ``self_href``, paged and faceted, cached by the whole of what was asked.
    ``address`` is a browsing category's codes or a reading interest's, which its facets keep in
    place of the query and the title."""
    language = canonical_language(language)
    mode = canonical_mode(mode)
    media_type = canonical_media_type(media_type)
    key, fresh_ttl, _answer = _search_answer_job(
        base, self_href, query=query, limit=limit, page=page, sort=sort, mode=mode, title=title,
        language=language, media_type=media_type, access=access, prefer_provider=prefer_provider,
    )

    # The language-facet fetch and the main search are independent, so run them
    # concurrently. The facet call (languages.json) would otherwise be a serial
    # ~0.7-1.5s tax in front of the search; overlapping them hides it entirely.
    language_counts, (search_response, _, version) = await asyncio.gather(
        _cached_language_counts(cache),
        _kept_search(
            cache,
            lambda fetch: cache.cached_swr(
                key, fresh_ttl, TTL_SEARCH_ANSWER_STALE_SECONDS, fetch, is_valid=_answer_is_valid,
            ),
            _answer,
        ),
    )
    feed_key = make_key("search_feed", {"answer": key, "version": version})
    feed = cache.get(feed_key)
    if feed is not None:
        return feed

    def _render() -> dict:
        safe_total = _safe_total(getattr(search_response, "total", None))
        if safe_total != getattr(search_response, "total", None):
            logger.warning("search response returned invalid total=%r; defaulting to 0", getattr(search_response, "total", None))
        search_response.total = safe_total
        availability_counts: dict = {}

        catalog = Catalog.create(
            metadata=Metadata(title=title or "Search Results"),
            response=search_response,
            links=[
                Link(rel="self", href=self_href, type=OPDS_MEDIA_TYPE),
                *_common_links(base),
            ],
            facets=_call_provider_compat(
                OpenLibraryDataProvider.build_facets,
                base_url=base,
                query=query,
                sort=sort,
                mode=mode,
                language=language,
                title=title,
                total=safe_total,
                availability_counts=availability_counts,
                media_type=media_type,
                access=access,
                language_counts=language_counts,
                **({"address": address} if address else {}),
            ),
        )
        return catalog.model_dump()

    feed = _render()
    cache.set(feed_key, feed, TTL_SEARCH_FEED_SECONDS)
    return feed


def _search_answer_job(
    base: str,
    self_href: str,
    *,
    query: str,
    limit: int,
    page: int,
    sort: Optional[str],
    mode: str,
    title: Optional[str],
    language: Optional[str],
    media_type: Optional[str],
    access: Optional[str],
    prefer_provider: Optional[str],
):
    """The cache key, the fresh TTL and the search of one search's answer:
    what ``_search_feed`` serves and what the warm of a next page fetches.
    ``language``, ``mode`` and ``media_type`` are in their canonical
    spellings; ``prefer_provider`` is as it was asked."""
    provider = get_provider(base)
    prefer_provider = canonical_provider(default_provider(prefer_provider, media_type))

    # ``search_answer``, not ``search``: the entry is the answer as data now,
    # and one made before, a rendered feed, must not be read as one.
    key = make_key("search_answer", {
        "base": base, "self": self_href, "query": query, "limit": limit, "page": page,
        "sort": sort, "mode": mode, "title": title, "language": language,
        "media_type": media_type, "access": access, "prefer_provider": prefer_provider,
    })

    async def _fetch_search():
        return await asyncio.to_thread(
            _search,
            provider,
            query=query,
            limit=limit,
            offset=(page - 1) * limit,
            sort=sort,
            facets={"mode": mode},
            language=language,
            title=title,
            require_cover=False,
            media_type=media_type,
            access=access,
            **({"prefer_provider": prefer_provider} if prefer_provider else {}),
        )

    async def _answer():
        return await _fetch_search(), {}

    return key, _search_answer_ttl(query, mode, sort), _answer


def _search_answer_ttl(query: str, mode: str, sort: Optional[str]) -> int:
    """How long a search's answer is fresh. A search of public domain books
    alone (the mode ``open_access``, or ``ebook_access:public`` in the query,
    which keeps its clause in every mode) changes slowly, in any order.
    Else, in the order of trending, the answer itself moves by the hour."""
    if mode == "open_access" or public_domain_only(query):
        return TTL_SEARCH_PUBLIC_SECONDS
    if (sort or "").startswith("trending"):
        return TTL_SEARCH_TRENDING_SECONDS
    return TTL_SEARCH_ANSWER_SECONDS


# When a page of a search is served, the page after it (its rel="next") is
# fetched in the background if the cache does not have it, so the reader who
# scrolls on does not wait for Open Library: a cold page is 3 to 5 s, and in
# the order of trending an answer is fresh for ten minutes only. A warm costs
# one search and its edition lookups (about 4 Open Library calls) and no
# availability call. One warm runs at a time in a worker; one asked for while
# another runs is skipped. Each warm writes a log line ("next page warm"), so
# the calls can be counted. Off where nothing is kept, and in the tests.
NEXT_PAGE_WARM = ENVIRONMENT != "test" and CACHE_ENABLED
_next_page_task: Optional[asyncio.Task] = None


def _next_href(feed: dict) -> Optional[str]:
    for link in feed.get("links") or []:
        rel = link.get("rel")
        if rel == "next" or (isinstance(rel, list) and "next" in rel):
            return link.get("href")
    return None


def _next_page_job(base: str, href: str):
    """``_search_answer_job`` for the page *href* names, as ``opds_search``
    makes it for a request of *href*; None for a page that is not a plain
    search of this service."""
    prefix = f"{base}/search?"
    if not href.startswith(prefix) or "#" in href:
        return None
    params = dict(parse_qsl(href[len(prefix):], keep_blank_values=True))
    if params.keys() & {"work", "category", "interest"}:
        return None
    try:
        limit, page = int(params.get("limit", 25)), int(params.get("page", 1))
    except ValueError:
        return None
    if not (1 <= limit <= 100 and page >= 1):
        return None
    return _search_answer_job(
        base, href,
        query=params.get("query", DEFAULT_SEARCH_QUERY), limit=limit, page=page,
        sort=params.get("sort"), mode=canonical_mode(params.get("mode", "everything")),
        title=params.get("title"), language=canonical_language(params.get("language")),
        media_type=canonical_media_type(params.get("media_type")), access=params.get("access"),
        prefer_provider=params.get("prefer_provider"),
    )


def _warm_next_page(cache: CacheBackend, base: str, feed: dict) -> None:
    """Starts the warm of the page after *feed*, where it is not in the
    cache and no other warm runs. Never fails the page served."""
    global _next_page_task
    if not NEXT_PAGE_WARM:
        return
    try:
        href = _next_href(feed)
        job = _next_page_job(base, href) if href else None
        if job is None:
            return
        key, fresh_ttl, answer = job
        # A stale entry is served at once and refreshed by cached_swr.
        if cache.get(key) is not None:
            return
        if _next_page_task is not None and not _next_page_task.done():
            logger.info("next page warm skipped, one runs: %s", href)
            return
        _next_page_task = asyncio.create_task(_fill_next_page(cache, key, fresh_ttl, answer, href))
    except Exception as exc:
        logger.warning("next page warm not started: %s", exc)


async def _fill_next_page(cache: CacheBackend, key: str, fresh_ttl: int, answer, href: str) -> None:
    """Fetches the answer of the next page and keeps it as a request would,
    with the loan states the search gave, so its first serve asks nobody."""

    async def _fetch() -> dict:
        response, extra = await answer()
        loans.remember(cache, loan_states_of(response.records))
        return _kept_entry(response, extra)

    started = time.monotonic()
    logger.info("next page warm started: %s", href)
    try:
        await cache.refresh_swr(key, fresh_ttl, TTL_SEARCH_ANSWER_STALE_SECONDS, _fetch, _answer_is_valid)
        logger.info("next page warm done in %.1f s: %s", time.monotonic() - started, href)
    except Exception as exc:
        logger.warning("next page warm failed after %.1f s: %s: %s", time.monotonic() - started, href, exc)


@router.get("/books/{edition_olid}", summary="OPDS 2.0 single edition")
async def opds_books(
    request: Request,
    edition_olid: str,
    provider_name: Optional[str] = Query(default=None, alias="provider", description="Only this provider's acquisition links (e.g. kobo): the address a work gives the second of two offers of one printing that would otherwise share this one."),
    cache: CacheBackend = Depends(get_cache),
):
    logger.info("GET /books/%s provider=%s", edition_olid, provider_name)
    base = _base_url(request)
    provider = get_provider(base)

    key = make_key("book", {"edition_olid": edition_olid, **({"provider": provider_name} if provider_name else {})})

    async def _fetch() -> dict:
        resp = await asyncio.to_thread(_search, provider, query=f"edition_key:{edition_olid}", require_cover=False)
        if not resp.records:
            logger.warning("edition not found: %s", edition_olid)
            raise EditionNotFound(edition_olid)
        return resp.records[0].to_edition_publication(provider_name).model_dump()

    data = await cache.cached(key, TTL_BOOK_SECONDS, _fetch)
    return opds_pub_response(request, data, CACHE_WORK)


@router.get("/works/{work_olid}", summary="OPDS 2.0 work: its editions as alternates")
async def opds_works(
    request: Request,
    work_olid: str,
    language: Optional[str] = Query(default=None, description="Comma-separated ISO 639-1 codes, the preferred one first: only editions in these languages are listed. Omit for all languages."),
    access: Optional[str] = Query(default=None, description="Access filter: general (default, without print-disabled books), or print_disabled (with them)."),
    edition: Optional[str] = Query(default=None, description="The edition, OL…M, to lead with, ahead of any that ranks better. One the work does not have is ignored."),
    media_type: Optional[str] = Query(default=None, description="Media type filter: 'audiobook' lists the work's recordings alone. Anything else lists every edition."),
    cache: CacheBackend = Depends(get_cache),
):
    """The work as an OPDS publication whose ``rel=alternate`` links of the
    publication type are its editions, best offer first, each with a hint of
    what it is under ``properties.edition``. The self link echoes ``language``
    (the list depends on it) and names the edition the document leads with:
    the ranking moves as loans are taken, and following the link again has
    to show the same printing. ``edition`` asks for that one to lead.
    ``media_type=audiobook`` lists the recordings alone, and is echoed too."""
    logger.info("GET /works/%s language=%s access=%s edition=%s media_type=%s", work_olid, language, access, edition, media_type)
    base = _base_url(request)
    provider = get_provider(base)
    language = canonical_language(language)
    # Anything but an edition's OLID is no edition: the best leads.
    if edition is not None and not re.fullmatch(r"OL[0-9]+M", edition):
        edition = None
    # Only audiobooks alone change the list, so any other value is none,
    # and is cached as one.
    media_type = "audiobook" if lists_recordings(media_type) else None

    key = make_key("work", {
        "work_olid": work_olid, "language": language or "", "access": access or "", "edition": edition or "",
        **({"media_type": media_type} if media_type else {}),
    })

    async def _fetch() -> dict:
        publication = await asyncio.to_thread(
            _call_upstream, provider.work,
            work_olid=work_olid, language=language, access=access, edition=edition, media_type=media_type,
        )
        if publication is None:
            logger.warning("work not found or nothing to list: %s", work_olid)
            raise WorkNotFound(work_olid)
        return publication.model_dump()

    data = await cache.cached(key, TTL_BOOK_SECONDS, _fetch)
    return opds_pub_response(request, data, CACHE_WORK)


@router.get("/works/{work_olid}/editions", summary="OPDS 2.0 feed of every edition of a work")
async def opds_work_editions(
    request: Request,
    work_olid: str,
    language: Optional[str] = Query(default=None, description="Comma-separated ISO 639-1 codes, the preferred one first: only editions in these languages are listed. Omit for all languages."),
    access: Optional[str] = Query(default=None, description="Access filter: general (default, without print-disabled books), or print_disabled (with them)."),
    media_type: Optional[str] = Query(default=None, description="Media type filter: 'audiobook' lists the work's recordings alone. Anything else lists every edition."),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=25, ge=1, le=100),
    cache: CacheBackend = Depends(get_cache),
):
    """Every edition of the work a reader can have, the feed a work links
    as ``rel/editions``: free, then a loan that can be taken now, then for
    sale, then a loan that is checked out. Each publication is the work
    leading with that edition, so it opens the work on that printing. The
    whole list is cached once and paged from the cache, fresh for a few
    minutes because the loan states ride in it."""
    logger.info("GET /works/%s/editions language=%s access=%s media_type=%s page=%s limit=%s", work_olid, language, access, media_type, page, limit)
    if not re.fullmatch(r"OL[0-9]+W", work_olid):
        raise WorkNotFound(work_olid)
    base = _base_url(request)
    provider = get_provider(base)
    language = canonical_language(language)
    media_type = "audiobook" if lists_recordings(media_type) else None
    access = "print_disabled" if access == "print_disabled" else None

    key = make_key("work_editions", {
        "base": base, "work_olid": work_olid, "language": language or "", "access": access or "",
        **({"media_type": media_type} if media_type else {}),
    })

    async def _fetch() -> dict:
        publications = await asyncio.to_thread(
            _call_upstream, provider.work_editions,
            work_olid=work_olid, language=language, access=access, media_type=media_type,
        )
        return {"publications": [p.model_dump() for p in publications]}

    listed = (await cache.cached_swr(
        key, TTL_WORK_EDITIONS_SECONDS, TTL_WORK_EDITIONS_STALE_SECONDS, _fetch,
    ))["publications"]
    total = len(listed)

    def _href(at_page: int) -> str:
        params = {
            **({"language": language} if language else {}),
            **({"access": access} if access else {}),
            **({"media_type": media_type} if media_type else {}),
            **({"limit": str(limit)} if limit != 25 else {}),
            **({"page": str(at_page)} if at_page > 1 else {}),
        }
        query = urlencode(params, safe=",")
        return f"{base}/works/{work_olid}/editions" + (f"?{query}" if query else "")

    has_next = total > page * limit
    catalog = Catalog(
        metadata=Metadata(title="Editions", numberOfItems=total, itemsPerPage=limit, currentPage=page),
        links=[
            Link(rel="self", href=_href(page), type=OPDS_MEDIA_TYPE),
            *([Link(rel="next", href=_href(page + 1), type=OPDS_MEDIA_TYPE)] if has_next else []),
            *([Link(rel="previous", href=_href(page - 1), type=OPDS_MEDIA_TYPE)] if page > 1 else []),
            *_common_links(base),
        ],
    )
    data = catalog.model_dump()
    data["publications"] = listed[(page - 1) * limit : page * limit]
    return opds_response(request, data, CACHE_WORK)


def _author_books_href(
    base: str,
    olid: str,
    page: int = 1,
    limit: int = 25,
    mode: str = "everything",
    language: Optional[str] = None,
    media_type: Optional[str] = None,
    access: Optional[str] = None,
    sort: Optional[str] = None,
) -> str:
    """The URL of a page of an author's books, defaults left out."""
    params: dict[str, str] = {}
    if page > 1:
        params["page"] = str(page)
    if limit != 25:
        params["limit"] = str(limit)
    if mode != "everything":
        params["mode"] = mode
    if language:
        params["language"] = language
    if media_type:
        params["media_type"] = media_type
    if access and access != "general":
        params["access"] = access
    if sort:
        params["sort"] = sort
    path = f"{base}/authors/{olid}/books"
    return f"{path}?{urlencode(params)}" if params else path


def _author_page_href(
    base: str,
    olid: str,
    mode: str = "everything",
    language: Optional[str] = None,
    media_type: Optional[str] = None,
    access: Optional[str] = None,
) -> str:
    """The URL of an author's page, defaults left out."""
    params: dict[str, str] = {}
    if mode != "everything":
        params["mode"] = mode
    if language:
        params["language"] = language
    if media_type:
        params["media_type"] = media_type
    if access and access != "general":
        params["access"] = access
    path = f"{base}/authors/{olid}"
    return f"{path}?{urlencode(params)}" if params else path


# The author routes are what crawlers walk: Sentry counted 430k upstream
# errors on /authors/{olid}/books in a period with 18k full pools, which
# reached readers as read timeouts on /search. A miss on either author route
# holds one of these slots while it goes upstream, so an author crawl queues
# behind itself and takes at most this many of the worker's connections to
# Open Library (the shared client's 64) from everything else.
AUTHOR_UPSTREAM_SLOTS = 8
# How long a miss waits for a slot before it is answered 503, as a full pool is.
AUTHOR_SLOT_WAIT_SECONDS = 10.0
_author_slots = asyncio.Semaphore(AUTHOR_UPSTREAM_SLOTS)
# /genres/authors has its own slots: the reader's onboarding asks it, and a
# crawl of the author routes that holds their slots must not answer it 503.
GENRE_AUTHORS_UPSTREAM_SLOTS = 8
_genre_authors_slots = asyncio.Semaphore(GENRE_AUTHORS_UPSTREAM_SLOTS)


@asynccontextmanager
async def _upstream_slot(slots: asyncio.Semaphore, what: str):
    try:
        await asyncio.wait_for(slots.acquire(), AUTHOR_SLOT_WAIT_SECONDS)
    except TimeoutError:
        logger.warning("%s upstream slots full; answering 503", what)
        raise UpstreamBusy(f"Too many {what} being fetched; try again shortly") from None
    try:
        yield
    finally:
        slots.release()


def _author_slot():
    return _upstream_slot(_author_slots, "author pages")


def _genre_authors_slot():
    return _upstream_slot(_genre_authors_slots, "genre authors")


def _all_books_title(author_name: Optional[str]) -> str:
    return f"All {author_name}'s books" if author_name else "All books"


def _with_custom_title(data: dict, feed_path: str, title: str) -> dict:
    """The feed titled ``title``, its links back to itself (self, its pages,
    its facets) carrying ``custom_title`` so the title holds as a reader
    pages or narrows it. Applied after the cache, which keeps one copy of
    the feed for every title asked of it."""
    def titled(href: str) -> str:
        parts = urlsplit(href)
        if not parts.path.endswith(feed_path):
            return href
        query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "custom_title"]
        query.append(("custom_title", title))
        return urlunsplit(parts._replace(query=urlencode(query)))

    out = copy.deepcopy(data)
    out.setdefault("metadata", {})["title"] = title
    for link in out.get("links") or []:
        if isinstance(link.get("href"), str):
            link["href"] = titled(link["href"])
    for facet in out.get("facets") or []:
        for link in facet.get("links") or []:
            if isinstance(link.get("href"), str):
                link["href"] = titled(link["href"])
    return out


def _author_feed_data(catalog: Catalog, info: AuthorInfo) -> dict:
    """Serialise an author feed with the author's photo as a feed-level
    ``images`` collection, which the OPDS 2.0 feed schema admits as a
    subcollection."""
    data = catalog.model_dump()
    images = author_photo_links(info)
    if images:
        data["images"] = [link.model_dump(exclude_none=True) for link in images]
    return data


_FILTER_DOCS = {
    "language": "Comma-separated ISO 639-1 language filter, the preferred one first (e.g. 'en' or 'en,fr'). Omit for all languages.",
    "media_type": "Media type filter: ebook, audiobook, or both comma-separated. Omit for all.",
    "access": "Access filter: general (default, without print-disabled books), or print_disabled (with them).",
}


GENRE_AUTHORS_LIMIT = 12


def _genre_authors_key(code: str, language: Optional[str]) -> str:
    return make_key("genre_authors", {"genre": code, "language": language})


async def _fetch_genre_authors_entry(subject: dict, language: Optional[str]) -> dict:
    """One genre's authors as the cache keeps them, with the time they were
    fetched (``at``), which tells the warmer how old an entry is."""
    async with _genre_authors_slot():
        authors = await asyncio.to_thread(
            _call_upstream, fetch_genre_authors, subject=subject, language=language,
        )
    return {"authors": [a._asdict() for a in authors], "at": time.time()}


# The warmer keeps the authors of each reading interest in these languages in
# the cache, so the reader's onboarding never waits on Open Library. English
# only for now: the app is not localised, and the onboarding comes before a
# reader can choose more languages.
GENRE_AUTHORS_WARM_LANGUAGES: tuple[str, ...] = ("en",)
# A pass every hour fetches the entries that are missing or older than this.
# Under TTL_GENRE_AUTHORS_SECONDS, so a warmed entry is fetched again before
# it expires.
GENRE_AUTHORS_WARM_AGE_SECONDS = 20 * 60 * 60
GENRE_AUTHORS_WARM_INTERVAL_SECONDS = 60 * 60


async def warm_genre_authors(cache: CacheBackend) -> int:
    """One pass of the warmer: each reading interest in each warmed language,
    one after another, fetched if its entry is missing or old. Returns how
    many it fetched. A genre that fails is logged and tried again on the
    next pass."""
    now = time.time()
    fetched = 0
    for language in GENRE_AUTHORS_WARM_LANGUAGES:
        for subject in READING_INTERESTS:
            key = _genre_authors_key(subject["code"], language)
            entry = cache.get(key)
            if entry is not None and now - entry.get("at", 0) < GENRE_AUTHORS_WARM_AGE_SECONDS:
                continue
            try:
                data = await _fetch_genre_authors_entry(subject, language)
            except Exception as exc:
                logger.warning("genre authors warmer: %s (%s) failed: %s", subject["code"], language, exc)
                continue
            cache.set(key, data, TTL_GENRE_AUTHORS_SECONDS)
            fetched += 1
    return fetched


async def genre_authors_warmer(cache: CacheBackend) -> None:
    """Keeps the onboarding's authors in the cache: a pass at startup, then
    every hour. One worker runs each pass."""
    while True:
        try:
            if cache.claim("genre_authors_warm", GENRE_AUTHORS_WARM_INTERVAL_SECONDS - 30):
                fetched = await warm_genre_authors(cache)
                logger.info("genre authors warmer fetched %d genres", fetched)
        except Exception as exc:
            logger.warning("genre authors warmer pass failed: %s", exc)
        await asyncio.sleep(GENRE_AUTHORS_WARM_INTERVAL_SECONDS)


@router.get("/genres/authors", summary="OPDS 2.0 feed of the authors a genre's readers read")
async def opds_genre_authors(
    request: Request,
    genre: str = Query(..., description="Comma-separated genre codes, as the front page's genres name themselves (properties.code)."),
    language: Optional[str] = Query(default=None, description=_FILTER_DOCS["language"]),
    limit: int = Query(default=GENRE_AUTHORS_LIMIT, ge=1, le=50, description="How many authors a page."),
    page: int = Query(default=1, ge=1, description="Which page of them; the feed links the next."),
    cache: CacheBackend = Depends(get_cache),
):
    """The authors the readers of the given genres read, most read first and
    the genres taken in turn: what a client offers a new reader to follow.
    Each is a navigation entry to the author's page, with their portrait in
    ``properties`` (which answers 404 for an author with no photo). A page
    of ``limit`` at a time, each linking the next (``rel="next"``) while
    there are more. The front page links the first by a template
    (``REL_GENRE_AUTHORS``)."""
    logger.info("GET /genres/authors genre=%s language=%s limit=%s page=%s", genre, language, limit, page)
    base = _base_url(request)
    language = canonical_language(language)
    codes = list(dict.fromkeys(c.strip() for c in genre.split(",") if c.strip()))
    subjects = [featured_genre(c) for c in codes]
    unknown = [c for c, s in zip(codes, subjects) if s is None]
    if not codes or unknown:
        raise HTTPException(status_code=400, detail=f"Unknown genre: {', '.join(unknown) or genre!r}")

    async def _one(code: str, subject: dict) -> list[GenreAuthor]:
        key = _genre_authors_key(code, language)

        async def _fetch() -> dict:
            return await _fetch_genre_authors_entry(subject, language)

        data = await cache.cached(key, TTL_GENRE_AUTHORS_SECONDS, _fetch)
        return [GenreAuthor(**a) for a in data["authors"]]

    lists = await asyncio.gather(*(_one(c, s) for c, s in zip(codes, subjects)))
    # One more than the page asks for says whether there is a next page.
    listed = interleave_genre_authors(list(lists), page * limit + 1)
    authors = listed[(page - 1) * limit : page * limit]
    has_next = len(listed) > page * limit

    def _href(at_page: int) -> str:
        params = {"genre": ",".join(codes), **({"language": language} if language else {})}
        if limit != GENRE_AUTHORS_LIMIT:
            params["limit"] = str(limit)
        if at_page > 1:
            params["page"] = str(at_page)
        return f"{base}/genres/authors?{urlencode(params)}"

    catalog = Catalog(
        metadata=Metadata(title="Authors", itemsPerPage=limit, currentPage=page),
        links=[
            Link(rel="self", href=_href(page), type=OPDS_MEDIA_TYPE),
            *([Link(rel="next", href=_href(page + 1), type=OPDS_MEDIA_TYPE)] if has_next else []),
            *([Link(rel="previous", href=_href(page - 1), type=OPDS_MEDIA_TYPE)] if page > 1 else []),
            *_common_links(base),
        ],
        navigation=[
            GenreNavigation(
                href=_author_page_href(base, a.key, language=language),
                title=a.name,
                type=OPDS_MEDIA_TYPE,
                rel="author",
                properties={"portrait": author_portrait_link(a.key).model_dump(exclude_none=True)},
            )
            for a in authors
        ],
        publications=[],
    )
    return opds_response(request, catalog.model_dump(), CACHE_AUTHOR)


# At most this many authors a feed of their books: a client draws a few of
# the authors a reader follows, and the Solr query stays short.
AUTHORS_BOOKS_MAX = 10
AUTHORS_BOOKS_LIMIT = 25
# The most read first, the number of editions breaking a tie: what a client
# calls popular. A client shows one book of each author in turn from it.
AUTHORS_BOOKS_SORT = "readinglog,editions"
_AUTHOR_KEY = re.compile(r"OL[0-9]+A")


def _authors_books_href(base: str, keys: list[str], params: dict[str, str]) -> str:
    return f"{base}/authors/books?{urlencode({'author': ','.join(keys), **params})}"


def _search_links_as_authors_books(data: dict, base: str, query: str, keys: list[str]) -> dict:
    """The feed with each link to the search it was made of (its pages, its
    facets) spelled as the authors' books, so that a filter or a next page
    stays on this feed."""
    search_path = urlsplit(f"{base}/search").path

    def respelled(href: str) -> str:
        parts = urlsplit(href)
        if parts.path != search_path:
            return href
        params = dict(parse_qsl(parts.query, keep_blank_values=True))
        if params.get("query") != query:
            return href
        params.pop("query")
        if params.get("sort") == AUTHORS_BOOKS_SORT:
            params.pop("sort")
        else:
            return href
        if params.get("limit") == str(AUTHORS_BOOKS_LIMIT):
            params.pop("limit")
        params.pop("prefer_provider", None)
        return _authors_books_href(base, keys, params)

    out = copy.deepcopy(data)
    for link in out.get("links") or []:
        if isinstance(link.get("href"), str):
            link["href"] = respelled(link["href"])
    for facet in out.get("facets") or []:
        for link in facet.get("links") or []:
            if isinstance(link.get("href"), str):
                link["href"] = respelled(link["href"])
    return out


@router.get("/authors/books", summary="OPDS 2.0 feed of the books of some authors")
async def opds_authors_books(
    request: Request,
    author: str = Query(..., description=f"Comma-separated author keys (OL…A), at most {AUTHORS_BOOKS_MAX}."),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=AUTHORS_BOOKS_LIMIT, ge=1, le=100),
    mode: str = Query(default="everything"),
    language: Optional[str] = Query(default=None, description=_FILTER_DOCS["language"]),
    media_type: Optional[str] = Query(default=None, description=_FILTER_DOCS["media_type"]),
    access: Optional[str] = Query(default=None, description=_FILTER_DOCS["access"]),
    title: Optional[str] = Query(default=None, max_length=200, description="The feed's title, e.g. the heading of the shelf it was opened from."),
    cache: CacheBackend = Depends(get_cache),
):
    """The books of the given authors together, the most read first: what a client shows from the authors a reader follows. The front
    page links it by a template (``REL_AUTHORS_BOOKS``). The keys are read
    as a set, so one set of authors is one feed and one cache entry
    whatever order they were named in."""
    logger.info("GET /authors/books author=%s page=%s limit=%s mode=%s language=%s media_type=%s access=%s", author, page, limit, mode, language, media_type, access)
    keys = sorted(set(k.strip() for k in author.split(",") if k.strip()), key=lambda k: (len(k), k))
    bad = [k for k in keys if not _AUTHOR_KEY.fullmatch(k)]
    if not keys or bad:
        raise HTTPException(status_code=400, detail=f"Not an author key: {', '.join(bad) or author!r}")
    if len(keys) > AUTHORS_BOOKS_MAX:
        raise HTTPException(status_code=400, detail=f"At most {AUTHORS_BOOKS_MAX} authors, not {len(keys)}")

    base = _base_url(request)
    language = canonical_language(language)
    mode = canonical_mode(mode)
    media_type = canonical_media_type(media_type)
    title = (title or "").strip() or None
    params = {
        **({"page": str(page)} if page > 1 else {}),
        **({"limit": str(limit)} if limit != AUTHORS_BOOKS_LIMIT else {}),
        **({"mode": mode} if mode != "everything" else {}),
        **({"language": language} if language else {}),
        **({"media_type": media_type} if media_type else {}),
        **({"access": access} if access and access != "general" else {}),
        **({"title": title} if title else {}),
    }
    query = f"author_key:({' OR '.join(keys)})"
    data = await _search_feed(
        base, _authors_books_href(base, keys, params),
        query=query, limit=limit, page=page, sort=AUTHORS_BOOKS_SORT, mode=mode,
        title=title or "Books by these authors", language=language, media_type=media_type,
        access=access, prefer_provider=None, cache=cache,
    )
    return opds_response(request, _search_links_as_authors_books(data, base, query, keys), CACHE_SEARCH)


@router.get("/authors/{olid}", summary="OPDS 2.0 author page")
async def opds_authors(
    request: Request,
    olid: str = Path(..., pattern=r"^OL\d+A$"),
    mode: str = Query(default="everything"),
    language: Optional[str] = Query(default=None, description=_FILTER_DOCS["language"]),
    media_type: Optional[str] = Query(default=None, description=_FILTER_DOCS["media_type"]),
    access: Optional[str] = Query(default=None, description=_FILTER_DOCS["access"]),
    cache: CacheBackend = Depends(get_cache),
):
    """The page about an author: name, one-line summary and biography,
    portrait, the Popular Books carousel, and a navigation entry to the
    feed of all their books (``/authors/{olid}/books``), which is where the
    list, its facets and its pages live. The filters here narrow the
    carousel and are carried into that entry's link."""
    logger.info("GET /authors/%s mode=%s language=%s media_type=%s access=%s", olid, mode, language, media_type, access)
    base = _base_url(request)
    provider = get_provider(base)
    language = canonical_language(language)
    mode = canonical_mode(mode)
    media_type = canonical_media_type(media_type)
    # The carousel's books lead with Standard Ebooks' printing where their
    # work has one, as a search's do.
    prefer_provider = canonical_provider(default_provider(None, media_type))

    page_key = make_key("author_page", {
        "base": base, "olid": olid, "mode": mode,
        "language": language, "media_type": media_type, "access": access,
        "prefer_provider": prefer_provider,
    })

    def _fetch_popular():
        # An enhancement: its failure costs the carousel, not the page.
        try:
            return _search(
                provider,
                query=f"author_key:{olid}",
                sort=POPULAR_SORT,
                limit=POPULAR_GROUP_LIMIT,
                facets={"mode": mode},
                language=language,
                media_type=media_type,
                require_cover=False,
                access=access,
                **({"prefer_provider": prefer_provider} if prefer_provider else {}),
            )
        except Exception as exc:
            logger.warning("popular books for %s unavailable: %s", olid, exc)
            return None

    async def _fetch_page() -> dict:
        async with _author_slot():
            info_data, popular_response = await asyncio.gather(
                _cached_author_info(cache, olid),
                asyncio.to_thread(_fetch_popular),
            )
        info = AuthorInfo(**info_data)
        # The feed carries both texts about the author: the one-line summary
        # Open Library shows under the portrait (the author's Wikidata
        # description) as ``metadata.subtitle``, and the full biography as
        # ``metadata.description``. The summary comes from a table shipped
        # with the app, so it costs no request (see app/author_descriptions.py).
        author_summary = author_description(olid)
        # Its source, the author's Wikidata item, linked as what describes
        # them, so a client can cite and link the line.
        summary_item = author_item(olid) if author_summary else None

        has_books = popular_response is not None and bool(popular_response.records)
        if not has_books and info.name is None and info.bio is None:
            raise AuthorNotFound(olid)

        filters = dict(mode=mode, language=language, media_type=media_type, access=access)
        groups: Optional[list[Catalog]] = None
        if has_books:
            groups = [Catalog.create(
                metadata=Metadata(title=POPULAR_GROUP_TITLE, description=POPULAR_GROUP_DESCRIPTION),
                response=dataclasses.replace(
                    popular_response,
                    records=popular_response.records[:POPULAR_GROUP_SHOWN],
                ),
                paginate=False,
                links=[Link(
                    rel=["self", REL_SORT_POPULAR],
                    href=_author_books_href(base, olid, sort=POPULAR_SORT, **filters),
                    type=OPDS_MEDIA_TYPE,
                )],
            )]

        catalog = Catalog(
            metadata=Metadata(
                title=info.name or olid,
                subtitle=author_summary,
                description=info.bio,
            ),
            links=[
                Link(rel="self", href=_author_page_href(base, olid, **filters), type=OPDS_MEDIA_TYPE),
                Link(rel="alternate", href=f"{OpenLibraryDataProvider.BASE_URL}/authors/{olid}", type="text/html"),
                *([Link(
                    rel="describedby",
                    href=f"https://www.wikidata.org/wiki/{summary_item}",
                    type="text/html",
                    title="Wikidata",
                )] if summary_item else []),
                *_common_links(base),
            ],
            # The list of all the author's books is its own feed; the page
            # points at it with a navigation entry, a subsection of this one.
            navigation=[Navigation(
                href=_author_books_href(base, olid, **filters),
                title=_all_books_title(info.name),
                type=OPDS_MEDIA_TYPE,
                rel="subsection",
            )],
            groups=groups,
        )
        return _author_feed_data(catalog, info)

    data = await cache.cached(page_key, TTL_AUTHOR_CATALOG_SECONDS, _fetch_page)
    return opds_response(request, data, CACHE_AUTHOR)


@router.get("/authors/{olid}/books", summary="OPDS 2.0 feed of all an author's books")
async def opds_author_books(
    request: Request,
    olid: str = Path(..., pattern=r"^OL\d+A$"),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=25, ge=1, le=100),
    mode: str = Query(default="everything"),
    language: Optional[str] = Query(default=None, description=_FILTER_DOCS["language"]),
    media_type: Optional[str] = Query(default=None, description=_FILTER_DOCS["media_type"]),
    access: Optional[str] = Query(default=None, description=_FILTER_DOCS["access"]),
    sort: Optional[AuthorSort] = Query(default=None, description="Sort order of the author's books, an Open Library search sort. Omit for relevance."),
    custom_title: Optional[str] = Query(default=None, max_length=200, description="The feed's title in place of \"All X's books\", e.g. the heading of the shelf it was opened from (\"More by X\"); kept on the feed's own page and facet links."),
    cache: CacheBackend = Depends(get_cache),
):
    """Every book by an author, paginated and faceted, titled "All X's
    books" or ``custom_title``; ``up`` leads back to the author's page."""
    logger.info("GET /authors/%s/books page=%s limit=%s mode=%s language=%s media_type=%s access=%s sort=%s", olid, page, limit, mode, language, media_type, access, sort)
    base = _base_url(request)
    provider = get_provider(base)
    language = canonical_language(language)
    mode = canonical_mode(mode)
    media_type = canonical_media_type(media_type)
    # Each book leads with Standard Ebooks' printing where its work has one,
    # as on the author's page and in a search.
    prefer_provider = canonical_provider(default_provider(None, media_type))

    # ``author_books_answer``: named anew with the entry's shape, as above.
    catalog_key = make_key("author_books_answer", {
        "base": base, "olid": olid, "page": page, "limit": limit, "mode": mode,
        "language": language, "media_type": media_type, "access": access,
        "sort": sort, "prefer_provider": prefer_provider,
    })

    async def _answer():
        async with _author_slot():
            info_data, search_response = await asyncio.gather(
                _cached_author_info(cache, olid),
                asyncio.to_thread(
                    _search, provider,
                    query=f"author_key:{olid}",
                    limit=limit,
                    offset=(page - 1) * limit,
                    sort=sort,
                    facets={"mode": mode},
                    language=language,
                    media_type=media_type,
                    require_cover=False,
                    access=access,
                    **({"prefer_provider": prefer_provider} if prefer_provider else {}),
                ),
            )
        if not search_response.records and info_data.get("name") is None and info_data.get("bio") is None:
            raise AuthorNotFound(olid)
        return search_response, {"info": info_data}

    # The list is kept a day, as before; the loans on it are read at each
    # serve (``_kept_search``), where they used to be a day old with it.
    search_response, kept_with_it, version = await _kept_search(
        cache,
        lambda fetch: cache.cached(catalog_key, TTL_AUTHOR_CATALOG_SECONDS, fetch),
        _answer,
    )
    feed_key = make_key("author_books_feed", {"answer": catalog_key, "version": version})
    data = cache.get(feed_key)

    def _render() -> dict:
        info = AuthorInfo(**kept_with_it["info"])

        filters = dict(mode=mode, language=language, media_type=media_type, access=access)

        def _href(p: int) -> str:
            return _author_books_href(base, olid, page=p, limit=limit, sort=sort, **filters)

        catalog_links: list[Link] = [
            Link(rel="self", href=_href(page), type=OPDS_MEDIA_TYPE),
            Link(rel="first", href=_href(1), type=OPDS_MEDIA_TYPE),
            Link(rel="up", href=_author_page_href(base, olid, **filters), type=OPDS_MEDIA_TYPE),
            *_common_links(base),
        ]
        if page > 1:
            catalog_links.append(Link(rel="previous", href=_href(page - 1), type=OPDS_MEDIA_TYPE))
        if search_response.has_more:
            catalog_links.append(Link(rel="next", href=_href(page + 1), type=OPDS_MEDIA_TYPE))

        catalog = Catalog.create(
            metadata=Metadata(
                title=_all_books_title(info.name),
                numberOfItems=search_response.total,
                itemsPerPage=limit,
                currentPage=page,
            ),
            response=search_response,
            paginate=False,
            links=catalog_links,
            facets=_call_provider_compat(
                OpenLibraryDataProvider.build_author_facets,
                base_url=base,
                olid=olid,
                path=f"/authors/{olid}/books",
                mode=mode,
                language=language,
                media_type=media_type,
                page=page,
                limit=limit,
                access=access,
                sort=sort,
            ),
        )
        return catalog.model_dump()

    if data is None:
        data = _render()
        cache.set(feed_key, data, TTL_SEARCH_FEED_SECONDS)
    title = (custom_title or "").strip()
    if title:
        data = _with_custom_title(data, f"/authors/{olid}/books", title)
    return opds_response(request, data, CACHE_AUTHOR)
