# opds.openlibrary.org

A stand-alone, dockerized [FastAPI](https://fastapi.tiangolo.com/) service that implements an [OPDS 2.0](https://drafts.opds.io/opds-2.0) feed for [Open Library](https://openlibrary.org), backed by [pyopds2\_openlibrary](https://github.com/ArchiveLabs/pyopds2_openlibrary).

---

## Project structure

```
app/
  main.py              # FastAPI app + exception handlers
  author_descriptions.py  # Lookup of an author's one-line Wikidata description
  loans.py             # The loan state of each Archive item, read when a feed is served
  logger.py            # Central logging factory (stdout only)
  config/
    __init__.py        # Media types, env vars, featured subjects
  exceptions/
    __init__.py        # OPDSException, EditionNotFound, UpstreamError
  routes/
    opds.py            # All route handlers (/, /search, /books/*, /authors/*)
    dictionaries.py    # /dictionaries/*: a redirect to the archive.org item of the dictionaries
  data/
    author_descriptions.tsv.gz  # Every OL author's Wikidata description (built, committed)
docker/
  Dockerfile           # Docker image definition
  docker-compose.yml   # Compose service definition
scripts/
  configure.sh         # Generates .env from defaults
  build_author_descriptions.py  # Rebuilds app/data/author_descriptions.tsv.gz
  build_dictionaries.py  # Builds the reader app's offline dictionaries, for archive.org
```

---

## Endpoints

Interactive docs: `/docs` (Swagger UI) · `/redoc`

| Route | Parameters |
|---|---|
| `GET /` | `mode`, `language`, `page`, `media_type`, `access`, `limit` |
| `GET /search` | `query`, `limit`, `page`, `sort`, `mode`, `title`, `language`, `media_type`, `access`; or `category` and `subcategory`, a browsing category's codes, in place of `query` and `title` |
| `GET /authors/{olid}` | `mode`, `language`, `media_type`, `access`: the page about an author |
| `GET /authors/{olid}/books` | `page`, `limit`, `mode`, `language`, `media_type`, `access`, `sort`: all their books |
| `GET /genres/authors` | `genre` (comma-separated reading interest or category codes), `language`, `limit`, `page`: the authors their readers read, for a new reader to follow |
| `GET /works/{olid}` | `language`, `access`: the work, its editions as `rel=alternate` publications, best offer first |
| `GET /works/{olid}/editions` | `language`, `access`, `media_type`, `page`, `limit`: every edition of the work a reader can have, as a feed |
| `GET /books/{olid}` | none: one edition, the document a work's alternate points at when the Archive does not hold it |
| `GET /rel/{relation}` | none: the HTML page a link relation the feed coins resolves to |
| `GET /dictionaries/{file}` | none: a redirect to `index.json` or `<code>.sqlite.gz` in the archive.org item of the dictionaries |

`language` is a comma-separated list of ISO 639-1 codes, the reader's
preferred language first: `language=en,fr` keeps works in either language
and prefers English editions. A code Open Library does not know is ignored;
with none left, no language filter applies. Every link the feed emits carries
the list as given, and the `rel="search"` template is
`/search{?query,language}` so a client can fill its languages in.

### Works and editions

A publication in a feed is a **work**: its own title, authors, description
and rating, and under `rel="alternate"` with type
`application/opds-publication+json` one link per **edition**, best offer
first — free, then a loan that can be taken now, then one whose state is
unknown, then one checked out, then for sale cheapest first. An edition the
Internet Archive holds links straight to the Archive's document; any other
links to `/books/{olid}` here. Each of those links carries a hint of what it
points at under `properties.edition` (see `/rel`), so a client lists the
editions without fetching any of them; the document behind the link is the
truth. A feed lists the one edition Open Library surfaced; `GET /works/{olid}`
composes the full list, one Open Library call per language and access tier,
and its `self` echoes `language` because the list depends on it.

A work lists only the best edition under each language and access tier.
Every work, in a feed or alone, also links `/works/{olid}/editions` with
`rel` `https://openlibrary.org/opds/rel/editions`: a feed of all the
editions in the reader's languages that are free, lent or for sale. Each
publication of that feed is the work leading with one edition, so a client
opens the work on that printing. The order is free, then a loan that can be
taken now, then for sale (cheapest first), then a loan that is checked out.
Open Library's `/search/editions.json` gives each edition's loan state and
the prices of its sales. The feed costs one call to it for each 100
editions. The whole list is cached once, and the pages come from the cache.
The loan states are in the list, so the list is fresh for five minutes.
For an hour after that, a reader gets the old list at once while a refresh
starts in the background.

### Loan states

A search's feed and the feed of an author's books (`/search`,
`/authors/books`, `/authors/{olid}/books`) are rendered at each request from
two things kept apart:

- **The answer**: the books Open Library's search found, in their order.
  It is kept for six hours (ten minutes in the order of trending, a day for
  an author's books), and served a day more while it is fetched again.
- **The loan state of each Archive item** on it (`app/loans.py`), kept for
  ninety seconds.

So whether a copy is out on loan is at most ninety seconds old on these
feeds, however old the answer is, and a work leads with the copy that can be
taken now. A feed rendered once is kept under its answer and its loans'
states, and rendered again only when one of them has changed.

Open Library's availability service is asked only for the items no feed has
asked for in the last ninety seconds: one item once, however many feeds and
readers list it; one call at a time for each worker, the shelves of a launch
pooled into it; nothing at all for a search that was just made, which reads
the states itself. An item the service does not answer is remembered as
unanswered for as long, and its loan is listed with no state.

The front page, a work's page (`/works/{olid}`) and an author's page
(`/authors/{olid}`) still carry the loan states their own cache entry was
made with.

### Link relations

Every link says what kind of link it is through its `rel`, one relation or
a list of them, so a client selects by relation rather than by title. Every
option link of a facet group carries the group's relation, the applied
option as `["self", <relation>]`:

| Facet group | Relation on each option link |
|---|---|
| Access (what a reader can get) | `https://openlibrary.org/opds/rel/facet/availability` |
| Language | `https://openlibrary.org/opds/rel/facet/language` |
| Format | `https://openlibrary.org/opds/rel/facet/media-type` |
| Accessibility | `https://openlibrary.org/opds/rel/facet/access` |
| Sort (a shelf or a genre) | `https://openlibrary.org/opds/rel/facet/sort` |

The Trending Books carousel's `self` link, and the Popular books
carousel's on an author page, also carry the registered
`http://opds-spec.org/sort/popular`, as does the Sort group's Trending
option; its Recent option carries `http://opds-spec.org/sort/new`. An author page, `/authors/{olid}`, is
the page about the author, not the list of their books: it links to the
author's openlibrary.org page as `alternate`, carries the author's photo as
a feed-level `images` entry with `https://openlibrary.org/opds/rel/portrait`,
two texts about the author (`metadata.subtitle`, the one-line summary shown
under the portrait on openlibrary.org, the author's Wikidata description,
looked up in a table shipped with the app, see
[Author descriptions](#author-descriptions), never fetched per page; and
`metadata.description`, the full biography from the Open Library author
record), the Popular books carousel, and one `navigation` entry, "All X's
books", with the registered `subsection` relation, leading to
`/authors/{olid}/books`: the paginated, faceted, sortable feed of all the
author's books, whose `up` link leads back to the page. Every book's author
contributor links to both the HTML page and the author page with `rel`
`author`. The feed's own relations are extension
relations (RFC 8288): fixed strings, the same on every deployment, that
resolve to [app/docs/link-relations.md](app/docs/link-relations.md), served
at `/rel/…`. Check a `rel` for membership, not equality: `has_rel` in
pyopds2 reads a string or a list.

---

## Prerequisites

- [Docker](https://docs.docker.com/get-docker/) + [Docker Compose](https://docs.docker.com/compose/) — for the recommended Docker workflow
- Python 3.12+ — only needed for local development without Docker

Alternatively [Podman](https://podman.io/) can be used. In that case,
aardvark-dns is required.

---

## Quick start (Docker — recommended)

### 1. Clone the repo

```bash
git clone https://github.com/ArchiveLabs/opds.openlibrary.org.git
cd opds.openlibrary.org
```

### 2. Configure environment

```bash
./scripts/configure.sh
```

This creates a `.env` file with sensible defaults. Edit it to override any values before starting the service.

### 3. Build and start

```bash
docker compose up --build
```

The service is available at <http://localhost:8080>.

To run in the background:

```bash
docker compose up --build -d
```

### 4. Stop the service

```bash
docker compose down
```

---

## Environment variables

Managed via `.env` (generated by `configure.sh`). All are optional.

| Variable | Default | Description |
|----------|---------|-------------|
| `OPDS_BASE_URL` | *(falls back to request base URL)* | Public URL of this OPDS service, used in self-referencing links. When unset, the base URL is inferred from each incoming request (suitable for local dev). Set this when running behind a reverse proxy. |
| `OL_BASE_URL` | `https://openlibrary.org` | OpenLibrary backend URL for API calls and alternate links. |
| `OL_USER_AGENT` | `OPDSBot/1.0 (opds.openlibrary.org; opds@openlibrary.org)` | User-Agent sent with every request to OpenLibrary. |
| `OL_REQUEST_TIMEOUT` | `30.0` | Timeout in seconds for requests to the OpenLibrary API. |
| `DICTIONARIES_ITEM` | `openlibrary-reader-dictionaries` | The archive.org item that `/dictionaries/{file}` redirects to. |

---

## Running locally (without Docker)

```bash
# 1. Create and activate a virtual environment
python -m venv env
source env/bin/activate   # Windows: env\Scripts\activate

# 2. Install dependencies
pip install -r requirements.txt

# 3. Start the server (cache disabled so every request hits the real fetch path)
make serve
# or: CACHE_ENABLED=false uvicorn app.main:app --host 127.0.0.1 --port 8090 --reload
```

> **Note on docker-compose:** `docker-compose.yml` hard-codes the build context path, so
> it only works when the repo is checked out as `opds.openlibrary.org` exactly. For
> worktrees or forks with different directory names, use `make serve` instead.

---

## Running tests

### Offline unit tests (no service required)

```bash
make test
# or: pytest tests/ -m "not e2e" -v
```

All unit tests mock network calls and run without a live service or Docker.

### End-to-end tests (live service required)

E2e tests hit a running instance and verify real response structure, including
behavioural invariants that protect against performance regressions — for
example, that availability facet links do not carry `numberOfItems` (which
would mean expensive per-mode Solr queries have been re-introduced).

```bash
# Start a local instance and run e2e tests in one command:
make test-e2e

# Or test against any running instance:
make test-e2e BASE_URL=https://openlibrary.org/opds

# Or run the service and tests separately:
make serve                              # terminal 1
pytest tests/test_e2e.py -m e2e -v    # terminal 2
```

E2e tests are skipped by default (`pytest` without `-m e2e`) to keep CI fast.
Run them manually before opening a PR or after deploying to any environment.

---

## Author descriptions

The one-line summary on an author page, the feed's `metadata.subtitle`, is
the English description of the author's Wikidata item, which no Open
Library API carries. Rather than ask
wikidata.org on every author page, the service ships the whole table:
`app/data/author_descriptions.tsv.gz`, one `OLID<TAB>description` line per
author, about 245,000 rows and 3 MB gzipped, read into memory once per
worker (about 15 MB). An author page never makes a request for it.

The table goes stale as Wikidata gains links and descriptions, so rebuild
it now and then and commit the result:

```bash
make author-descriptions
# or: python3 scripts/build_author_descriptions.py
```

It runs one SPARQL query against QLever's Wikidata mirror (about 15
seconds; the public query.wikidata.org endpoint times out halfway) and
writes a reproducible file, so an unchanged table gives no diff. An author
linked on Wikidata after the last build has no description until the next
one.

---

## Dictionaries

The reader app on Android shows a definition when the reader selects a word
in a book. It downloads one dictionary for each of the reader's reading
languages, so a lookup works with no network. The app asks
`/dictionaries/index.json` here, then the files it lists, and this service
redirects each request to the archive.org item `DICTIONARIES_ITEM`. The
files are not in git and not in the image.

English is Princeton WordNet 3.1. The other languages are English
Wiktionary (CC BY-SA), as extracted by wiktextract on kaikki.org, with the
definitions in English. A language gets a file only when it has at least
5,000 words. A file is an SQLite database that keeps only what the app's
card shows: about 8 MB gzipped for a large language, less than 1 MB for
most.

To update the dictionaries:

1. Build them. The script reads a 3 GB extract as a stream and keeps
   none of it:

   ```bash
   python3 scripts/build_dictionaries.py --out build/dictionaries
   ```

2. Upload the output to the item, `index.json` last:

   ```bash
   ia upload openlibrary-reader-dictionaries build/dictionaries/*.sqlite.gz
   ia upload openlibrary-reader-dictionaries build/dictionaries/index.json
   ```

The app downloads a file again only when its SHA-256 in `index.json`
changes. `--only en,fr` builds some languages only, and `--wiktionary` and
`--wordnet` take a local file in place of the download.

---

## Error responses

| Exception | HTTP status | Cause |
|-----------|-------------|-------|
| `EditionNotFound` | 404 | Edition OLID not found in OpenLibrary |
| `UpstreamError` | 502 | OpenLibrary returned an error or is unreachable |
| `AuthorNotFound` | 404 | Author OLID not found in OpenLibrary |

All errors are logged to stdout by the service logger.
