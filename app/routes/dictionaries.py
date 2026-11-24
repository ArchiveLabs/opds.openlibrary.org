"""The reader app's offline dictionaries: a redirect to the archive.org item
that holds them.

The Android reader shows a definition when the reader selects a word, and it
downloads one dictionary for each of the reader's reading languages, so a
lookup needs no network. ``scripts/build_dictionaries.py`` builds the files
(about 8 MB gzipped for a large language); they are too large for git and for
this service's image, so a person uploads them to an archive.org item, and
this route sends the app there. Only the names the script writes are
answered: ``index.json`` and ``<ISO 639-1 code>.sqlite.gz``.
"""

from __future__ import annotations

import re

from fastapi import APIRouter, HTTPException
from fastapi.responses import RedirectResponse

from app.config import DICTIONARIES_ITEM

router = APIRouter()

_FILE = re.compile(r"^(index\.json|[a-z]{2}\.sqlite\.gz)$")


@router.get("/dictionaries/{name}", include_in_schema=False)
def dictionary(name: str) -> RedirectResponse:
    if not _FILE.match(name):
        raise HTTPException(status_code=404, detail="Not Found")
    return RedirectResponse(
        f"https://archive.org/download/{DICTIONARIES_ITEM}/{name}",
        status_code=302,
        # The item can move, so a client asks again within the hour.
        headers={"Cache-Control": "public, max-age=3600"},
    )
