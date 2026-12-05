from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import logging
import os
import time

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from pyopds2_openlibrary import OpenLibraryDataProvider

from app import author_descriptions
from app.cache import get_cache, LANG_OPTIONS_KEY, TTL_LANG_OPTIONS_SECONDS
from app.exceptions import AuthorNotFound, EditionNotFound, UpstreamBusy, UpstreamError, WorkNotFound
from app.logger import get_logger
from app.routes.dictionaries import router as dictionaries_router
from app.routes.icloud import router as icloud_router
from app.routes.opds import genre_authors_warmer, home_warmer, router as opds_router
from app.routes.rel import router as rel_router
from app.sentry import init_sentry
from app.config import CACHE_ENABLED, CORS_ENABLED, ENVIRONMENT

logger = get_logger(__name__)

sentry_enabled = init_sentry()


def _warm_language_cache() -> None:
    """On startup: warm pyopds2_openlibrary's in-process language cache.

    Tries Memcached first (fast, survives restarts). Falls back to fetching
    from OL and storing the result in Memcached for the next startup.
    """
    import pyopds2_openlibrary as _ol
    cache = get_cache()

    cached_data = cache.get(LANG_OPTIONS_KEY)
    if cached_data:
        _ol._languages_map_cache = cached_data["map"]
        _ol._languages_names_cache = cached_data["names"]
        _ol._languages_map_fetched_at = time.monotonic()
        logger.info("language cache warmed from Memcached (%d languages)", len(cached_data["map"]))
        return

    try:
        _ol.fetch_languages_map()
        if _ol._languages_map_cache:
            cache.set(LANG_OPTIONS_KEY, {
                "map": _ol._languages_map_cache,
                "names": _ol._languages_names_cache,
            }, TTL_LANG_OPTIONS_SECONDS)
            logger.info("language map fetched from OL on startup (%d languages)", len(_ol._languages_map_cache))
    except Exception as exc:
        logger.warning("could not warm language cache on startup: %s", exc)


@asynccontextmanager
async def lifespan(_: FastAPI):
    logger.info("OPDS service starting up (sentry=%s)", sentry_enabled)
    if ENVIRONMENT != "test":
        # The library keeps the editions of each work and the Latin names of
        # authors in memcached, so that the workers share them and a restart
        # keeps them: a search whose works are known makes no second round
        # of calls to Open Library.
        OpenLibraryDataProvider.CACHE = get_cache()
        # The author descriptions table is read once per worker; do it now
        # rather than on the first author page.
        await asyncio.to_thread(author_descriptions.size)
        await asyncio.to_thread(_warm_language_cache)
    warmers: list[asyncio.Task] = []
    if ENVIRONMENT != "test" and CACHE_ENABLED:
        warmers.append(asyncio.create_task(home_warmer(get_cache())))
        warmers.append(asyncio.create_task(genre_authors_warmer(get_cache())))
    yield
    for warmer in warmers:
        warmer.cancel()


app = FastAPI(
    title="Open Library OPDS 2.0",
    description="Stand-alone OPDS 2.0 feed for Open Library",
    version="0.1.0",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

# OPDS is a public read-only catalog API. In production the fronting nginx
# already supplies CORS headers; enabling this here would duplicate
# ``Access-Control-Allow-Origin`` and break browser clients. Gate it behind
# CORS_ENABLED so local dev without nginx (e.g. the Cloudflare tunnel to
# reader.archive.org) can still be consumed by browsers.
if CORS_ENABLED:
    from fastapi.middleware.cors import CORSMiddleware

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["GET"],
        allow_headers=["*"],
    )


# A feed is JSON and compresses about ten to one, and nothing in front of
# this app compresses for it: production answered a request offering gzip
# with 450 KB of an author page uncompressed, over a link that drained it at
# tens of KB a second and cut it off before the end. Starlette only encodes
# when the client asks (Accept-Encoding), and nginx passes an upstream
# encoding through rather than encoding twice.
app.add_middleware(GZipMiddleware, minimum_size=1000)


class EndpointFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if record.args and len(record.args) >= 3:
            return record.args[2] not in ("/sw.js", "/static/favicon.ico")
        return True

logging.getLogger("uvicorn.access").addFilter(EndpointFilter())


@app.exception_handler(EditionNotFound)
def handle_edition_not_found(_: Request, exc: EditionNotFound) -> JSONResponse:
    logger.warning("404 EditionNotFound: %s", exc)
    return JSONResponse(status_code=404, content={"detail": str(exc)})


@app.exception_handler(WorkNotFound)
def handle_work_not_found(_: Request, exc: WorkNotFound) -> JSONResponse:
    logger.warning("404 WorkNotFound: %s", exc)
    return JSONResponse(status_code=404, content={"detail": str(exc)})


@app.exception_handler(AuthorNotFound)
def handle_author_not_found(_: Request, exc: AuthorNotFound) -> JSONResponse:
    logger.warning("404 AuthorNotFound: %s", exc)
    return JSONResponse(status_code=404, content={"detail": str(exc)})


@app.exception_handler(UpstreamError)
def handle_upstream_error(_: Request, exc: UpstreamError) -> JSONResponse:
    logger.error("502 UpstreamError: %s", exc)
    return JSONResponse(status_code=502, content={"detail": str(exc)})


@app.exception_handler(UpstreamBusy)
def handle_upstream_busy(_: Request, exc: UpstreamBusy) -> JSONResponse:
    logger.warning("503 UpstreamBusy: %s", exc)
    return JSONResponse(
        status_code=503,
        content={"detail": str(exc)},
        headers={"Retry-After": "5"},
    )


@app.get("/sw.js", include_in_schema=False)
def service_worker():
    return JSONResponse(content="", media_type="application/javascript")


@app.get("/health", include_in_schema=False)
def health():
    return {"status": "ok"}


@app.get("/sentry-debug", include_in_schema=False)
def sentry_debug():
    if os.getenv("ENVIRONMENT", "production") == "production":
        raise HTTPException(status_code=404, detail="Not Found")
    1 / 0


app.include_router(opds_router)
# The pages the feed's own link relations resolve to — see app/routes/rel.py.
app.include_router(rel_router)
# 404s every route unless ICLOUD_RELAY_ORIGINS is configured — see app/routes/icloud.py.
app.include_router(icloud_router)
# The reader app's offline dictionaries, on archive.org — see app/routes/dictionaries.py.
app.include_router(dictionaries_router)
