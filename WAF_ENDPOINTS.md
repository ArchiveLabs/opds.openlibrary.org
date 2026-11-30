# WAF Endpoint Patterns

Regex patterns for all valid routes, intended for WAF allow-list configuration.

**Path frame.** These patterns are relative to the *application* root — the path
as the app sees it, after the fronting nginx has stripped the `/opds` prefix.
The public address is `https://openlibrary.org/opds/…`, so a WAF that matches
the raw request path at the edge must prefix every pattern below with `/opds`
(e.g. `^/opds/search(\?.*)?$`); applied unprefixed at the edge, the allow-list
matches nothing.

## Individual Routes

| Route | Method | Regex |
|---|---|---|
| Homepage | GET | `^/(\?.*)?$` |
| Search | GET | `^/search(\?.*)?$` |
| Single Edition | GET | `^/books/OL[0-9]+M$` |
| Work (its editions) | GET | `^/works/OL[0-9]+W(\?.*)?$` — until it is live, works are served at `/search?work=OL…W` (see `_works_via_search` in `app/routes/opds.py`) |
| Work's editions feed | GET | `^/works/OL[0-9]+W/editions(\?.*)?$` — until it is live, served at `/search?work=OL…W&editions=all` |
| Author Catalog | GET | `^/authors/OL[0-9]+A(\?.*)?$` |
| A genre's authors | GET | `^/genres/authors(\?.*)?$` |
| Some authors' books | GET | `^/authors/books(\?.*)?$` |
| Link relation docs | GET | `^/rel(/[a-z0-9/-]*)?$` |
| Health Check | GET | `^/health$` |
| Service Worker | GET | `^/sw\.js$` |
| iCloud asset relay | POST, OPTIONS | `^/icloud/asset(\?.*)?$` |
| iCloud relay status | GET | `^/icloud/relay-status$` |

## Combined Allow-List

```
^/(\?.*|search(\?.*)?|books/OL[0-9]+M|works/OL[0-9]+W(/editions)?(\?.*)?|authors/OL[0-9]+A(\?.*)?|authors/books(\?.*)?|genres/authors(\?.*)?|rel(/[a-z0-9/-]*)?|health|sw\.js|icloud/asset(\?.*)?|icloud/relay-status)?$
```

## Notes

- **Allowed methods**: GET, HEAD, OPTIONS — and **POST on `/icloud/asset` only**. Every other route is GET.
- **iCloud asset relay**: `/icloud/asset` answers 404 unless `ICLOUD_RELAY_ORIGINS` is configured, so an unconfigured deployment needs neither row. Where it is configured the WAF must pass POST bodies up to 15 MB (Apple's asset ceiling; the app refuses larger itself) and the `to` query parameter, which is a full `https://p<N>-contentws.icloud.com/…/singleFileUpload` URL — the app validates that host and refuses anything else, so the WAF need not
- **Homepage query params**: `/` takes `mode`, `language`, `page`, `media_type`, `access` and `limit`, and the feed itself links to `/?language=…`, `/?access=…` and `/?page=…` — a homepage pattern without `(\?.*)?` blocks the service's own facet and pagination links
- **`language` is a list**: `language=en,fr,de` (URL-encoded `en%2Cfr%2Cde`), comma-separated ISO 639-1 codes, on `/`, `/search` and `/authors/{olid}` — the WAF must not treat the commas as anything
- **`mode` and `media_type` are lists too**: `mode=ebooks,open_access`, `media_type=ebook,audiobook` (commas URL-encoded as `%2C` in the links the feed emits), on the same three endpoints
- **Genre authors query params**: `/genres/authors` takes `genre` (comma-separated codes such as `fantasy,true-crime`), `language`, `limit` and `page`, and each page links the next with `page=`
- **Some authors' books query params**: `/authors/books` takes `author` (one to ten comma-separated keys such as `OL23919A,OL2162284A`), `language`, `limit`, `page`, `mode`, `media_type`, `access` and `title`, free text (a shelf heading such as `From authors you follow`)
- **Work's editions feed query params**: `/works/{olid}/editions` takes `language`, `access`, `media_type`, `page` and `limit`, and each page links the next with `page=`
- **Author query params**: `/authors/{olid}` takes `page`, `limit`, `mode`, `language`, `media_type` and `access`
- **Author books query params**: `/authors/{olid}/books` takes those and `sort`, and `custom_title`, free text (a shelf heading such as `More by Jane Austen`) that the feed keeps on its own page and facet links
- **Search query params**: `/search` query parameters contain Solr syntax (`[]`, `*`, `:`, spaces) — the WAF must not block these as injection attempts. A browsing category is `/search?sort=trending&category=fantasy&subcategory=epic`, with the filter parameters after it
- **Link relation docs**: `/rel/…` serves HTML, not OPDS JSON — the page a `rel` such as `https://openlibrary.org/opds/rel/facet/availability` resolves to. GET only, no query parameters
- **Docs endpoints**: `/docs`, `/redoc`, `/openapi.json` are disabled unconditionally in the `FastAPI(...)` constructor; block them at the WAF as well
- **Sentry debug**: `/sentry-debug` is always registered but answers 404 when `ENVIRONMENT == "production"` — block in production WAF rules
