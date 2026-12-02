"""The loan state of each Archive item, kept apart from the feeds that show it.

A search's answer is kept for hours (``TTL_SEARCH_ANSWER_SECONDS``); whether a
copy is out on loan changes by the minute. So the state of each item a feed
lists is read here when the feed is served: from the cache where it is no
older than ``TTL_LOAN_SECONDS``, else from Open Library.

Open Library's availability service must not be asked more than it has to
be. Three things see to that:

- An item is asked for once in ``TTL_LOAN_SECONDS`` however many feeds and
  readers list it, and an item the service did not answer is remembered as
  unanswered for as long, so it is not asked again at every serve.
- A search that was just made says the states itself (``remember``), and
  nothing is asked for its items.
- A worker makes one call at a time. The shelves of one launch arrive
  together and share books: what they lack is pooled for a moment and asked
  in one call, and what arrives during a call waits for the next.
"""
from __future__ import annotations

import asyncio
import hashlib
import re
from typing import Optional

from pyopds2_openlibrary import loan_states

from app.cache import CacheBackend, TTL_LOAN_SECONDS
from app.logger import get_logger

logger = get_logger(__name__)

_KEY = "opds:loan:"
# An Archive identifier, which is also what a memcached key can hold.
_ITEM = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
# How long the first item of a call waits for the other shelves' items.
POOL_SECONDS = 0.02


def remember(cache: CacheBackend, states: dict[str, Optional[str]]) -> None:
    """Keeps *states* (None for an item with no known state) for
    ``TTL_LOAN_SECONDS``."""
    cache.set_many(
        {_KEY + item: {"s": state} for item, state in states.items() if _ITEM.match(item)},
        TTL_LOAN_SECONDS,
    )


def fingerprint(states: dict[str, Optional[str]]) -> str:
    """A short name for one set of states: two feeds rendered from one
    answer are the same feed exactly when theirs are equal."""
    text = "|".join(f"{item}={states[item]}" for item in sorted(states))
    return hashlib.sha1(text.encode()).hexdigest()[:16]


class _Lookups:
    """The items a worker is waiting on Open Library for."""

    def __init__(self) -> None:
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.waiting: dict[str, asyncio.Future] = {}
        self.queue: list[str] = []
        self.task: Optional[asyncio.Task] = None


_lookups = _Lookups()


async def _drain(cache: CacheBackend) -> None:
    """Asks Open Library for the queued items, one call after another until
    none is left, and answers everyone waiting on them."""
    try:
        await asyncio.sleep(POOL_SECONDS)
        while _lookups.queue:
            items = _lookups.queue[:]
            _lookups.queue.clear()
            try:
                found = await asyncio.to_thread(loan_states, items)
            except Exception:
                logger.warning("the loan states of %d items failed", len(items), exc_info=True)
                found = {}
            states = {item: found.get(item) for item in items}
            logger.info("loan states asked of Open Library: %d items, %d answered", len(items), len(found))
            remember(cache, states)
            for item in items:
                future = _lookups.waiting.pop(item, None)
                if future is not None and not future.done():
                    future.set_result(states[item])
    finally:
        _lookups.task = None
        for future in _lookups.waiting.values():
            if not future.done():
                future.set_result(None)
        _lookups.waiting.clear()
        _lookups.queue.clear()


async def _ask(cache: CacheBackend, items: list[str]) -> dict[str, Optional[str]]:
    loop = asyncio.get_running_loop()
    if _lookups.loop is not loop:
        # Another loop's futures can never be answered here (a test's loop,
        # mostly): start over.
        _lookups.loop, _lookups.waiting, _lookups.queue, _lookups.task = loop, {}, [], None
    futures: dict[str, asyncio.Future] = {}
    for item in items:
        if item not in _lookups.waiting:
            _lookups.waiting[item] = loop.create_future()
            _lookups.queue.append(item)
        futures[item] = _lookups.waiting[item]
    if _lookups.task is None:
        _lookups.task = loop.create_task(_drain(cache))
    answers = await asyncio.gather(*futures.values())
    return dict(zip(futures, answers))


async def states(cache: CacheBackend, items: list[str]) -> dict[str, Optional[str]]:
    """The loan state of each of *items* as of at most ``TTL_LOAN_SECONDS``
    ago: Open Library's ``availability.status``, or None for an item with no
    known state (unanswered, or the call failed)."""
    askable = [item for item in dict.fromkeys(items) if _ITEM.match(item)]
    found = cache.get_many([_KEY + item for item in askable])
    known: dict[str, Optional[str]] = {
        item: found[_KEY + item].get("s") for item in askable if _KEY + item in found
    }
    missing = [item for item in askable if item not in known]
    if missing:
        known.update(await _ask(cache, missing))
    return {item: known.get(item) for item in dict.fromkeys(items)}
