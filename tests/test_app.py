"""
Tests for the opds.openlibrary.org FastAPI service.

These tests use pytest and httpx's AsyncClient / TestClient.
Network calls to openlibrary.org are mocked so tests run offline.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, unquote_plus, urlencode, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import app as fastapi_app
from app.cache import NullCacheBackend, get_cache
from pyopds2 import has_rel
from pyopds2_openlibrary import OpenLibraryDataProvider
from app.routes import opds as opds_module

# Captured before any autouse patches fire so tests can opt back into the real
# implementation without manual unpatching.
_REAL_FETCH_LANG_COUNTS = OpenLibraryDataProvider.fetch_language_counts
_REAL_FETCH_FACET_COUNTS = OpenLibraryDataProvider.fetch_facet_counts
_REAL_BUILD_FACETS = OpenLibraryDataProvider.build_facets
_REAL_BUILD_HOME_FACETS = OpenLibraryDataProvider.build_home_facets

app = fastapi_app

client = TestClient(app)

SEARCH_PATCH_TARGET = "app.routes.opds.OpenLibraryDataProvider.search"
FACET_COUNTS_PATCH_TARGET = "app.routes.opds.OpenLibraryDataProvider.fetch_facet_counts"
LANG_COUNTS_PATCH_TARGET = "app.routes.opds.OpenLibraryDataProvider.fetch_language_counts"
BUILD_FACETS_PATCH_TARGET = "app.routes.opds.OpenLibraryDataProvider.build_facets"
BUILD_HOME_FACETS_PATCH_TARGET = "app.routes.opds.OpenLibraryDataProvider.build_home_facets"
FETCH_AUTHOR_INFO_PATCH_TARGET = "app.routes.opds.fetch_author_info"
AUTHOR_DESCRIPTION_PATCH_TARGET = "app.routes.opds.author_description"
AUTHOR_ITEM_PATCH_TARGET = "app.routes.opds.author_item"


def _author_info(name=None, bio=None, photo_id=None, size=None):
    """An AuthorInfo as the provider returns it; *size* is the -L photo's (w, h)."""
    from pyopds2_openlibrary import AuthorInfo
    width, height = size if size else (None, None)
    return AuthorInfo(name, bio, photo_id, width, height)


# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------

def _make_search_response(records=None, total=0):
    """Return a minimal DataProvider.SearchResponse-like object."""
    from pyopds2.provider import DataProvider
    from pyopds2_openlibrary import OpenLibraryDataProvider

    return DataProvider.SearchResponse(
        provider=OpenLibraryDataProvider,
        records=records or [],
        total=total,
        query="test",
        limit=25,
        offset=0,
        sort=None,
    )


def _carousels(data: dict) -> list[dict]:
    """A front page's groups of books, without its group of reading interests."""
    return [g for g in data.get("groups", []) if g.get("publications")]


def _make_record(title="Test Book", edition_key="OL1M"):
    """Return a minimal OpenLibraryDataRecord."""
    from pyopds2_openlibrary import OpenLibraryDataRecord

    return OpenLibraryDataRecord.model_validate(
        {
            "key": "/works/OL1W",
            "title": title,
            "author_name": ["Test Author"],
            "author_key": ["OL1A"],
            "editions": {
                "numFound": 1,
                "start": 0,
                "numFoundExact": True,
                "docs": [{"key": f"/books/{edition_key}", "title": title}],
            },
        }
    )


_FAKE_AVAILABILITY_COUNTS = {"everything": 100, "ebooks": 50, "open_access": 10, "buyable": 5}


@pytest.fixture(autouse=True)
def null_cache():
    """Inject NullCacheBackend for all tests via FastAPI DI override."""
    fastapi_app.dependency_overrides[get_cache] = NullCacheBackend
    yield
    fastapi_app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def mock_facet_counts():
    """Always mock fetch_facet_counts and facet builders to prevent real HTTP calls."""
    with patch(FACET_COUNTS_PATCH_TARGET, create=True, return_value=_FAKE_AVAILABILITY_COUNTS.copy()), \
         patch(LANG_COUNTS_PATCH_TARGET, create=True, return_value={}), \
         patch(BUILD_FACETS_PATCH_TARGET, create=True, return_value=[]), \
         patch(BUILD_HOME_FACETS_PATCH_TARGET, create=True, return_value=[]):
        yield


@pytest.fixture
def mock_empty_search():
    """Patch provider.search to return an empty response."""
    with patch(SEARCH_PATCH_TARGET, return_value=_make_search_response()) as m:
        yield m


@pytest.fixture
def mock_single_record():
    """Patch provider.search to return one record."""
    record = _make_record()
    with patch(
        SEARCH_PATCH_TARGET,
        return_value=_make_search_response(records=[record], total=1),
    ) as m:
        yield m


# ---------------------------------------------------------------------------
# GET /
# ---------------------------------------------------------------------------

class TestOpdsHome:
    def test_returns_200(self, mock_empty_search):
        resp = client.get("/")
        assert resp.status_code == 200

    def test_content_type(self, mock_empty_search):
        resp = client.get("/")
        assert "application/opds+json" in resp.headers["content-type"]

    def test_metadata_title(self, mock_empty_search):
        data = client.get("/").json()
        assert data["metadata"]["title"] == "Open Library"

    def test_navigation_has_featured_subjects(self, mock_single_record):
        """Navigation only appears when groups have publications."""
        data = client.get("/").json()
        nav_titles = {n["title"] for n in data.get("navigation", [])}
        for subject in OpenLibraryDataProvider.FEATURED_SUBJECTS:
            assert subject["presentable_name"] in nav_titles

    def test_each_genre_names_its_icon(self, mock_single_record):
        data = client.get("/").json()
        icons = {n["title"]: n.get("properties", {}).get("icon") for n in data["navigation"]}
        for subject in OpenLibraryDataProvider.FEATURED_SUBJECTS:
            assert icons[subject["presentable_name"]] == subject["icon"]

    def test_each_genre_names_its_code(self, mock_single_record):
        data = client.get("/").json()
        codes = [n.get("properties", {}).get("code") for n in data["navigation"]]
        assert codes == [s["code"] for s in OpenLibraryDataProvider.FEATURED_SUBJECTS]

    def test_it_links_the_genres_authors_by_a_template(self, mock_single_record):
        data = client.get("/").json()
        [link] = [l for l in data["links"] if l["rel"] == "https://openlibrary.org/opds/rel/genre/authors"]
        assert link["href"].endswith("/genres/authors{?genre,language}")
        assert link["templated"] is True

    def test_it_links_the_books_of_some_authors_by_a_template(self, mock_single_record):
        data = client.get("/").json()
        [link] = [l for l in data["links"] if l["rel"] == "https://openlibrary.org/opds/rel/authors/books"]
        assert link["href"].endswith("/authors/books{?author,language,limit,title}")
        assert link["templated"] is True

    def test_groups_present(self, mock_single_record):
        """Page 1 returns the reading interests and the first batch of
        carousels (GROUPS_PER_PAGE=3)."""
        data = client.get("/").json()
        assert len(_carousels(data)) == 3

    def test_the_reading_interests_lead_page_one(self, mock_single_record):
        data = client.get("/").json()
        interests = data["groups"][0]
        assert interests["metadata"]["title"] == "Reading interests"
        nav = interests["navigation"]
        assert len(nav) == 26
        assert all(n["rel"] == "https://openlibrary.org/opds/rel/reading-interest" for n in nav)
        true_crime = next(n for n in nav if n["title"] == "True crime")
        assert true_crime["properties"] == {"code": "true-crime", "icon": "interest-true-crime"}
        assert "/search?sort=trending&interest=true-crime" in true_crime["href"]

    def test_page2_groups(self, mock_single_record):
        """Page 2 returns the next batch of groups."""
        data = client.get("/?page=2").json()
        assert len(data.get("groups", [])) == 3

    def test_page3_groups(self, mock_single_record):
        """Page 3 returns the remaining group (7 total English groups)."""
        data = client.get("/?page=3").json()
        assert len(data.get("groups", [])) == 1

    def test_next_link_on_page1(self, mock_single_record):
        """Page 1 includes a 'next' link."""
        data = client.get("/").json()
        rels = {lnk["rel"] for lnk in data.get("links", [])}
        assert "next" in rels
        assert "previous" not in rels

    def test_previous_link_on_page2(self, mock_single_record):
        """Page 2 includes both 'next' and 'previous' links."""
        data = client.get("/?page=2").json()
        rels = {lnk["rel"] for lnk in data.get("links", [])}
        assert "next" in rels
        assert "previous" in rels

    def test_last_page_no_next(self, mock_single_record):
        """Last page has 'previous' but no 'next' link."""
        data = client.get("/?page=3").json()
        rels = {lnk["rel"] for lnk in data.get("links", [])}
        assert "next" not in rels
        assert "previous" in rels

    def test_navigation_only_on_page1(self, mock_single_record):
        """Navigation items only appear on page 1."""
        data1 = client.get("/").json()
        data2 = client.get("/?page=2").json()
        assert len(data1.get("navigation", [])) > 0
        assert len(data2.get("navigation", [])) == 0

    def test_facets_present_on_all_pages(self, mock_single_record):
        """build_home_facets is called on every page, not just page 1 (issue #71)."""
        stub = [{"metadata": {"title": "Availability"}, "links": []}]
        with patch(BUILD_HOME_FACETS_PATCH_TARGET, return_value=stub) as mock_hf:
            for page in (1, 2, 3):
                data = client.get(f"/?page={page}").json()
                assert data["facets"] == stub, f"facets missing on page {page}"
        assert mock_hf.call_count == 3, "build_home_facets must be called for every page"

    def test_empty_groups_filtered(self, mock_empty_search):
        """When search returns no records, groups are filtered out."""
        data = client.get("/").json()
        assert len(data.get("groups", [])) == 0

    def test_navigation_hidden_when_no_groups(self, mock_empty_search):
        """Navigation is hidden when there are no loaded groups."""
        data = client.get("/").json()
        assert data.get("navigation", []) == []

    def test_links_include_self_and_search(self, mock_empty_search):
        data = client.get("/").json()
        rels = {lnk["rel"] for lnk in data.get("links", [])}
        assert "self" in rels
        assert "search" in rels

    def test_self_link_uses_base_url(self, mock_empty_search):
        with patch("app.routes.opds.OPDS_BASE_URL", "https://example.com/opds"):
            data = client.get("/").json()
        self_link = next(l for l in data["links"] if l["rel"] == "self")
        assert self_link["href"] == "https://example.com/opds/"

    def test_publication_self_links_use_opds_base(self):
        from pyopds2_openlibrary import OpenLibraryDataProvider as OLP
        record = _make_record(edition_key="OL99M")
        with patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[record], total=1)):
            with patch("app.routes.opds.OPDS_BASE_URL", "https://myopds.example.com"):
                with patch.object(OLP, "BASE_URL", "https://myopds.example.com"):
                    data = client.get("/").json()
        for group in data.get("groups", []):
            for pub in group.get("publications", []):
                self_link = next(
                    (l for l in pub["links"] if l["rel"] == "self"), None
                )
                if self_link:
                    assert self_link["href"].startswith("https://myopds.example.com/")
                    assert "openlibrary.org" not in self_link["href"]

    def test_home_defaults_to_all_languages(self, mock_empty_search):
        """Homepage defaults to all languages (no filter)."""
        client.get("/")
        for call in mock_empty_search.call_args_list:
            assert call.kwargs.get("language") is None

    def test_home_english_filter(self, mock_empty_search):
        """Passing language=en on homepage filters to English."""
        client.get("/?language=en")
        for call in mock_empty_search.call_args_list:
            assert call.kwargs.get("language") == "en"

    def test_home_limit_param_overrides_default(self, mock_empty_search):
        """?limit=N on the home route overrides the language-default per-group cap."""
        client.get("/?language=fr&limit=15")
        group_calls = [c for c in mock_empty_search.call_args_list
                       if c.kwargs.get("facets") is not None]
        assert group_calls
        for call in group_calls:
            assert call.kwargs.get("limit") == 15

    def test_home_limit_zero_keeps_language_default(self, mock_empty_search):
        """?limit=0 (or omitted) falls back to language default: 25 EN, 100 non-EN."""
        client.get("/?language=fr")
        fr_calls = [c for c in mock_empty_search.call_args_list
                    if c.kwargs.get("facets") is not None]
        assert fr_calls
        for call in fr_calls:
            assert call.kwargs.get("limit") == 50
        mock_empty_search.reset_mock()
        client.get("/")
        en_calls = [c for c in mock_empty_search.call_args_list
                    if c.kwargs.get("facets") is not None]
        assert en_calls
        for call in en_calls:
            assert call.kwargs.get("limit") == 25

    def test_home_non_english_drops_require_cover(self, mock_empty_search):
        """Non-English homepage groups use require_cover=False + larger limit
        so subject carousels don't silently empty out."""
        client.get("/?language=fr")
        # build_home_feed.fetch_one passes language as a kwarg, so identify
        # group-fetch calls by presence of "facets" + non-empty title.
        group_calls = [c for c in mock_empty_search.call_args_list
                       if c.kwargs.get("facets") is not None]
        assert group_calls, "expected at least one group search call"
        for call in group_calls:
            assert call.kwargs.get("require_cover") is False
            assert call.kwargs.get("limit") == 50

    def test_home_english_keeps_require_cover_and_default_limit(self, mock_empty_search):
        """English homepage keeps the cover requirement and 25-result limit."""
        client.get("/?language=en")
        group_calls = [c for c in mock_empty_search.call_args_list
                       if c.kwargs.get("facets") is not None]
        assert group_calls, "expected at least one group search call"
        for call in group_calls:
            assert call.kwargs.get("require_cover") is True
            assert call.kwargs.get("limit") == 25

    def test_home_non_english_drops_year_filter_on_romance(self):
        """Non-English Romance/Textbooks groups drop the English year window."""
        from pyopds2_openlibrary import OpenLibraryDataProvider
        en_groups = OpenLibraryDataProvider._home_groups_config(language="en")
        fr_groups = OpenLibraryDataProvider._home_groups_config(language="fr")
        en_romance = next(g for g in en_groups if g[0] == "Romance")
        fr_romance = next(g for g in fr_groups if g[0] == "Romance")
        assert "first_publish_year:[1930 TO *]" in en_romance[1]
        assert "first_publish_year:[1930 TO *]" not in fr_romance[1]
        en_tb = next(g for g in en_groups if g[0] == "Textbooks")
        fr_tb = next(g for g in fr_groups if g[0] == "Textbooks")
        assert "publish_year:[1990 TO *]" in en_tb[1]
        assert "publish_year:[1990 TO *]" not in fr_tb[1]

    def test_home_groups_config_keeps_all_groups_regardless_of_corpus_size(self):
        """Even a tiny-corpus language gets all 6 non-English groups attempted —
        the empty-publications filter at the end of build_home_feed is what
        drops carousels that come back zero. Pruning by corpus size was removed
        because it hid groups that would have filled fine for mid-tier languages."""
        from pyopds2_openlibrary import OpenLibraryDataProvider
        tiny = OpenLibraryDataProvider._home_groups_config(
            language="xx", language_counts={"xx": 50},
        )
        large = OpenLibraryDataProvider._home_groups_config(
            language="fr", language_counts={"fr": 352111},
        )
        expected = {"Trending Books", "Classic Books", "Romance",
                    "Kids", "Thrillers", "Textbooks"}
        assert expected <= {g[0] for g in tiny}
        assert expected <= {g[0] for g in large}

    def test_home_groups_config_english_ignores_counts(self):
        """English path never prunes — even with a deliberately tiny count."""
        from pyopds2_openlibrary import OpenLibraryDataProvider
        groups = OpenLibraryDataProvider._home_groups_config(
            language="en", language_counts={"en": 5},
        )
        titles = [g[0] for g in groups]
        for required in ("Trending Books", "Classic Books", "Romance",
                         "Kids", "Thrillers", "Textbooks", "Standard Ebooks"):
            assert required in titles

    def test_upstream_error_omits_shelf(self):
        """If one shelf fails upstream, the rest still load."""
        call_count = 0
        record = _make_record()
        _req = httpx.Request("GET", "https://openlibrary.org/search.json")

        def flaky_search(**kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise httpx.HTTPStatusError(
                    "500 Server Error",
                    request=_req,
                    response=httpx.Response(500, request=_req),
                )
            return _make_search_response(records=[record], total=1)

        with patch(SEARCH_PATCH_TARGET, side_effect=flaky_search):
            resp = client.get("/")
        assert resp.status_code == 200
        data = resp.json()
        # All groups are fetched, the failed one is dropped, and the survivors
        # are paginated — so page 1 still fills to GROUPS_PER_PAGE (3).
        assert len(_carousels(data)) == 3


# ---------------------------------------------------------------------------
# GET /search
# ---------------------------------------------------------------------------

class TestOpdsSearch:
    def test_returns_200(self, mock_single_record):
        resp = client.get("/search?query=Python")
        assert resp.status_code == 200

    def test_total_none_does_not_crash(self):
        record = _make_record(title="Python Cookbook")
        with patch(
            SEARCH_PATCH_TARGET,
            return_value=_make_search_response(records=[record], total=None),
        ):
            resp = client.get("/search?query=Python&mode=buyable")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data.get("publications", [])) == 1

    def test_content_type(self, mock_empty_search):
        resp = client.get("/search")
        assert "application/opds+json" in resp.headers["content-type"]

    def test_metadata_title(self, mock_empty_search):
        data = client.get("/search").json()
        assert data["metadata"]["title"] == "Search Results"

    def test_publications_in_response(self):
        record = _make_record(title="Python Cookbook")
        with patch(
            SEARCH_PATCH_TARGET,
            return_value=_make_search_response(records=[record], total=1),
        ):
            data = client.get("/search?query=Python").json()
        assert len(data.get("publications", [])) == 1
        assert data["publications"][0]["metadata"]["title"] == "Python Cookbook"

    def test_pagination_params_forwarded(self, mock_empty_search):
        client.get("/search?query=test&page=2&limit=10")
        mock_empty_search.assert_called_once_with(
            query="test", limit=10, offset=10, sort=None, facets={"mode": "everything"},
            language=None, title=None, require_cover=False, media_type=None, access=None,
            prefer_provider="standard_ebooks",
        )

    def test_invalid_limit_rejected(self):
        resp = client.get("/search?limit=0")
        assert resp.status_code == 422

    def test_invalid_page_rejected(self):
        resp = client.get("/search?page=0")
        assert resp.status_code == 422

    def test_self_link_uses_base_url_with_query(self):
        with patch(SEARCH_PATCH_TARGET, return_value=_make_search_response()):
            with patch("app.routes.opds.OPDS_BASE_URL", "https://myopds.example.com"):
                data = client.get("/search?query=hello&sort=trending").json()
        self_link = next(l for l in data["links"] if l["rel"] == "self")
        assert self_link["href"].startswith("https://myopds.example.com/search?")
        assert "query=hello" in self_link["href"]

    def test_publication_self_links_use_opds_base(self):
        from pyopds2_openlibrary import OpenLibraryDataProvider as OLP
        record = _make_record(edition_key="OL42M")
        with patch(
            SEARCH_PATCH_TARGET,
            return_value=_make_search_response(records=[record], total=1),
        ):
            with patch("app.routes.opds.OPDS_BASE_URL", "https://myopds.example.com"):
                with patch.object(OLP, "BASE_URL", "https://myopds.example.com"):
                    data = client.get("/search?query=test").json()
        pub_self = next(
            l for l in data["publications"][0]["links"] if l["rel"] == "self"
        )
        assert pub_self["href"].startswith("https://myopds.example.com/")
        # A publication in a feed is the work; its editions are its alternates.
        # (Under /search?work= while the WAF lacks /works/; see _works_via_search.)
        assert "work=OL1W" in pub_self["href"]


# ---------------------------------------------------------------------------
# GET /works/{work_olid}
# ---------------------------------------------------------------------------

class TestOpdsWorks:
    """``/works/{olid}``: the work as a publication listing its editions.
    The list itself is the library's (tests there); here, the route."""

    WORK_PATCH_TARGET = "app.routes.opds.OpenLibraryDataProvider.work"

    @staticmethod
    def _work_publication():
        from pyopds2 import Link, Metadata, Publication

        return Publication(
            metadata=Metadata(title="Howl's Moving Castle"),
            links=[
                Link(rel="self", href="https://openlibrary.org/opds/works/OL60149W?language=en,fr",
                     type="application/opds-publication+json"),
                Link(rel="alternate", href="https://openlibrary.org/opds/books/OL1M",
                     type="application/opds-publication+json", title="Howl's Moving Castle",
                     properties={"edition": {"key": "OL1M", "offer": {"rel": "http://opds-spec.org/acquisition/open-access"}}}),
            ],
        )

    def test_returns_the_work_as_a_publication(self):
        with patch(self.WORK_PATCH_TARGET, return_value=self._work_publication()):
            resp = client.get("/works/OL60149W?language=en,fr")
        assert resp.status_code == 200
        assert "application/opds-publication+json" in resp.headers["content-type"]
        data = resp.json()
        assert data["metadata"]["title"] == "Howl's Moving Castle"
        editions = [l for l in data["links"] if l.get("properties", {}).get("edition")]
        assert editions[0]["properties"]["edition"]["offer"]["rel"].endswith("/open-access")

    def test_passes_the_canonical_language_and_the_access_filter_to_the_provider(self):
        with patch(self.WORK_PATCH_TARGET, return_value=self._work_publication()) as work:
            client.get("/works/OL60149W?language=FR,%20en&access=print_disabled")
        assert work.call_args.kwargs == {"work_olid": "OL60149W", "language": "fr,en", "access": "print_disabled", "edition": None, "media_type": None}

    def test_no_language_is_passed_as_none(self):
        with patch(self.WORK_PATCH_TARGET, return_value=self._work_publication()) as work:
            client.get("/works/OL60149W")
        assert work.call_args.kwargs["language"] is None

    def test_passes_the_edition_asked_for_and_caches_it_apart(self):
        with patch(self.WORK_PATCH_TARGET, return_value=self._work_publication()) as work:
            client.get("/works/OL60149W?language=en&edition=OL7M")
            client.get("/works/OL60149W?language=en&edition=OL8M")
        assert [c.kwargs["edition"] for c in work.call_args_list] == ["OL7M", "OL8M"]

    def test_audiobooks_alone_reach_the_provider_and_any_other_value_is_none(self):
        with patch(self.WORK_PATCH_TARGET, return_value=self._work_publication()) as work:
            client.get("/works/OL60149W?language=en&media_type=Audiobook")
            client.get("/works/OL60149W?language=en&media_type=ebook")
            client.get("/works/OL60149W?language=en&media_type=ebook,audiobook")
        assert [c.kwargs["media_type"] for c in work.call_args_list] == ["audiobook", None, None]

    def test_an_edition_that_is_not_an_edition_olid_is_none(self):
        with patch(self.WORK_PATCH_TARGET, return_value=self._work_publication()) as work:
            client.get("/works/OL60149W?edition=OL1W")
        assert work.call_args.kwargs["edition"] is None

    def test_404_when_there_is_no_such_work_or_nothing_to_list(self):
        with patch(self.WORK_PATCH_TARGET, return_value=None):
            resp = client.get("/works/OL0W")
        assert resp.status_code == 404
        assert "OL0W" in resp.json()["detail"]

    def test_502_when_open_library_fails(self):
        request = httpx.Request("GET", "https://openlibrary.org/search.json")
        error = httpx.HTTPStatusError("boom", request=request, response=httpx.Response(500, request=request))
        with patch(self.WORK_PATCH_TARGET, side_effect=error):
            resp = client.get("/works/OL60149W")
        assert resp.status_code == 502

    def test_waf_allow_list_admits_the_route(self):
        import re
        from pathlib import Path

        doc = Path(__file__).resolve().parent.parent / "WAF_ENDPOINTS.md"
        combined = re.search(r"```\n(\^/.*)\n```", doc.read_text(encoding="utf-8")).group(1)
        allow = re.compile(combined)
        assert allow.match("/works/OL60149W")
        assert allow.match("/works/OL60149W?language=en,fr")
        assert allow.match("/works/OL60149W/editions")
        assert allow.match("/works/OL60149W/editions?language=en,fr&page=2")
        assert not allow.match("/works/OL60149W/other")
        assert allow.match("/books/OL1M")


class TestOpdsWorkEditions:
    """``/works/{olid}/editions``: every edition of a work as a feed. The
    list itself is the library's (tests there); here, the route."""

    PATCH_TARGET = "app.routes.opds.OpenLibraryDataProvider.work_editions"

    @staticmethod
    def _editions(count):
        from pyopds2 import Link, Metadata, Publication

        return [
            Publication(
                metadata=Metadata(title=f"Edition {i}"),
                links=[Link(rel="self", href=f"https://openlibrary.org/opds/works/OL60149W?edition=OL{i}M",
                            type="application/opds-publication+json")],
            )
            for i in range(1, count + 1)
        ]

    def test_returns_a_feed_of_the_editions(self):
        with patch(self.PATCH_TARGET, return_value=self._editions(3)) as editions:
            resp = client.get("/works/OL60149W/editions?language=FR,%20en&access=print_disabled")
        assert resp.status_code == 200
        assert "application/opds+json" in resp.headers["content-type"]
        data = resp.json()
        assert [p["metadata"]["title"] for p in data["publications"]] == ["Edition 1", "Edition 2", "Edition 3"]
        assert data["metadata"]["numberOfItems"] == 3
        assert editions.call_args.kwargs == {"work_olid": "OL60149W", "language": "fr,en", "access": "print_disabled", "media_type": None}
        self_link = next(l for l in data["links"] if l["rel"] == "self")
        # Spelled under /search while the WAF lacks /works/ (TestWorksViaSearch).
        assert self_link["href"].endswith("/search?work=OL60149W&editions=all&language=fr,en&access=print_disabled")
        assert not any(l["rel"] == "next" for l in data["links"])

    def test_pages_the_list_from_one_cache_entry(self):
        rec = RecordingCacheBackend()
        fastapi_app.dependency_overrides[get_cache] = lambda: rec
        with patch(self.PATCH_TARGET, return_value=self._editions(5)):
            first = client.get("/works/OL60149W/editions?language=de&limit=2").json()
            second = client.get("/works/OL60149W/editions?language=de&limit=2&page=2").json()
        assert [p["metadata"]["title"] for p in first["publications"]] == ["Edition 1", "Edition 2"]
        assert [p["metadata"]["title"] for p in second["publications"]] == ["Edition 3", "Edition 4"]
        next_link = next(l for l in first["links"] if l["rel"] == "next")
        assert next_link["href"].endswith("/search?work=OL60149W&editions=all&language=de&limit=2&page=2")
        assert any(l["rel"] == "previous" for l in second["links"])
        keys = [k for k, _ in rec.cached_calls if k.startswith("opds:work_editions:")]
        assert len(keys) == 2 and keys[0] == keys[1]

    def test_the_list_is_fresh_for_minutes_and_refreshed_in_the_background(self):
        # The loan states ride in the list, so it is kept for five minutes,
        # not the hours of a book, and served stale while it is fetched again.
        from app.cache import TTL_WORK_EDITIONS_SECONDS, TTL_WORK_EDITIONS_STALE_SECONDS

        calls = {}

        class SwrCache(NullCacheBackend):
            async def cached_swr(self, key, fresh_ttl, stale_ttl, fetch, is_valid=None):
                calls[key] = (fresh_ttl, stale_ttl)
                return await fetch()

        fastapi_app.dependency_overrides[get_cache] = lambda: SwrCache()
        with patch(self.PATCH_TARGET, return_value=self._editions(1)):
            assert client.get("/works/OL60149W/editions").status_code == 200
        assert TTL_WORK_EDITIONS_SECONDS == 5 * 60
        assert [v for k, v in calls.items() if k.startswith("opds:work_editions:")] == [
            (TTL_WORK_EDITIONS_SECONDS, TTL_WORK_EDITIONS_STALE_SECONDS),
        ]

    def test_an_empty_list_is_an_empty_feed(self):
        with patch(self.PATCH_TARGET, return_value=[]):
            resp = client.get("/works/OL60149W/editions?language=it")
        assert resp.status_code == 200
        assert resp.json()["metadata"]["numberOfItems"] == 0
        assert resp.json()["publications"] == []

    def test_a_malformed_work_is_404_and_reaches_nothing(self):
        with patch(self.PATCH_TARGET) as editions:
            assert client.get("/works/OL1M/editions").status_code == 404
        editions.assert_not_called()

    def test_search_with_work_and_editions_all_answers_the_feed(self):
        with patch(self.PATCH_TARGET, return_value=self._editions(2)) as editions:
            with patch("app.routes.opds.OPDS_BASE_URL", "https://openlibrary.org/opds"):
                with patch("pyopds2_openlibrary.OpenLibraryDataProvider.OPDS_BASE_URL", "https://openlibrary.org/opds"):
                    resp = client.get("/search?work=OL60149W&editions=all&language=sv&media_type=audiobook")
        assert resp.status_code == 200
        assert editions.call_args.kwargs == {"work_olid": "OL60149W", "language": "sv", "access": None, "media_type": "audiobook"}
        self_link = next(l for l in resp.json()["links"] if l["rel"] == "self")
        assert self_link["href"] == "https://openlibrary.org/opds/search?work=OL60149W&editions=all&language=sv&media_type=audiobook"


class TestWorksViaSearch:
    """TEMPORARY, reverted with the commit that added it: works served at
    /search?work=OL…W until the WAF admits /works/."""

    WORK_PATCH_TARGET = "app.routes.opds.OpenLibraryDataProvider.work"

    def test_search_with_work_answers_the_work(self):
        with patch(self.WORK_PATCH_TARGET, return_value=TestOpdsWorks._work_publication()) as work:
            resp = client.get("/search?work=OL60149W&language=en,fr&mode=ebooks&access=print_disabled")
        assert resp.status_code == 200
        assert "application/opds-publication+json" in resp.headers["content-type"]
        assert work.call_args.kwargs == {"work_olid": "OL60149W", "language": "en,fr", "access": "print_disabled", "edition": None, "media_type": None}

    def test_search_with_work_passes_the_edition(self):
        with patch(self.WORK_PATCH_TARGET, return_value=TestOpdsWorks._work_publication()) as work:
            client.get("/search?work=OL60149W&language=en&edition=OL1M")
        assert work.call_args.kwargs["edition"] == "OL1M"

    def test_search_with_work_passes_audiobooks(self):
        with patch(self.WORK_PATCH_TARGET, return_value=TestOpdsWorks._work_publication()) as work:
            client.get("/search?work=OL60149W&media_type=audiobook")
        assert work.call_args.kwargs["media_type"] == "audiobook"

    def test_a_malformed_work_is_404_and_reaches_nothing(self):
        with patch(self.WORK_PATCH_TARGET) as work:
            assert client.get("/search?work=OL1M").status_code == 404
        work.assert_not_called()

    def test_work_hrefs_are_written_under_search_and_nothing_else_is(self):
        with patch(self.WORK_PATCH_TARGET, return_value=TestOpdsWorks._work_publication()):
            with patch("app.routes.opds.OPDS_BASE_URL", "https://openlibrary.org/opds"):
                data = client.get("/works/OL60149W?language=en,fr").json()
        self_link = next(l for l in data["links"] if l["rel"] == "self")
        assert self_link["href"] == "https://openlibrary.org/opds/search?work=OL60149W&language=en,fr"
        edition = next(l for l in data["links"] if l["rel"] == "alternate")
        assert edition["href"] == "https://openlibrary.org/opds/books/OL1M"

    def test_the_rewrite_spares_the_html_work_page_and_other_hosts(self):
        from pyopds2_openlibrary import OpenLibraryDataProvider as OLP

        with patch.object(OLP, "OPDS_BASE_URL", "https://openlibrary.org/opds"):
            out = opds_module._works_via_search({"links": [
                {"href": "https://openlibrary.org/works/OL1W", "type": "text/html"},
                {"href": "https://openlibrary.org/opds/works/OL1W"},
                {"href": "https://elsewhere.org/opds/works/OL1W"},
                {"href": "https://openlibrary.org/opds/works/OL1W/editions"},
            ]})
        assert [l["href"] for l in out["links"]] == [
            "https://openlibrary.org/works/OL1W",
            "https://openlibrary.org/opds/search?work=OL1W",
            "https://elsewhere.org/opds/works/OL1W",
            "https://openlibrary.org/opds/search?work=OL1W&editions=all",
        ]

    def test_feed_publications_link_to_the_work_under_search(self):
        from pyopds2_openlibrary import OpenLibraryDataProvider as OLP

        record = _make_record()
        with patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[record], total=1)):
            with patch("app.routes.opds.OPDS_BASE_URL", "https://myopds.example.com"):
                with patch.object(OLP, "BASE_URL", "https://myopds.example.com"):
                    data = client.get("/search?query=test").json()
        pub_self = next(l for l in data["publications"][0]["links"] if l["rel"] == "self")
        assert pub_self["href"] == "https://myopds.example.com/search?work=OL1W"


# ---------------------------------------------------------------------------
# GET /books/{edition_olid}
# ---------------------------------------------------------------------------

class TestOpdsBooks:
    def test_returns_200_for_known_edition(self):
        record = _make_record(title="Moby-Dick", edition_key="OL7353617M")
        with patch(
            SEARCH_PATCH_TARGET,
            return_value=_make_search_response(records=[record], total=1),
        ):
            resp = client.get("/books/OL7353617M")
        assert resp.status_code == 200

    def test_scoped_to_a_provider_it_serves_that_providers_links_alone(self):
        from pyopds2_openlibrary import OpenLibraryDataRecord

        record = OpenLibraryDataRecord.model_validate({
            "key": "/works/OL1W", "title": "Two Offers",
            "editions": {"docs": [{"key": "/books/OL7M", "title": "Two Offers", "ebook_access": "public", "providers": [
                {"provider_name": "standard_ebooks", "url": "https://standardebooks.org/x.epub", "format": "epub", "access": "open-access"},
                {"provider_name": "kobo", "url": "https://kobo.example/x", "format": "web", "access": "buy", "price": "3.00 USD"},
            ]}]},
        })
        with patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[record], total=1)):
            whole = client.get("/books/OL7M").json()
            scoped = client.get("/books/OL7M?provider=kobo").json()
        hrefs = lambda doc: [l["href"] for l in doc["links"]]
        assert "https://standardebooks.org/x.epub" in hrefs(whole)
        assert "https://kobo.example/x" in hrefs(scoped)
        assert "https://standardebooks.org/x.epub" not in hrefs(scoped)
        assert next(l for l in scoped["links"] if l["rel"] == "self")["href"].endswith("/books/OL7M?provider=kobo")

    def test_content_type(self, mock_single_record):
        resp = client.get("/books/OL1M")
        assert "application/opds-publication+json" in resp.headers["content-type"]

    def test_returns_404_for_unknown_edition(self):
        with patch(
            SEARCH_PATCH_TARGET,
            return_value=_make_search_response(records=[], total=0),
        ):
            resp = client.get("/books/OL9999999M")
        assert resp.status_code == 404

    def test_404_body_has_detail(self):
        with patch(
            SEARCH_PATCH_TARGET,
            return_value=_make_search_response(records=[], total=0),
        ):
            data = client.get("/books/OL9999999M").json()
        assert "detail" in data

    def test_returns_404_when_edition_has_no_acquisition_link(self):
        """OL58393454M: a LibriVox work whose only provider is an ``audio``
        entry produces no acquisition (or IA webpub) link, so the entry must be
        hidden rather than served as an unusable publication."""
        librivox_only = {
            "key": "/works/OL39379W",
            "title": "A Room of One's Own",
            "ebook_access": "public",
            "id_librivox": ["21236"],
            "editions": {"numFound": 1, "start": 0, "numFoundExact": True,
                         "docs": [{"key": "/books/OL58393454M",
                                   "title": "A Room of One's Own",
                                   "ebook_access": "public",
                                   "cover_i": 14858513,
                                   "providers": [{"provider_name": "librivox",
                                                  "format": "audio",
                                                  "access": "open-access",
                                                  "url": "https://librivox.org/21236"}]}]},
        }
        with patch("pyopds2_openlibrary._get") as mock_get:
            mock_get.return_value.json.return_value = {"docs": [librivox_only], "numFound": 1}
            resp = client.get("/books/OL58393454M")
        assert resp.status_code == 404

    def test_cover_link_reports_served_dimensions(self):
        """Cover links carry the pixel size of the linked ``-L.jpg`` so clients
        can size skeleton loaders before the image arrives.  Solr reports the
        443x685 original; the covers server scales ``-L`` to fit 500x500, so
        the link must say 323x500.  Drives the real provider so a regression in
        the pinned pyopds2_openlibrary shows up here."""
        doc = {
            "key": "/works/OL82536W",
            "title": "Harry Potter and the Prisoner of Azkaban",
            "ebook_access": "public",
            "editions": {"numFound": 1, "start": 0, "numFoundExact": True,
                         "docs": [{"key": "/books/OL39432403M",
                                   "title": "Harry Potter and the Prisoner of Azkaban",
                                   "ebook_access": "public",
                                   "cover_i": 10580435,
                                   "cover_width": 443,
                                   "cover_height": 685,
                                   "providers": [{"provider_name": "ia",
                                                  "format": "epub",
                                                  "access": "open-access",
                                                  "url": "https://archive.org/download/x/x.epub"}]}]},
        }
        with patch("pyopds2_openlibrary._get") as mock_get:
            mock_get.return_value.json.return_value = {"docs": [doc], "numFound": 1}
            resp = client.get("/books/OL39432403M")
        assert resp.status_code == 200
        (cover,) = resp.json()["images"]
        assert cover["href"] == "https://covers.openlibrary.org/b/id/10580435-L.jpg"
        assert (cover["width"], cover["height"]) == (323, 500)
        # The dimensions are not in OL's default field set; the provider must ask.
        requested = [c.kwargs.get("params", {}).get("fields", "") for c in mock_get.call_args_list]
        assert any("cover_width" in f and "cover_height" in f for f in requested)

    def test_self_link_uses_opds_base(self):
        from pyopds2_openlibrary import OpenLibraryDataProvider as OLP
        record = _make_record(edition_key="OL55M")
        with patch(
            SEARCH_PATCH_TARGET,
            return_value=_make_search_response(records=[record], total=1),
        ):
            with patch("app.routes.opds.OPDS_BASE_URL", "https://myopds.example.com"):
                with patch.object(OLP, "BASE_URL", "https://myopds.example.com"):
                    data = client.get("/books/OL55M").json()
        self_link = next(l for l in data["links"] if l["rel"] == "self")
        assert self_link["href"].startswith("https://myopds.example.com/")
        assert "OL55M" in self_link["href"]
        assert "openlibrary.org" not in self_link["href"]


# ---------------------------------------------------------------------------
# Upstream error handling
# ---------------------------------------------------------------------------

class TestUpstreamErrors:
    def test_httpx_http_status_error_returns_502(self):
        _req = httpx.Request("GET", "https://openlibrary.org/search.json")
        exc = httpx.HTTPStatusError(
            "500 Server Error",
            request=_req,
            response=httpx.Response(500, request=_req),
        )
        with patch(SEARCH_PATCH_TARGET, side_effect=exc):
            resp = client.get("/search?query=test")
        assert resp.status_code == 502

    def test_httpx_request_error_returns_502(self):
        _req = httpx.Request("GET", "https://openlibrary.org/search.json")
        exc = httpx.ConnectError("Connection refused", request=_req)
        with patch(SEARCH_PATCH_TARGET, side_effect=exc):
            resp = client.get("/search?query=test")
        assert resp.status_code == 502
        assert resp.json()["detail"] == "Could not reach OpenLibrary: ConnectError: Connection refused"

    def test_a_request_error_without_a_message_is_named_by_its_type(self, caplog):
        _req = httpx.Request("GET", "https://openlibrary.org/search.json")
        exc = httpx.WriteTimeout("", request=_req)
        with patch(SEARCH_PATCH_TARGET, side_effect=exc), caplog.at_level("ERROR"):
            resp = client.get("/search?query=test")
        assert resp.status_code == 502
        assert resp.json()["detail"] == "Could not reach OpenLibrary: WriteTimeout"
        assert "upstream request error WriteTimeout url=https://openlibrary.org/search.json" in caplog.text

    def test_a_full_connection_pool_is_503_and_a_warning(self, caplog):
        _req = httpx.Request("GET", "https://openlibrary.org/search.json")
        exc = httpx.PoolTimeout("", request=_req)
        with patch(SEARCH_PATCH_TARGET, side_effect=exc), \
                patch("app.routes.opds.sentry_sdk.capture_message") as capture, \
                caplog.at_level("WARNING"):
            resp = client.get("/search?query=test")
        assert resp.status_code == 503
        assert resp.headers["Retry-After"] == "5"
        assert "upstream pool full url=https://openlibrary.org/search.json" in caplog.text
        assert not [r for r in caplog.records if r.levelname == "ERROR"]
        capture.assert_called_once_with("OL connection pool full", level="warning")

    def test_a_request_error_without_a_request_still_logs(self):
        with patch(SEARCH_PATCH_TARGET, side_effect=httpx.ReadTimeout("timed out")):
            resp = client.get("/search?query=test")
        assert resp.status_code == 502
        assert resp.json()["detail"] == "Could not reach OpenLibrary: ReadTimeout: timed out"


# ---------------------------------------------------------------------------
# Search modes
# ---------------------------------------------------------------------------

class TestSearchModes:
    def test_ebooks_mode_forwarded(self, mock_empty_search):
        client.get("/search?query=test&mode=ebooks")
        mock_empty_search.assert_called_once_with(
            query="test", limit=25, offset=0, sort=None, facets={"mode": "ebooks"},
            language=None, title=None, require_cover=False, media_type=None, access=None,
            prefer_provider="standard_ebooks",
        )

    def test_open_access_mode_forwarded(self, mock_empty_search):
        client.get("/search?query=test&mode=open_access")
        mock_empty_search.assert_called_once_with(
            query="test", limit=25, offset=0, sort=None, facets={"mode": "open_access"},
            language=None, title=None, require_cover=False, media_type=None, access=None,
            prefer_provider="standard_ebooks",
        )

    def test_prefer_provider_forwarded(self, mock_empty_search):
        client.get("/search?query=ebook_provider:standard_ebooks&prefer_provider=Standard_Ebooks")
        assert mock_empty_search.call_args.kwargs["prefer_provider"] == "standard_ebooks"

    def test_a_prefer_provider_that_names_no_provider_is_none(self, mock_empty_search):
        client.get("/search?query=test&prefer_provider=x:*")
        assert "prefer_provider" not in mock_empty_search.call_args.kwargs

    def test_prefers_standard_ebooks_when_none_is_named(self, mock_empty_search):
        client.get("/search?query=sense%20and%20sensibility")
        assert mock_empty_search.call_args.kwargs["prefer_provider"] == "standard_ebooks"

    def test_an_empty_prefer_provider_prefers_none(self, mock_empty_search):
        client.get("/search?query=test&prefer_provider=")
        assert "prefer_provider" not in mock_empty_search.call_args.kwargs

    def test_audiobooks_alone_prefer_no_provider(self, mock_empty_search):
        client.get("/search?query=test&media_type=audiobook")
        assert "prefer_provider" not in mock_empty_search.call_args.kwargs

    def test_both_media_types_prefer_standard_ebooks(self, mock_empty_search):
        client.get("/search?query=test&media_type=ebook,audiobook")
        assert mock_empty_search.call_args.kwargs["prefer_provider"] == "standard_ebooks"

    def test_access_print_disabled_forwarded(self, mock_empty_search):
        client.get("/search?query=test&access=print_disabled")
        mock_empty_search.assert_called_once_with(
            query="test", limit=25, offset=0, sort=None, facets={"mode": "everything"},
            language=None, title=None, require_cover=False, media_type=None, access="print_disabled",
            prefer_provider="standard_ebooks",
        )

    def test_buyable_mode_forwarded(self, mock_empty_search):
        client.get("/search?query=test&mode=buyable")
        mock_empty_search.assert_called_once_with(
            query="test", limit=25, offset=0, sort=None, facets={"mode": "buyable"},
            language=None, title=None, require_cover=False, media_type=None, access=None,
            prefer_provider="standard_ebooks",
        )



# ---------------------------------------------------------------------------
# Facets
# ---------------------------------------------------------------------------

def _fake_facets(base_url="", query="test", sort=None, mode="everything", language=None, title=None, total=0, availability_counts=None, media_type=None, access=None, language_counts=None):
    """Return realistic facet data matching what build_facets now produces.

    Only the active mode/access link carries rel="self"; non-active links have no rel key,
    matching the real _build_availability_links / _build_access_links output.
    """
    counts = availability_counts or _FAKE_AVAILABILITY_COUNTS

    def _avail_link(mode_val, lbl, href):
        link = {"title": lbl, "href": href, "type": "application/opds+json",
                "properties": {"numberOfItems": counts.get(mode_val, 0)}}
        if mode_val == mode:
            link["rel"] = "self"
        return link

    active_access = access or "general"

    def _access_link(ac_val, lbl, href):
        link = {"title": lbl, "href": href, "type": "application/opds+json"}
        if ac_val == active_access:
            link["rel"] = "self"
        return link

    avail_links = [
        _avail_link("everything",  "Everything",            f"{base_url}/search?query={query}"),
        _avail_link("ebooks",      "Borrow",   f"{base_url}/search?query={query}&mode=ebooks"),
        _avail_link("open_access", "Open Access",    f"{base_url}/search?query={query}&mode=open_access"),
        _avail_link("buyable",     "Buy", f"{base_url}/search?query={query}&mode=buyable"),
    ]
    access_links = [
        _access_link("general",        "General",       f"{base_url}/search?query={query}"),
        _access_link("print_disabled", "Print Disabled", f"{base_url}/search?query={query}&access=print_disabled"),
    ]
    return [
        {"metadata": {"title": "Availability"}, "links": avail_links},
        {"metadata": {"title": "Accessibility"}, "links": access_links},
    ]


class TestFacets:
    @pytest.fixture(autouse=True)
    def mock_build_facets_with_data(self):
        """Override the autouse empty build_facets mock with real facet data."""
        def _build(**kwargs):
            return _fake_facets(**kwargs)
        with patch(BUILD_FACETS_PATCH_TARGET, create=True, side_effect=_build):
            yield

    def test_search_response_includes_facets(self, mock_empty_search):
        data = client.get("/search?query=test").json()
        assert "facets" in data
        assert len(data["facets"]) == 2

    def test_availability_facet_has_metadata_title(self, mock_empty_search):
        data = client.get("/search?query=test").json()
        facet_titles = {f["metadata"]["title"] for f in data["facets"]}
        assert "Availability" in facet_titles

    def test_no_sort_facet_in_response(self, mock_empty_search):
        data = client.get("/search?query=test").json()
        titles = [f["metadata"]["title"] for f in data["facets"]]
        assert "Sort" not in titles

    def test_active_availability_facet_has_self_rel(self, mock_empty_search):
        data = client.get("/search?query=test&mode=ebooks").json()
        avail = next(f for f in data["facets"] if f["metadata"]["title"] == "Availability")
        ebooks_link = next(l for l in avail["links"] if l["title"] == "Borrow")
        assert ebooks_link["rel"] == "self"

    def test_availability_labels_match_canonical(self, mock_empty_search):
        data = client.get("/search?query=test").json()
        avail = next(f for f in data["facets"] if f["metadata"]["title"] == "Availability")
        titles = {l["title"] for l in avail["links"]}
        assert "Everything" in titles
        assert "Borrow" in titles
        assert "Open Access" in titles
        assert "Buy" in titles
        assert "Print Disabled" not in titles

    def test_access_facet_present(self, mock_empty_search):
        data = client.get("/search?query=test").json()
        access_facet = next((f for f in data["facets"] if f["metadata"]["title"] == "Accessibility"), None)
        assert access_facet is not None
        titles = {l["title"] for l in access_facet["links"]}
        assert "General" in titles
        assert "Print Disabled" in titles

    def test_active_access_facet_has_self_rel(self, mock_empty_search):
        data = client.get("/search?query=test&access=print_disabled").json()
        access_facet = next(f for f in data["facets"] if f["metadata"]["title"] == "Accessibility")
        pd_link = next(l for l in access_facet["links"] if l["title"] == "Print Disabled")
        assert pd_link["rel"] == "self"

    def test_general_access_is_default_active(self, mock_empty_search):
        data = client.get("/search?query=test").json()
        access_facet = next(f for f in data["facets"] if f["metadata"]["title"] == "Accessibility")
        general_link = next(l for l in access_facet["links"] if l["title"] == "General")
        assert general_link.get("rel") == "self"


# ---------------------------------------------------------------------------
# Media type facet
# ---------------------------------------------------------------------------

class TestMediaTypeFacet:
    def test_media_type_forwarded_to_search(self, mock_empty_search):
        client.get("/search?query=test&media_type=audiobook")
        mock_empty_search.assert_called_once_with(
            query="test", limit=25, offset=0, sort=None, facets={"mode": "everything"},
            language=None, title=None, require_cover=False, media_type="audiobook", access=None,
        )

    def test_ebook_media_type_forwarded(self, mock_empty_search):
        client.get("/search?query=test&media_type=ebook")
        mock_empty_search.assert_called_once_with(
            query="test", limit=25, offset=0, sort=None, facets={"mode": "everything"},
            language=None, title=None, require_cover=False, media_type="ebook", access=None,
            prefer_provider="standard_ebooks",
        )

    def test_media_type_in_build_facets_call(self, mock_empty_search):
        with patch(BUILD_FACETS_PATCH_TARGET, return_value=[]) as mock_bf:
            client.get("/search?query=test&media_type=audiobook")
        _, kwargs = mock_bf.call_args
        assert kwargs.get("media_type") == "audiobook"

    def test_home_media_type_forwarded_to_search(self, mock_empty_search):
        client.get("/?media_type=ebook")
        for call in mock_empty_search.call_args_list:
            assert call.kwargs.get("media_type") == "ebook"


# ---------------------------------------------------------------------------
# Cache dev-mode bypass
# ---------------------------------------------------------------------------

class RecordingCacheBackend(NullCacheBackend):
    def __init__(self):
        self.cached_calls: list[tuple] = []  # (key, ttl)

    async def cached(self, key: str, ttl: int, fetch, is_valid=None):
        self.cached_calls.append((key, ttl))
        return await fetch()

    async def cached_swr(self, key: str, fresh_ttl: int, stale_ttl: int, fetch, is_valid=None):
        self.cached_calls.append((key, fresh_ttl))
        return await fetch()


class HitCacheBackend(NullCacheBackend):
    def __init__(self, data: dict):
        self._data = data

    async def cached(self, key: str, ttl: int, fetch, is_valid=None):
        return self._data

    async def cached_swr(self, key: str, fresh_ttl: int, stale_ttl: int, fetch, is_valid=None):
        return self._data


class ValidatorCacheBackend(NullCacheBackend):
    """Fetches through, and keeps the validator each call passed."""

    def __init__(self):
        self.validators: dict[str, object] = {}

    async def cached_swr(self, key: str, fresh_ttl: int, stale_ttl: int, fetch, is_valid=None):
        self.validators[key] = is_valid
        return await fetch()


class StoreCacheBackend(NullCacheBackend):
    """A dict for get/set; records what the warmer refreshes."""

    def __init__(self):
        self.store: dict[str, dict] = {}
        self.refreshed: list[tuple[str, int]] = []

    def get(self, key):
        return self.store.get(key)

    def set(self, key, value, ttl):
        self.store[key] = value

    async def refresh_swr(self, key, fresh_ttl, stale_ttl, fetch, is_valid=None):
        self.refreshed.append((key, fresh_ttl))
        await fetch()


class TestHomeWarmer:
    @pytest.fixture(autouse=True)
    def _fresh_worker(self, monkeypatch):
        monkeypatch.setattr(opds_module, "_home_seen_here", {})

    def _pass(self, store):
        import asyncio
        return asyncio.run(opds_module.warm_home_pages(store))

    def test_the_front_page_is_fresh_for_ten_minutes(self):
        from app import cache as cache_module
        assert cache_module.TTL_HOME_DEFAULT_SECONDS == 600
        assert cache_module.TTL_HOME_NONDEFAULT_SECONDS == 600
        assert opds_module.HOME_WARM_INTERVAL_SECONDS < 600

    def test_a_pass_re_renders_each_page_asked_for_under_its_own_key(self, mock_empty_search):
        store = StoreCacheBackend()
        rec = RecordingCacheBackend()
        fastapi_app.dependency_overrides[get_cache] = lambda: rec
        client.get("/?language=en,sv")
        client.get("/?language=fr&media_type=audiobook")
        [*served] = [k for k, _ in rec.cached_calls if k.startswith("opds:home:")]

        opds_module._home_seen_here.clear()
        fastapi_app.dependency_overrides[get_cache] = lambda: store
        client.get("/?language=en,sv")
        client.get("/?language=fr&media_type=audiobook")
        assert self._pass(store) == 2
        assert sorted(k for k, _ in store.refreshed) == sorted(served)
        assert all(ttl == 600 for _, ttl in store.refreshed)

    def test_the_same_page_is_one_entry(self, mock_empty_search):
        store = StoreCacheBackend()
        fastapi_app.dependency_overrides[get_cache] = lambda: store
        client.get("/?language=en,sv")
        client.get("/?language=en%2Csv")
        assert len(store.store[opds_module.HOME_SEEN_KEY]) == 1

    def test_a_page_not_asked_for_in_a_day_is_left_cold(self):
        import json, time
        store = StoreCacheBackend()
        params = {"base": "http://testserver", "mode": "everything", "language": "en", "page": 1,
                  "media_type": None, "access": None, "limit": 0}
        store.store[opds_module.HOME_SEEN_KEY] = {json.dumps(params, sort_keys=True): time.time() - 25 * 3600}
        assert self._pass(store) == 0

    def test_only_the_most_recent_are_kept(self, mock_empty_search):
        store = StoreCacheBackend()
        fastapi_app.dependency_overrides[get_cache] = lambda: store
        for page in range(1, opds_module.HOME_WARM_MAX + 6):
            client.get(f"/?page={page}")
        seen = store.store[opds_module.HOME_SEEN_KEY]
        assert len(seen) == opds_module.HOME_WARM_MAX

    def test_nothing_recorded_nothing_warmed(self):
        assert self._pass(StoreCacheBackend()) == 0


class TestSearchCategory:
    """A browsing category is asked for by its codes: the catalogue makes its
    query and title, and the page offers All and its subcategories."""

    def test_the_category_is_searched_and_titled(self, mock_empty_search):
        from pyopds2_openlibrary import browse_target, genre_query
        data = client.get("/search?sort=trending&category=fantasy").json()
        kwargs = mock_empty_search.call_args.kwargs
        assert kwargs["query"] == genre_query(browse_target("fantasy"))
        assert kwargs["title"] == "Fantasy"
        assert data["metadata"]["title"] == "Fantasy"

    def test_its_navigation_is_all_and_its_subcategories(self, mock_empty_search):
        data = client.get("/search?sort=trending&category=fantasy&language=en").json()
        nav = data["navigation"]
        assert [n["title"] for n in nav] == ["All", "Epic", "Urban", "Historical", "Romance"]
        assert nav[0]["rel"] == ["self", "https://openlibrary.org/opds/rel/all"]
        assert all("rel" not in n for n in nav[1:])
        assert nav[1]["href"] == "http://testserver/search?sort=trending&category=fantasy&subcategory=epic&language=en"

    def test_a_subcategory_is_its_own_books_under_the_categorys_title(self, mock_empty_search):
        from pyopds2_openlibrary import browse_target, genre_query
        data = client.get("/search?sort=trending&category=fantasy&subcategory=epic").json()
        assert mock_empty_search.call_args.kwargs["query"] == genre_query(browse_target("fantasy", "epic"))
        assert data["metadata"]["title"] == "Fantasy"
        assert [n.get("rel") for n in data["navigation"]] == [
            "https://openlibrary.org/opds/rel/all", "self", None, None, None,
        ]

    def test_a_title_given_is_kept_and_its_facets_keep_it(self, mock_empty_search):
        data = client.get("/search?sort=trending&category=fantasy&title=Similar+to+Dune").json()
        assert data["metadata"]["title"] == "Similar to Dune"
        for group in data["facets"]:
            for link in group["links"]:
                assert "category=fantasy&title=Similar+to+Dune" in link["href"]

    def test_the_facets_keep_the_codes(self, mock_empty_search):
        data = client.get("/search?sort=trending&category=fantasy&subcategory=epic").json()
        for group in data["facets"]:
            for link in group["links"]:
                assert "category=fantasy&subcategory=epic" in link["href"]
                assert "query=" not in link["href"]

    def test_a_category_with_no_subcategories_has_no_navigation(self, mock_empty_search):
        data = client.get("/search?sort=trending&category=classics").json()
        assert not data.get("navigation")

    def test_a_non_fiction_category_leaves_out_fiction_in_the_readers_languages(self, mock_empty_search):
        from pyopds2_openlibrary import browse_target, genre_query
        from pyopds2_openlibrary.browsing import NOT_FICTION
        client.get("/search?sort=trending&category=history&language=en,fr")
        kwargs = mock_empty_search.call_args.kwargs
        assert kwargs["query"] == genre_query(browse_target("history"))
        assert NOT_FICTION in kwargs["query"]
        assert kwargs["language"] == "en,fr"

    def test_humor_is_a_category_and_the_old_codes_are_gone(self, mock_empty_search):
        data = client.get("/search?sort=trending&category=humor").json()
        assert data["metadata"]["title"] == "Humor"
        assert client.get("/search?category=arts").status_code == 200
        assert client.get("/search?category=arts-and-culture").status_code == 404

    def test_an_unknown_code_is_404(self, mock_empty_search):
        assert client.get("/search?category=westerns").status_code == 404
        assert client.get("/search?category=fantasy&subcategory=westerns").status_code == 404
        assert not mock_empty_search.called


class TestSearchInterest:
    """A reading interest is asked for by its own code: its books, titled with
    its name, and no navigation, where its category's page has All and the
    subcategories."""

    def test_the_interest_is_searched_and_titled(self, mock_empty_search):
        from pyopds2_openlibrary import browse_target, genre_query
        data = client.get("/search?sort=trending&interest=crime").json()
        kwargs = mock_empty_search.call_args.kwargs
        assert kwargs["query"] == genre_query(browse_target("crime-and-thrillers", "crime"))
        assert data["metadata"]["title"] == "Crime"

    def test_it_has_no_navigation(self, mock_empty_search):
        assert not client.get("/search?sort=trending&interest=crime").json().get("navigation")
        # A whole category as an interest too: Fantasy has no pills either.
        assert not client.get("/search?sort=trending&interest=fantasy").json().get("navigation")

    def test_the_facets_keep_the_code_and_a_title_given(self, mock_empty_search):
        data = client.get("/search?sort=trending&interest=crime&title=Trending+in+Crime").json()
        assert data["metadata"]["title"] == "Trending in Crime"
        for group in data["facets"]:
            for link in group["links"]:
                assert "interest=crime&title=Trending+in+Crime" in link["href"]
                assert "query=" not in link["href"] and "category=" not in link["href"]

    def test_a_query_beside_it_narrows_it_and_the_facets_keep_both(self, mock_empty_search):
        from pyopds2_openlibrary import genre_query, reading_interest
        narrowing = 'publisher:"Standard Ebooks"'
        data = client.get(
            "/search?" + urlencode({"sort": "rating", "interest": "fantasy", "query": narrowing, "title": "Classic fantasy"})
        ).json()
        kwargs = mock_empty_search.call_args.kwargs
        assert kwargs["query"] == f"({genre_query(reading_interest('fantasy'))}) AND ({narrowing})"
        assert data["metadata"]["title"] == "Classic fantasy"
        for group in data["facets"]:
            for link in group["links"]:
                query = parse_qs(urlsplit(link["href"]).query)
                assert query["interest"] == ["fantasy"]
                assert query["query"] == [narrowing]

    @patch("pyopds2_openlibrary._get_http_client")
    def test_open_library_gets_the_narrowed_query_whole(self, mock_get_client):
        # A client's Classic shelf: the availability filter the search puts
        # in place of the query's own keeps the query's brackets, else Open
        # Library fails on it.
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"numFound": 0, "docs": []}
        mock_get_client.return_value.get.return_value = response
        narrowing = 'publisher:"Standard Ebooks" ebook_access:public'
        assert client.get("/search?" + urlencode({"sort": "readinglog,editions", "interest": "fantasy", "query": narrowing})).status_code == 200
        queries = [c.kwargs["params"]["q"] for c in mock_get_client.return_value.get.call_args_list if "q" in c.kwargs.get("params", {})]
        assert queries
        for q in queries:
            assert 'AND (publisher:"Standard Ebooks")' in q
            assert q.count("(") == q.count(")")
            # Public domain books alone, under Everything too.
            assert "borrowable" not in q

    def test_a_classic_shelf_offers_no_borrow_and_no_buy(self, mock_empty_search):
        narrowing = 'publisher:"Standard Ebooks" ebook_access:public'
        with patch(BUILD_FACETS_PATCH_TARGET, _REAL_BUILD_FACETS):
            data = client.get("/search?" + urlencode({"sort": "readinglog,editions", "interest": "fantasy", "query": narrowing})).json()
        [access] = [g for g in data["facets"] if g["metadata"]["title"] == "Access"]
        assert [link["title"] for link in access["links"]] == ["Everything", "Open Access"]

    def test_without_a_query_nothing_narrows_it(self, mock_empty_search):
        from pyopds2_openlibrary import genre_query, reading_interest
        client.get("/search?interest=fantasy")
        assert mock_empty_search.call_args.kwargs["query"] == genre_query(reading_interest("fantasy"))

    def test_an_unknown_code_is_404(self, mock_empty_search):
        assert client.get("/search?interest=westerns").status_code == 404
        assert client.get("/search?interest=action-and-adventure").status_code == 404
        assert not mock_empty_search.called


class TestSearchCache:
    def _search_calls(self, rec):
        return [(k, t) for k, t in rec.cached_calls if k.startswith("opds:search_answer:")]

    def test_a_miss_fetches_and_the_answer_is_kept_for_six_hours(self, mock_empty_search):
        rec = RecordingCacheBackend()
        fastapi_app.dependency_overrides[get_cache] = lambda: rec
        client.get("/search?query=dune&language=en")
        assert mock_empty_search.called
        [(_, ttl)] = self._search_calls(rec)
        assert ttl == 6 * 60 * 60

    def test_in_the_order_of_trending_the_answer_is_kept_for_ten_minutes(self, mock_empty_search):
        rec = RecordingCacheBackend()
        fastapi_app.dependency_overrides[get_cache] = lambda: rec
        client.get("/search?query=dune&sort=trending")
        [(_, ttl)] = self._search_calls(rec)
        assert ttl == 10 * 60

    @pytest.mark.parametrize("sort", ["readinglog,editions", "rating", "trending"])
    def test_public_domain_books_alone_are_kept_for_five_hours(self, mock_empty_search, sort):
        # A reader's Classic shelf: Standard Ebooks' books in an interest, in
        # the mode that asks Open Library for ebook_access:public.
        rec = RecordingCacheBackend()
        fastapi_app.dependency_overrides[get_cache] = lambda: rec
        client.get("/search?" + urlencode({
            "sort": sort, "interest": "fantasy", "mode": "open_access",
            "query": 'publisher:"Standard Ebooks" ebook_access:public',
        }))
        [(_, ttl)] = self._search_calls(rec)
        assert ttl == 5 * 60 * 60

    def test_a_query_with_ebook_access_public_is_in_any_mode(self, mock_empty_search):
        # The query keeps its clause under Everything: public domain books
        # alone, as the reader's Classic shelves ask for them.
        rec = RecordingCacheBackend()
        fastapi_app.dependency_overrides[get_cache] = lambda: rec
        client.get("/search?" + urlencode({
            "sort": "trending", "interest": "fantasy", "query": 'publisher:"Standard Ebooks" ebook_access:public',
        }))
        [(_, ttl)] = self._search_calls(rec)
        assert ttl == 5 * 60 * 60

    def test_a_query_with_another_ebook_access_clause_is_not(self, mock_empty_search):
        rec = RecordingCacheBackend()
        fastapi_app.dependency_overrides[get_cache] = lambda: rec
        client.get("/search?" + urlencode({"sort": "trending", "query": "cats ebook_access:[borrowable TO *]"}))
        [(_, ttl)] = self._search_calls(rec)
        assert ttl == 10 * 60

    def test_a_list_of_modes_with_open_access_is_not(self, mock_empty_search):
        rec = RecordingCacheBackend()
        fastapi_app.dependency_overrides[get_cache] = lambda: rec
        client.get("/search?query=dune&sort=trending&mode=open_access,ebooks")
        [(_, ttl)] = self._search_calls(rec)
        assert ttl == 10 * 60

    def test_a_hit_skips_the_provider(self, mock_empty_search):
        kept = _kept_answer(_make_search_response(records=[_make_record(title="Kept")], total=1))
        fastapi_app.dependency_overrides[get_cache] = lambda: HitCacheBackend(kept)
        resp = client.get("/search?query=dune")
        assert resp.status_code == 200
        assert [p["metadata"]["title"] for p in resp.json()["publications"]] == ["Kept"]
        assert not mock_empty_search.called

    @pytest.mark.parametrize("other", [
        "query=dune&page=2", "query=dune&limit=40", "query=dune&language=fr",
        "query=dune&mode=ebooks", "query=dune&media_type=audiobook",
        "query=dune&access=print_disabled", "query=dune&sort=new", "query=dune&title=Dune",
        "query=dun",
    ])
    def test_every_parameter_is_in_the_key(self, other, mock_empty_search):
        rec = RecordingCacheBackend()
        fastapi_app.dependency_overrides[get_cache] = lambda: rec
        client.get("/search?query=dune")
        client.get(f"/search?{other}")
        [(first, _), (second, _)] = self._search_calls(rec)
        assert first != second

    def test_a_page_that_counts_results_and_lists_none_is_not_kept(self, mock_empty_search):
        rec = ValidatorCacheBackend()
        fastapi_app.dependency_overrides[get_cache] = lambda: rec
        client.get("/search?query=dune")
        [is_valid] = [v for k, v in rec.validators.items() if k.startswith("opds:search_answer:")]
        assert not is_valid({"response": {"total": 12, "records": []}})
        assert is_valid({"response": {"total": 12, "records": [{}]}})
        assert is_valid({"response": {"total": 0, "records": []}})


def _kept_answer(response, at=1.0, **extra) -> dict:
    """A search's answer as the cache keeps it (``_kept_search``)."""
    from pyopds2_openlibrary import search_response_data
    return {"at": at, "response": search_response_data(response), "extra": extra}


def _lent_record(work="OL1W", item="one", status="borrow_available"):
    """A work whose one edition the Archive lends as *item*."""
    from pyopds2_openlibrary import OpenLibraryDataRecord
    return OpenLibraryDataRecord.model_validate({
        "key": f"/works/{work}", "title": work, "author_name": ["Test Author"], "author_key": ["OL1A"],
        "ebook_access": "borrowable",
        "editions": {"numFound": 1, "docs": [{
            "key": f"/books/{work[:-1]}M", "title": work, "ia": [item], "ebook_access": "borrowable",
            "availability": {"status": status},
            "providers": [{"provider_name": "ia", "url": f"https://archive.org/details/{item}",
                           "format": "web", "access": "borrow"}],
        }]},
    })


def _loan_states_shown(data: dict) -> list[str]:
    """The loan state on each card of a feed, in the feed's order."""
    return [
        link["properties"]["edition"]["offer"]["availability"]["state"]
        for publication in data["publications"] for link in publication["links"]
        if (link.get("properties") or {}).get("edition", {}).get("offer", {}).get("availability")
    ]


class KeepingCacheBackend(NullCacheBackend):
    """A dict that keeps what it is given, as memcached does without the clock."""

    def __init__(self):
        self.store: dict[str, dict] = {}

    def get(self, key):
        return self.store.get(key)

    def set(self, key, value, ttl):
        self.store[key] = value

    def get_many(self, keys):
        return {k: self.store[k] for k in keys if k in self.store}

    def set_many(self, values, ttl):
        self.store.update(values)

    async def cached(self, key, ttl, fetch, is_valid=None):
        if key not in self.store:
            self.store[key] = await fetch()
        return self.store[key]

    async def cached_swr(self, key, fresh_ttl, stale_ttl, fetch, is_valid=None):
        return await self.cached(key, fresh_ttl, fetch)

    def loans(self) -> dict:
        return {k.removeprefix("opds:loan:"): v["s"] for k, v in self.store.items() if k.startswith("opds:loan:")}

    def forget_loans(self) -> None:
        for key in [k for k in self.store if k.startswith("opds:loan:")]:
            del self.store[key]


LOAN_STATES_PATCH_TARGET = "app.loans.loan_states"


class TestLoansOfAKeptAnswer:
    """A feed is rendered from the kept answer with the loan states of now."""

    @pytest.fixture
    def keeping(self):
        cache = KeepingCacheBackend()
        fastapi_app.dependency_overrides[get_cache] = lambda: cache
        return cache

    def _search_once(self, *records):
        return patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=list(records), total=len(records)))

    def test_a_search_just_made_says_the_states_itself(self, keeping):
        with self._search_once(_lent_record(item="one", status="borrow_unavailable")), \
             patch(LOAN_STATES_PATCH_TARGET) as asked:
            data = client.get("/search?query=dune").json()
        assert _loan_states_shown(data) == ["unavailable"]
        assert not asked.called
        assert keeping.loans() == {"one": "borrow_unavailable"}

    def test_a_kept_answer_is_served_with_the_states_of_now(self, keeping):
        with self._search_once(_lent_record(item="one", status="borrow_available")) as search:
            client.get("/search?query=dune")
            keeping.forget_loans()  # ninety seconds on
            with patch(LOAN_STATES_PATCH_TARGET, return_value={"one": "borrow_unavailable"}) as asked:
                data = client.get("/search?query=dune").json()
        assert search.call_count == 1
        assert asked.call_args.args == (["one"],)
        assert _loan_states_shown(data) == ["unavailable"]

    def test_a_state_no_older_than_its_lifetime_is_not_asked_again(self, keeping):
        with self._search_once(_lent_record(item="one")), patch(LOAN_STATES_PATCH_TARGET) as asked:
            client.get("/search?query=dune")
            data = client.get("/search?query=dune").json()
        assert not asked.called
        assert _loan_states_shown(data) == ["available"]

    def test_one_item_on_two_feeds_is_asked_for_once(self, keeping):
        with self._search_once(_lent_record(item="one")):
            client.get("/search?query=dune")
            client.get("/search?query=arrakis")
            keeping.forget_loans()
            with patch(LOAN_STATES_PATCH_TARGET, return_value={"one": "borrow_available"}) as asked:
                client.get("/search?query=dune")
                client.get("/search?query=arrakis")
        assert asked.call_count == 1

    def test_an_item_open_library_does_not_answer_is_not_asked_again(self, keeping):
        with self._search_once(_lent_record(item="one")):
            client.get("/search?query=dune")
            keeping.forget_loans()
            with patch(LOAN_STATES_PATCH_TARGET, return_value={}) as asked:
                data = client.get("/search?query=dune").json()
                client.get("/search?query=dune")
        assert asked.call_count == 1
        assert _loan_states_shown(data) == []  # no known state: the loan is listed, not said to be out
        assert keeping.loans() == {"one": None}

    def test_a_failed_call_serves_the_feed_with_no_known_state(self, keeping):
        with self._search_once(_lent_record(item="one")):
            client.get("/search?query=dune")
            keeping.forget_loans()
            with patch(LOAN_STATES_PATCH_TARGET, side_effect=RuntimeError("down")):
                resp = client.get("/search?query=dune")
        assert resp.status_code == 200
        assert _loan_states_shown(resp.json()) == []

    def test_under_a_mode_a_book_that_went_out_moves_behind_the_ones_to_have(self, keeping):
        response = _make_search_response(records=[_lent_record("OL1W", "one"), _lent_record("OL2W", "two")], total=2)
        response.available_first = True
        for position, record in enumerate(response.records):
            record.request_position = position
        with patch(SEARCH_PATCH_TARGET, return_value=response):
            client.get("/search?query=dune&mode=ebooks")
            keeping.forget_loans()
            with patch(LOAN_STATES_PATCH_TARGET, return_value={"one": "borrow_unavailable", "two": "borrow_available"}):
                data = client.get("/search?query=dune&mode=ebooks").json()
        assert [p["metadata"]["title"] for p in data["publications"]] == ["OL2W", "OL1W"]

    def test_a_feed_is_rendered_once_for_one_answer_and_one_set_of_states(self, keeping):
        def rendered():
            return [k for k in keeping.store if k.startswith("opds:search_feed:")]

        with self._search_once(_lent_record(item="one")):
            first = client.get("/search?query=dune").json()
            assert len(rendered()) == 1
            with patch.object(opds_module.Catalog, "create", side_effect=AssertionError("rendered again")):
                assert client.get("/search?query=dune").json() == first
            keeping.forget_loans()
            with patch(LOAN_STATES_PATCH_TARGET, return_value={"one": "borrow_unavailable"}):
                client.get("/search?query=dune")
        assert len(rendered()) == 2

    def test_an_answer_fetched_again_is_rendered_again(self, keeping):
        with self._search_once(_lent_record(item="one")):
            client.get("/search?query=dune")
        [answer] = [k for k in keeping.store if k.startswith("opds:search_answer:")]
        fresh = _make_search_response(records=[_make_record(title="Newer")], total=1)
        keeping.store[answer] = _kept_answer(fresh, at=keeping.store[answer]["at"] + 1)
        with patch(LOAN_STATES_PATCH_TARGET, return_value={}):
            data = client.get("/search?query=dune").json()
        assert [p["metadata"]["title"] for p in data["publications"]] == ["Newer"]

    def test_an_authors_books_take_the_states_of_now_too(self, keeping):
        with patch(FETCH_AUTHOR_INFO_PATCH_TARGET, return_value=_author_info("An Author", "A bio")), \
             self._search_once(_lent_record(item="one")) as search:
            client.get("/authors/OL1234A/books")
            keeping.forget_loans()
            with patch(LOAN_STATES_PATCH_TARGET, return_value={"one": "borrow_unavailable"}) as asked:
                data = client.get("/authors/OL1234A/books").json()
        assert search.call_count == 1
        assert asked.call_count == 1
        assert _loan_states_shown(data) == ["unavailable"]
        assert "An Author" in data["metadata"]["title"]  # the author's record is kept with the answer


class WarmingCacheBackend(KeepingCacheBackend):
    """Keeps what a warm fetches, as memcached does, and records its keys."""

    def __init__(self):
        super().__init__()
        self.refreshed: list[str] = []

    async def refresh_swr(self, key, fresh_ttl, stale_ttl, fetch, is_valid=None):
        self.refreshed.append(key)
        self.store[key] = await fetch()


class TestNextPageWarm:
    """When a page of a search is served, the page after it is fetched in the
    background if the cache does not have it."""

    BASE = "http://testserver"

    @pytest.fixture(autouse=True)
    def _on(self, monkeypatch):
        monkeypatch.setattr(opds_module, "NEXT_PAGE_WARM", True)
        monkeypatch.setattr(opds_module, "_next_page_task", None)

    @pytest.fixture
    def warming(self):
        cache = WarmingCacheBackend()
        fastapi_app.dependency_overrides[get_cache] = lambda: cache
        return cache

    def _serve(self, href, **search):
        """*href* served with the search patched with *search*, the warm held back."""
        with patch.object(opds_module, "_warm_next_page"), patch(SEARCH_PATCH_TARGET, **search):
            return client.get(href).json()

    def _page_one(self, total=60):
        response = _make_search_response(records=[_lent_record(item="one")], total=total)
        return self._serve("/search?query=dune&sort=trending", return_value=response)

    def _warm(self, cache, feed):
        import asyncio

        async def run():
            opds_module._warm_next_page(cache, self.BASE, feed)
            if opds_module._next_page_task is not None:
                await opds_module._next_page_task

        asyncio.run(run())

    def test_a_served_page_hands_its_feed_to_the_warm(self, warming):
        with patch.object(opds_module, "_warm_next_page") as warm, \
             patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[_lent_record()], total=60)):
            data = client.get("/search?query=dune").json()
        [(cache, base, feed)] = [c.args for c in warm.call_args_list]
        assert (cache, base) == (warming, self.BASE)
        assert opds_module._next_href(feed) == opds_module._next_href(data)
        assert "page=2" in opds_module._next_href(feed)

    def test_a_cold_next_page_is_fetched_once_and_served_without_a_call(self, warming):
        feed = self._page_one()
        page_two = _make_search_response(records=[_lent_record("OL2W", "two", "borrow_unavailable")], total=60)
        with patch(SEARCH_PATCH_TARGET, return_value=page_two) as search:
            self._warm(warming, feed)
        assert search.call_count == 1
        assert len(warming.refreshed) == 1
        # Its request finds it under the same key, with the loan states the
        # search gave: no search, no availability call.
        with patch(LOAN_STATES_PATCH_TARGET) as asked:
            data = self._serve(opds_module._next_href(feed), side_effect=AssertionError("searched"))
        assert not asked.called
        assert [p["metadata"]["title"] for p in data["publications"]] == ["OL2W"]
        assert _loan_states_shown(data) == ["unavailable"]

    def test_a_next_page_in_the_cache_is_not_fetched(self, warming):
        feed = self._page_one()
        with patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[_lent_record()], total=60)) as search:
            self._warm(warming, feed)
            self._warm(warming, feed)
        assert search.call_count == 1
        assert len(warming.refreshed) == 1

    def test_a_warm_asked_for_while_one_runs_is_skipped(self, warming):
        import asyncio
        feed = self._page_one()

        async def run():
            release = asyncio.Event()

            async def slow(key, *args, **kwargs):
                warming.refreshed.append(key)
                await release.wait()

            warming.refresh_swr = slow
            opds_module._warm_next_page(warming, self.BASE, feed)
            first = opds_module._next_page_task
            await asyncio.sleep(0)
            opds_module._warm_next_page(warming, self.BASE, feed)
            assert opds_module._next_page_task is first
            release.set()
            await first

        asyncio.run(run())
        assert len(warming.refreshed) == 1

    def test_the_last_page_starts_no_warm(self, warming):
        self._warm(warming, self._page_one(total=1))
        assert opds_module._next_page_task is None
        assert warming.refreshed == []

    def test_off_where_nothing_is_kept(self, warming, monkeypatch):
        feed = self._page_one()
        monkeypatch.setattr(opds_module, "NEXT_PAGE_WARM", False)
        self._warm(warming, feed)
        assert warming.refreshed == []

    def test_a_failed_warm_is_only_logged(self, warming):
        feed = self._page_one()

        async def failing(*args, **kwargs):
            raise RuntimeError("upstream down")

        warming.refresh_swr = failing
        self._warm(warming, feed)  # does not raise
        assert opds_module._next_page_task.exception() is None
        warming.get = MagicMock(side_effect=RuntimeError("memcached down"))
        opds_module._next_page_task = None
        self._warm(warming, feed)  # does not raise
        assert opds_module._next_page_task is None

    @pytest.mark.parametrize("href", [
        "http://elsewhere/search?query=dune&page=2",
        "http://testserver/books?query=dune&page=2",
        "http://testserver/search?category=fantasy&page=2",
        "http://testserver/search?work=OL1W&page=2",
        "http://testserver/search?query=dune&page=x",
        "http://testserver/search?query=dune&limit=500&page=2",
    ])
    def test_a_page_that_is_not_a_plain_search_here_is_not_warmed(self, href):
        assert opds_module._next_page_job(self.BASE, href) is None


class TestLoanTable:
    """app/loans.py: what is asked of Open Library, and how seldom."""

    def _run(self, coroutine):
        import asyncio
        return asyncio.run(coroutine)

    def test_the_shelves_of_one_launch_ask_in_one_call(self):
        import asyncio
        from app import loans
        cache = KeepingCacheBackend()

        async def launch():
            return await asyncio.gather(
                loans.states(cache, ["one", "two"]),
                loans.states(cache, ["two", "three"]),
            )

        with patch(LOAN_STATES_PATCH_TARGET, return_value={"one": "borrow_available", "two": "borrow_unavailable"}) as asked:
            first, second = self._run(launch())
        assert asked.call_count == 1
        assert asked.call_args.args == (["one", "two", "three"],)
        assert first == {"one": "borrow_available", "two": "borrow_unavailable"}
        assert second == {"two": "borrow_unavailable", "three": None}

    def test_what_arrives_during_a_call_waits_for_the_next_one(self):
        import asyncio, threading
        from app import loans
        cache = KeepingCacheBackend()
        release = threading.Event()
        calls: list[list[str]] = []

        def slow(items):
            calls.append(list(items))
            if len(calls) == 1:
                release.wait(2)
            return {item: "borrow_available" for item in items}

        async def launch():
            first = asyncio.create_task(loans.states(cache, ["one"]))
            await asyncio.sleep(loans.POOL_SECONDS * 3)   # the first call is out
            later = [asyncio.create_task(loans.states(cache, [item])) for item in ("two", "three")]
            await asyncio.sleep(loans.POOL_SECONDS * 3)
            release.set()
            return await asyncio.gather(first, *later)

        with patch(LOAN_STATES_PATCH_TARGET, side_effect=slow):
            self._run(launch())
        assert calls == [["one"], ["two", "three"]]

    def test_an_item_that_is_no_archive_identifier_is_not_asked(self):
        from app import loans
        cache = KeepingCacheBackend()
        with patch(LOAN_STATES_PATCH_TARGET) as asked:
            assert self._run(loans.states(cache, ["has space"])) == {"has space": None}
        assert not asked.called

    def test_a_state_is_kept_for_ninety_seconds(self):
        from app import cache as cache_module
        assert cache_module.TTL_LOAN_SECONDS == 90

    def test_the_fingerprint_is_of_the_states_not_their_order(self):
        from app import loans
        assert loans.fingerprint({"a": "x", "b": None}) == loans.fingerprint({"b": None, "a": "x"})
        assert loans.fingerprint({"a": "x"}) != loans.fingerprint({"a": "y"})


class TestHomeCacheDevMode:
    def test_cache_miss_triggers_provider_and_stores(self, mock_empty_search):
        """On cache MISS, provider is called and result is passed through cached()."""
        rec = RecordingCacheBackend()
        fastapi_app.dependency_overrides[get_cache] = lambda: rec
        client.get("/")
        assert mock_empty_search.called
        assert any(k.startswith("opds:home:") for k, _ in rec.cached_calls)

    def test_cache_hit_skips_provider(self, mock_empty_search):
        """On cache HIT, provider is not called — cached dict returned directly."""
        fake = {"metadata": {"title": "Cached"}, "links": [], "groups": [], "navigation": []}
        fastapi_app.dependency_overrides[get_cache] = lambda: HitCacheBackend(fake)
        resp = client.get("/")
        assert resp.status_code == 200
        assert not mock_empty_search.called

    def test_default_params_use_longer_ttl(self, mock_empty_search):
        """Default homepage params (no filters) use TTL_HOME_DEFAULT."""
        from app import cache as cache_module
        rec = RecordingCacheBackend()
        fastapi_app.dependency_overrides[get_cache] = lambda: rec
        client.get("/")
        home_calls = [(k, t) for k, t in rec.cached_calls if k.startswith("opds:home:")]
        assert home_calls
        ttl = home_calls[0][1]
        expected = cache_module.TTL_HOME_DEFAULT_SECONDS
        assert abs(ttl - expected) <= expected * 0.10 + 1

    def test_non_default_params_use_shorter_ttl(self, mock_empty_search):
        """Non-default homepage params use TTL_HOME_NONDEFAULT."""
        from app import cache as cache_module
        rec = RecordingCacheBackend()
        fastapi_app.dependency_overrides[get_cache] = lambda: rec
        client.get("/?language=fr")
        home_calls = [(k, t) for k, t in rec.cached_calls if k.startswith("opds:home:")]
        assert home_calls
        ttl = home_calls[0][1]
        expected = cache_module.TTL_HOME_NONDEFAULT_SECONDS
        assert abs(ttl - expected) <= expected * 0.10 + 1


# ---------------------------------------------------------------------------
# strip_markdown
# ---------------------------------------------------------------------------

class TestStripMarkdown:
    """Tests for pyopds2_openlibrary.strip_markdown (markdown-it-py based)."""

    def test_plain_text_unchanged(self):
        from pyopds2_openlibrary import strip_markdown
        assert strip_markdown("Hello world") == "Hello world"

    def test_strips_bold(self):
        from pyopds2_openlibrary import strip_markdown
        assert strip_markdown("**bold text**") == "bold text"

    def test_strips_italic(self):
        from pyopds2_openlibrary import strip_markdown
        assert strip_markdown("*italic text*") == "italic text"

    def test_strips_heading(self):
        from pyopds2_openlibrary import strip_markdown
        result = strip_markdown("## Chapter One\nBody text")
        assert "##" not in result
        assert "Chapter One" in result
        assert "Body text" in result

    def test_strips_link(self):
        from pyopds2_openlibrary import strip_markdown
        assert strip_markdown("[click here](http://example.com)") == "click here"

    def test_strips_link_with_nested_brackets(self):
        from pyopds2_openlibrary import strip_markdown
        result = strip_markdown("[Prey [1/2]](http://example.com)")
        assert "Prey" in result
        assert "http://example.com" not in result

    def test_strips_html_tags(self):
        from pyopds2_openlibrary import strip_markdown
        assert strip_markdown("<p>hello</p>") == "hello"

    def test_strips_inline_html(self):
        from pyopds2_openlibrary import strip_markdown
        result = strip_markdown("Some <b>bold</b> and <i>italic</i> text")
        assert "<b>" not in result
        assert "<i>" not in result
        assert "bold" in result

    def test_normalises_crlf(self):
        from pyopds2_openlibrary import strip_markdown
        result = strip_markdown("line1\r\nline2")
        assert "\r" not in result
        assert "line1" in result
        assert "line2" in result

    def test_collapses_excessive_blank_lines(self):
        from pyopds2_openlibrary import strip_markdown
        result = strip_markdown("a\n\n\n\n\nb")
        assert "\n\n\n" not in result
        assert "a" in result
        assert "b" in result

    def test_strips_horizontal_rule(self):
        from pyopds2_openlibrary import strip_markdown
        result = strip_markdown("above\n\n---\n\nbelow")
        assert "---" not in result
        assert "above" in result
        assert "below" in result

    def test_empty_string(self):
        from pyopds2_openlibrary import strip_markdown
        assert strip_markdown("") == ""

    def test_mixed_markdown(self):
        from pyopds2_openlibrary import strip_markdown
        text = "# Title\n\n**Bold** and [a link](http://x.com).\n\n---\n\n*End*"
        result = strip_markdown(text)
        assert "#" not in result
        assert "**" not in result
        assert "*" not in result
        assert "---" not in result
        assert "http://x.com" not in result
        assert "Title" in result
        assert "Bold" in result
        assert "a link" in result
        assert "End" in result


# ---------------------------------------------------------------------------
# GET /authors/{olid}
# ---------------------------------------------------------------------------

class TestOpdsAuthors:
    def test_happy_path_returns_200(self):
        record = _make_record(title="The Good Lord Bird")
        with patch(FETCH_AUTHOR_INFO_PATCH_TARGET, return_value=_author_info("James McBride", "An American author.")), \
             patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[record], total=1)):
            resp = client.get("/authors/OL1234A")
        assert resp.status_code == 200

    def test_content_type(self):
        record = _make_record()
        with patch(FETCH_AUTHOR_INFO_PATCH_TARGET, return_value=_author_info("Author Name", None)), \
             patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[record], total=1)):
            resp = client.get("/authors/OL1234A")
        assert "application/opds+json" in resp.headers["content-type"]

    def test_metadata_title_is_author_name(self):
        record = _make_record()
        with patch(FETCH_AUTHOR_INFO_PATCH_TARGET, return_value=_author_info("James McBride", None)), \
             patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[record], total=1)):
            data = client.get("/authors/OL1234A").json()
        assert data["metadata"]["title"] == "James McBride"

    def test_subtitle_is_the_tables_one_liner_and_description_the_bio(self):
        record = _make_record()
        bio = "Albert Camus was a French Algerian author, philosopher, and journalist who ..."
        with patch(FETCH_AUTHOR_INFO_PATCH_TARGET, return_value=_author_info("Albert Camus", bio)), \
             patch(AUTHOR_DESCRIPTION_PATCH_TARGET, return_value="French philosopher, author, and journalist (1913–1960)") as lookup, \
             patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[record], total=1)):
            data = client.get("/authors/OL1234A").json()
        assert data["metadata"]["subtitle"] == "French philosopher, author, and journalist (1913–1960)"
        assert data["metadata"]["description"] == bio
        assert lookup.call_args.args == ("OL1234A",)

    def test_the_subtitle_links_its_source_the_wikidata_item(self):
        record = _make_record()
        with patch(FETCH_AUTHOR_INFO_PATCH_TARGET, return_value=_author_info("Albert Camus", None)), \
             patch(AUTHOR_DESCRIPTION_PATCH_TARGET, return_value="French philosopher"), \
             patch(AUTHOR_ITEM_PATCH_TARGET, return_value="Q34670"), \
             patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[record], total=1)):
            data = client.get("/authors/OL1234A").json()
        source = [l for l in data["links"] if l.get("rel") == "describedby"]
        assert source == [{
            "rel": "describedby",
            "href": "https://www.wikidata.org/wiki/Q34670",
            "type": "text/html",
            "title": "Wikidata",
        }]

    def test_no_subtitle_means_no_source_link(self):
        record = _make_record()
        with patch(FETCH_AUTHOR_INFO_PATCH_TARGET, return_value=_author_info("James McBride", None)), \
             patch(AUTHOR_DESCRIPTION_PATCH_TARGET, return_value=None), \
             patch(AUTHOR_ITEM_PATCH_TARGET, return_value="Q1"), \
             patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[record], total=1)):
            data = client.get("/authors/OL1234A").json()
        assert not [l for l in data["links"] if l.get("rel") == "describedby"]

    def test_no_table_entry_means_no_subtitle_but_the_bio_stays(self):
        record = _make_record()
        with patch(FETCH_AUTHOR_INFO_PATCH_TARGET, return_value=_author_info("James McBride", "An American author.")), \
             patch(AUTHOR_DESCRIPTION_PATCH_TARGET, return_value=None), \
             patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[record], total=1)):
            data = client.get("/authors/OL1234A").json()
        assert "subtitle" not in data["metadata"]
        assert data["metadata"]["description"] == "An American author."

    def test_no_bio_means_no_description_but_the_subtitle_stays(self):
        record = _make_record()
        with patch(FETCH_AUTHOR_INFO_PATCH_TARGET, return_value=_author_info("James McBride", None)), \
             patch(AUTHOR_DESCRIPTION_PATCH_TARGET, return_value="American writer"), \
             patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[record], total=1)):
            data = client.get("/authors/OL1234A").json()
        assert data["metadata"]["subtitle"] == "American writer"
        assert "description" not in data["metadata"]

    def test_the_subtitle_comes_from_the_shipped_table(self):
        # Ursula K. Le Guin is in app/data/author_descriptions.tsv.gz; no
        # network call is involved, so no patching of a lookup either.
        record = _make_record()
        with patch(FETCH_AUTHOR_INFO_PATCH_TARGET, return_value=_author_info("Ursula K. Le Guin", "Bio")), \
             patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[record], total=1)):
            data = client.get("/authors/OL31353A").json()
        assert data["metadata"]["subtitle"] == "American fantasy and science fiction author (1929–2018)"
        assert data["metadata"]["description"] == "Bio"

    def test_publications_present(self):
        record = _make_record(title="The Color of Water")
        with patch(FETCH_AUTHOR_INFO_PATCH_TARGET, return_value=_author_info("James McBride", None)), \
             patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[record], total=1)):
            data = client.get("/authors/OL1234A/books").json()
        assert len(data.get("publications", [])) == 1
        assert data["publications"][0]["metadata"]["title"] == "The Color of Water"

    def test_bio_fetch_failure_still_returns_200(self):
        record = _make_record()
        with patch(FETCH_AUTHOR_INFO_PATCH_TARGET, return_value=_author_info(None, None)), \
             patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[record], total=1)):
            resp = client.get("/authors/OL1234A")
        assert resp.status_code == 200

    def test_bio_failure_uses_olid_as_title(self):
        record = _make_record()
        with patch(FETCH_AUTHOR_INFO_PATCH_TARGET, return_value=_author_info(None, None)), \
             patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[record], total=1)):
            data = client.get("/authors/OL1234A").json()
        assert data["metadata"]["title"] == "OL1234A"

    def test_no_books_and_no_bio_returns_404(self):
        with patch(FETCH_AUTHOR_INFO_PATCH_TARGET, return_value=_author_info(None, None)), \
             patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[], total=0)):
            resp = client.get("/authors/OL9999A")
        assert resp.status_code == 404

    def test_invalid_olid_returns_422(self):
        resp = client.get("/authors/notanolid")
        assert resp.status_code == 422

    def test_invalid_olid_wrong_suffix_returns_422(self):
        resp = client.get("/authors/OL1234M")
        assert resp.status_code == 422

    def test_self_link_present(self):
        record = _make_record()
        with patch(FETCH_AUTHOR_INFO_PATCH_TARGET, return_value=_author_info("Author", None)), \
             patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[record], total=1)):
            data = client.get("/authors/OL1234A/books").json()
        rels = {l["rel"] for l in data.get("links", [])}
        assert "self" in rels

    def test_first_link_present(self):
        record = _make_record()
        with patch(FETCH_AUTHOR_INFO_PATCH_TARGET, return_value=_author_info("Author", None)), \
             patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[record], total=1)):
            data = client.get("/authors/OL1234A/books").json()
        rels = {l["rel"] for l in data.get("links", [])}
        assert "first" in rels

    def test_next_link_when_more_results(self):
        record = _make_record()
        with patch(FETCH_AUTHOR_INFO_PATCH_TARGET, return_value=_author_info("Author", None)), \
             patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[record], total=50)):
            data = client.get("/authors/OL1234A/books?limit=25").json()
        rels = {l["rel"] for l in data.get("links", [])}
        assert "next" in rels

    def test_no_next_link_on_last_page(self):
        record = _make_record()
        with patch(FETCH_AUTHOR_INFO_PATCH_TARGET, return_value=_author_info("Author", None)), \
             patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[record], total=1)):
            data = client.get("/authors/OL1234A/books").json()
        rels = {l["rel"] for l in data.get("links", [])}
        assert "next" not in rels

    def test_previous_link_on_page2(self):
        record = _make_record()
        with patch(FETCH_AUTHOR_INFO_PATCH_TARGET, return_value=_author_info("Author", None)), \
             patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[record], total=50)):
            data = client.get("/authors/OL1234A/books?page=2&limit=25").json()
        rels = {l["rel"] for l in data.get("links", [])}
        assert "previous" in rels

    def test_no_previous_link_on_page1(self):
        record = _make_record()
        with patch(FETCH_AUTHOR_INFO_PATCH_TARGET, return_value=_author_info("Author", None)), \
             patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[record], total=1)):
            data = client.get("/authors/OL1234A/books").json()
        rels = {l["rel"] for l in data.get("links", [])}
        assert "previous" not in rels

    def test_author_facets_present(self):
        record = _make_record()
        with patch(FETCH_AUTHOR_INFO_PATCH_TARGET, return_value=_author_info("Author", None)), \
             patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[record], total=1)):
            data = client.get("/authors/OL1234A/books").json()
        facet_titles = {f["metadata"]["title"] for f in data.get("facets", [])}
        assert facet_titles == {"Access", "Language", "Format", "Accessibility"}

    def test_author_availability_facet_no_buyable(self):
        record = _make_record()
        with patch(FETCH_AUTHOR_INFO_PATCH_TARGET, return_value=_author_info("Author", None)), \
             patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[record], total=1)):
            data = client.get("/authors/OL1234A/books").json()
        avail = _group(data["facets"], REL_AVAILABILITY)
        titles = {l["title"] for l in avail["links"]}
        assert "Buy" not in titles

    def test_author_active_mode_marked_with_self_rel(self):
        record = _make_record()
        with patch(FETCH_AUTHOR_INFO_PATCH_TARGET, return_value=_author_info("Author", None)), \
             patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[record], total=1)):
            data = client.get("/authors/OL1234A/books?mode=ebooks").json()
        avail = _group(data["facets"], REL_AVAILABILITY)
        ebooks_link = next(l for l in avail["links"] if l["title"] == "Borrow")
        assert has_rel(ebooks_link, "self")

    def test_author_media_type_filter_forwarded(self):
        record = _make_record()
        with patch(FETCH_AUTHOR_INFO_PATCH_TARGET, return_value=_author_info("Author", None)), \
             patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[record], total=1)) as mock_s:
            client.get("/authors/OL1234A/books?media_type=audiobook")
        _, kwargs = mock_s.call_args
        assert kwargs.get("media_type") == "audiobook"

    def test_author_facet_links_preserve_filters(self):
        record = _make_record()
        with patch(FETCH_AUTHOR_INFO_PATCH_TARGET, return_value=_author_info("Author", None)), \
             patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[record], total=1)):
            data = client.get("/authors/OL1234A/books?mode=ebooks&media_type=ebook").json()
        # Language facet links should carry current mode and media_type
        lang = next(f for f in data["facets"] if f["metadata"]["title"] == "Language")
        en_link = next(l for l in lang["links"] if l["title"] == "English")
        assert "mode=ebooks" in en_link["href"]
        assert "media_type=ebook" in en_link["href"]


    def test_books_feed_facet_links_point_at_the_books_feed(self):
        record = _make_record()
        with patch(FETCH_AUTHOR_INFO_PATCH_TARGET, return_value=_author_info("Author", None)), \
             patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[record], total=1)):
            data = client.get("/authors/OL1234A/books?mode=ebooks").json()
        hrefs = [l["href"] for f in data["facets"] for l in f["links"]]
        assert hrefs and all(h.startswith("http://testserver/authors/OL1234A/books") for h in hrefs)

    def test_custom_title_titles_the_books_feed(self):
        record = _make_record()
        with patch(FETCH_AUTHOR_INFO_PATCH_TARGET, return_value=_author_info("Author", None)), \
             patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[record], total=50)):
            plain = client.get("/authors/OL1234A/books").json()
            data = client.get("/authors/OL1234A/books", params={"custom_title": "More by Author"}).json()
        assert plain["metadata"]["title"] == "All Author's books"
        assert data["metadata"]["title"] == "More by Author"

    def test_custom_title_rides_the_feeds_own_links_and_not_up(self):
        record = _make_record()
        with patch(FETCH_AUTHOR_INFO_PATCH_TARGET, return_value=_author_info("Author", None)), \
             patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[record], total=50)):
            data = client.get("/authors/OL1234A/books", params={"custom_title": "More by Author", "mode": "ebooks"}).json()
        links = {l["rel"]: l["href"] for l in data["links"] if isinstance(l["rel"], str)}
        for rel in ("self", "first", "next"):
            assert "custom_title=More+by+Author" in links[rel], rel
            assert "mode=ebooks" in links[rel], rel
        assert "custom_title" not in links["up"]
        hrefs = [l["href"] for f in data["facets"] for l in f["links"]]
        assert hrefs and all(h.count("custom_title=More+by+Author") == 1 for h in hrefs)

    def test_no_books_and_no_bio_returns_404_on_the_books_feed_too(self):
        with patch(FETCH_AUTHOR_INFO_PATCH_TARGET, return_value=_author_info(None, None)), \
             patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[], total=0)):
            assert client.get("/authors/OL9999A/books").status_code == 404


# ---------------------------------------------------------------------------
# Health check
# ---------------------------------------------------------------------------

class TestHealth:
    def test_health_returns_200(self):
        resp = client.get("/health")
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}


# ---------------------------------------------------------------------------
# AuthorNotFound exception
# ---------------------------------------------------------------------------

class TestCacheHeaders:
    """Each feed has an ETag and the Cache-Control of its route, and a
    request with the ETag in If-None-Match gets a 304 with no body."""

    def _author(self, path, headers=None):
        with patch(FETCH_AUTHOR_INFO_PATCH_TARGET, return_value=_author_info("Mary Shelley", "Bio")), \
             patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[_make_record()], total=1)):
            return client.get(path, headers=headers or {})

    def _work(self, path):
        with patch(TestOpdsWorks.WORK_PATCH_TARGET, return_value=TestOpdsWorks._work_publication()):
            return client.get(path)

    @pytest.mark.parametrize("path,cache_control", [
        ("/", opds_module.CACHE_HOME),
        ("/search?query=dune", opds_module.CACHE_SEARCH),
        ("/authors/books?author=OL1A", opds_module.CACHE_SEARCH),
        ("/books/OL1M", opds_module.CACHE_WORK),
    ])
    def test_each_search_route_names_its_policy(self, mock_single_record, path, cache_control):
        resp = client.get(path)
        assert resp.status_code == 200
        assert resp.headers["cache-control"] == cache_control
        assert resp.headers["etag"].startswith('W/"')

    @pytest.mark.parametrize("path", ["/authors/OL25342A", "/authors/OL25342A/books"])
    def test_the_author_routes_name_the_author_policy(self, path):
        resp = self._author(path)
        assert resp.status_code == 200
        assert resp.headers["cache-control"] == opds_module.CACHE_AUTHOR

    @pytest.mark.parametrize("path", ["/works/OL60149W", "/search?work=OL60149W"])
    def test_a_work_is_never_fresh(self, path):
        """A loan or a return changes it: the cache asks again each time."""
        resp = self._work(path)
        assert resp.status_code == 200
        assert resp.headers["cache-control"] == "no-cache"

    def test_the_editions_of_a_work_are_never_fresh(self):
        with patch(TestOpdsWorkEditions.PATCH_TARGET, return_value=TestOpdsWorkEditions._editions(2)):
            resp = client.get("/works/OL60149W/editions")
        assert resp.headers["cache-control"] == "no-cache"

    def test_no_policy_lets_a_cache_keep_the_feed_of_a_signed_in_reader(self):
        """A cache keeps the answer to a request with an Authorization header
        only for public, private, s-maxage or must-revalidate."""
        for policy in (opds_module.CACHE_HOME, opds_module.CACHE_SEARCH,
                       opds_module.CACHE_AUTHOR, opds_module.CACHE_WORK):
            for word in ("public", "private", "s-maxage", "must-revalidate"):
                assert word not in policy

    def test_the_etag_answers_304_with_no_body(self, mock_single_record):
        first = client.get("/search?query=dune")
        again = client.get("/search?query=dune", headers={"If-None-Match": first.headers["etag"]})
        assert again.status_code == 304
        assert again.content == b""
        assert again.headers["etag"] == first.headers["etag"]
        assert again.headers["cache-control"] == opds_module.CACHE_SEARCH

    def test_a_strong_or_listed_etag_matches_too(self, mock_single_record):
        etag = client.get("/books/OL1M").headers["etag"]
        strong = etag.removeprefix("W/")
        assert client.get("/books/OL1M", headers={"If-None-Match": strong}).status_code == 304
        assert client.get("/books/OL1M", headers={"If-None-Match": f'"other", {etag}'}).status_code == 304

    def test_a_gzipped_feed_answers_304_to_its_etag(self):
        gzip = {"accept-encoding": "gzip"}
        first = self._author("/authors/OL25342A", gzip)
        again = self._author("/authors/OL25342A", {**gzip, "If-None-Match": first.headers["etag"]})
        assert again.status_code == 304

    def test_a_changed_feed_has_a_new_etag_and_its_body(self, mock_single_record):
        old = client.get("/books/OL1M").headers["etag"]
        changed = _make_record(title="Another Title")
        with patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[changed], total=1)):
            resp = client.get("/books/OL1M", headers={"If-None-Match": old})
        assert resp.status_code == 200
        assert resp.headers["etag"] != old
        assert resp.json()["metadata"]["title"] == "Another Title"

    def test_an_error_has_no_cache_headers(self):
        with patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[], total=0)):
            resp = client.get("/books/OL9999999M")
        assert resp.status_code == 404
        assert "etag" not in resp.headers
        assert "cache-control" not in resp.headers


class TestCompression:
    """Responses are gzipped for a client that asks, and left alone otherwise."""

    def _author_page(self, headers):
        records = [_make_record(title=f"Book {i}") for i in range(10)]
        with patch(FETCH_AUTHOR_INFO_PATCH_TARGET, return_value=_author_info("Mary Shelley", "Bio")), \
             patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=records, total=10)):
            return client.get("/authors/OL25342A", headers=headers)

    def test_gzipped_when_the_client_accepts_it(self):
        resp = self._author_page({"accept-encoding": "gzip"})
        assert resp.status_code == 200
        assert resp.headers["content-encoding"] == "gzip"
        assert resp.json()["metadata"]["title"] == "Mary Shelley"

    def test_plain_when_the_client_does_not(self):
        resp = self._author_page({"accept-encoding": "identity"})
        assert resp.status_code == 200
        assert "content-encoding" not in resp.headers


# ---------------------------------------------------------------------------
# fetch_author_bio helper
# ---------------------------------------------------------------------------

class TestAuthorPage:
    """The author page: portrait, bio, popular carousel, the entry to all the
    author's books, and the books feed behind it."""

    def _get(self, path, info=None, search=None):
        with patch(FETCH_AUTHOR_INFO_PATCH_TARGET, return_value=info or _author_info("Ursula K. Le Guin", "Bio")), \
             patch(SEARCH_PATCH_TARGET, side_effect=search or (lambda **kw: _make_search_response(records=[_make_record()], total=1))) as mock_search:
            resp = client.get(path)
        return resp, mock_search

    def test_portrait_in_the_feed_images_with_its_size(self):
        from pyopds2_openlibrary import REL_PORTRAIT
        resp, _ = self._get("/authors/OL31353A", info=_author_info("A", "B", 15165689, (420, 500)))
        assert resp.json()["images"] == [{
            "href": "https://covers.openlibrary.org/a/id/15165689-L.jpg",
            "type": "image/jpeg",
            "rel": REL_PORTRAIT,
            "width": 420,
            "height": 500,
        }]

    def test_portrait_without_a_known_size_has_no_size(self):
        resp, _ = self._get("/authors/OL31353A", info=_author_info("A", "B", 15165689))
        [image] = resp.json()["images"]
        assert "width" not in image and "height" not in image

    def test_no_photo_no_images(self):
        resp, _ = self._get("/authors/OL31353A", info=_author_info("A", "B"))
        assert "images" not in resp.json()

    def test_alternate_link_is_the_open_library_author_page(self):
        resp, _ = self._get("/authors/OL31353A")
        [alt] = [l for l in resp.json()["links"] if l["rel"] == "alternate"]
        assert alt == {"rel": "alternate", "href": "https://openlibrary.org/authors/OL31353A", "type": "text/html"}

    def test_popular_books_carousel_links_to_the_books_feed_sorted_by_rating(self):
        from pyopds2_openlibrary import REL_SORT_POPULAR
        resp, _ = self._get("/authors/OL31353A?mode=ebooks")
        [group] = resp.json()["groups"]
        assert group["metadata"]["title"] == "Popular Books"
        assert group["publications"]
        [self_link] = group["links"]
        assert self_link["rel"] == ["self", REL_SORT_POPULAR]
        assert self_link["href"] == "http://testserver/authors/OL31353A/books?mode=ebooks&sort=rating"

    def test_popular_books_carousel_shows_twelve_books_at_most(self):
        records = [_make_record(title=f"Book {i}") for i in range(20)]
        resp, mock_search = self._get(
            "/authors/OL31353A",
            search=lambda **kw: _make_search_response(records=records, total=20),
        )
        [group] = resp.json()["groups"]
        assert [p["metadata"]["title"] for p in group["publications"]] == [f"Book {i}" for i in range(12)]
        # It still asks for more rows than it shows: the provider drops works
        # with nothing to acquire.
        assert mock_search.call_args.kwargs["limit"] == opds_module.POPULAR_GROUP_LIMIT

    def test_the_page_lists_no_books_itself(self):
        resp, mock_search = self._get("/authors/OL31353A")
        body = resp.json()
        assert "publications" not in body
        assert "facets" not in body
        assert "numberOfItems" not in body["metadata"]
        # The only search is the carousel's.
        assert mock_search.call_count == 1
        assert mock_search.call_args.kwargs["sort"] == "rating"

    @pytest.mark.parametrize("path", ["/authors/OL31353A", "/authors/OL31353A/books"])
    def test_a_miss_with_every_author_slot_held_is_503(self, path, monkeypatch):
        import asyncio
        monkeypatch.setattr(opds_module, "_author_slots", asyncio.Semaphore(0))
        monkeypatch.setattr(opds_module, "AUTHOR_SLOT_WAIT_SECONDS", 0.01)
        resp, mock_search = self._get(path)
        assert resp.status_code == 503
        assert resp.headers["Retry-After"] == "5"
        assert not mock_search.called

    def test_author_routes_cache_for_a_day(self):
        from app import cache as cache_module
        assert cache_module.TTL_AUTHOR_CATALOG_SECONDS == 24 * 60 * 60

    def test_navigation_entry_to_all_the_authors_books(self):
        resp, _ = self._get("/authors/OL31353A")
        [entry] = resp.json()["navigation"]
        assert entry == {
            "href": "http://testserver/authors/OL31353A/books",
            "title": "All Ursula K. Le Guin's books",
            "type": "application/opds+json",
            "rel": "subsection",
        }

    def test_navigation_entry_carries_the_page_filters(self):
        resp, _ = self._get("/authors/OL31353A?mode=ebooks&language=fr&media_type=audiobook&access=print_disabled")
        [entry] = resp.json()["navigation"]
        assert entry["href"] == "http://testserver/authors/OL31353A/books?mode=ebooks&language=fr&media_type=audiobook&access=print_disabled"
        links = {l["rel"]: l["href"] for l in resp.json()["links"] if isinstance(l["rel"], str)}
        assert links["self"] == "http://testserver/authors/OL31353A?mode=ebooks&language=fr&media_type=audiobook&access=print_disabled"

    def test_navigation_entry_without_a_name(self):
        resp, _ = self._get("/authors/OL31353A", info=_author_info(None, None))
        body = resp.json()
        assert body["metadata"]["title"] == "OL31353A"
        assert body["navigation"][0]["title"] == "All books"

    def test_books_feed_is_titled_all_the_authors_books_and_leads_up_to_the_page(self):
        resp, _ = self._get("/authors/OL31353A/books?mode=ebooks")
        body = resp.json()
        assert body["metadata"]["title"] == "All Ursula K. Le Guin's books"
        assert "subtitle" not in body["metadata"] and "description" not in body["metadata"]
        assert body["publications"]
        assert "images" not in body
        assert "navigation" not in body
        links = {l["rel"]: l for l in body["links"] if isinstance(l["rel"], str)}
        assert links["up"] == {"rel": "up", "href": "http://testserver/authors/OL31353A?mode=ebooks", "type": "application/opds+json"}
        assert "alternate" not in links

    def test_books_feed_has_no_carousel(self):
        resp, mock_search = self._get("/authors/OL31353A/books?page=2", search=lambda **kw: _make_search_response(records=[_make_record()], total=60))
        assert "groups" not in resp.json()
        assert mock_search.call_count == 1

    def test_popular_search_is_best_rated_with_the_page_filters(self):
        _, mock_search = self._get("/authors/OL31353A?mode=ebooks&language=fr")
        popular = [c.kwargs for c in mock_search.call_args_list if c.kwargs.get("sort") == "rating"]
        assert len(popular) == 1
        assert popular[0]["limit"] == 30
        assert popular[0]["require_cover"] is False
        assert popular[0]["facets"] == {"mode": "ebooks"}
        assert popular[0]["language"] == "fr"
        assert popular[0]["query"] == "author_key:OL31353A"

    def test_no_carousel_on_the_feed_it_links_to(self):
        resp, mock_search = self._get("/authors/OL31353A/books?sort=rating")
        assert "groups" not in resp.json()
        assert mock_search.call_count == 1

    def test_empty_popular_search_drops_the_carousel(self):
        def search(**kw):
            if kw.get("sort") == "rating":
                return _make_search_response(records=[], total=0)
            return _make_search_response(records=[_make_record()], total=1)
        resp, _ = self._get("/authors/OL31353A", search=search)
        assert "groups" not in resp.json()
        assert resp.json()["navigation"][0]["title"] == "All Ursula K. Le Guin's books"

    def test_failed_popular_search_does_not_fail_the_page(self):
        def search(**kw):
            if kw.get("sort") == "rating":
                raise RuntimeError("solr down")
            return _make_search_response(records=[_make_record()], total=1)
        resp, _ = self._get("/authors/OL31353A", search=search)
        assert resp.status_code == 200
        assert "groups" not in resp.json()

    def test_sort_is_forwarded_and_kept_in_the_page_links(self):
        resp, mock_search = self._get("/authors/OL31353A/books?sort=title", search=lambda **kw: _make_search_response(records=[_make_record()], total=60))
        assert mock_search.call_args.kwargs["sort"] == "title"
        links = {l["rel"]: l["href"] for l in resp.json()["links"] if isinstance(l["rel"], str)}
        assert links["self"].endswith("/authors/OL31353A/books?sort=title")
        assert links["next"].endswith("/authors/OL31353A/books?page=2&sort=title")

    def test_popular_books_carousel_prefers_standard_ebooks(self):
        _, mock_search = self._get("/authors/OL31353A")
        assert mock_search.call_args.kwargs["prefer_provider"] == "standard_ebooks"

    def test_audiobooks_alone_carousel_prefers_no_provider(self):
        _, mock_search = self._get("/authors/OL31353A?media_type=audiobook")
        assert "prefer_provider" not in mock_search.call_args.kwargs

    def test_books_feed_prefers_standard_ebooks(self):
        _, mock_search = self._get("/authors/OL31353A/books?mode=ebooks&sort=rating")
        assert mock_search.call_args.kwargs["prefer_provider"] == "standard_ebooks"

    def test_audiobooks_alone_books_feed_prefers_no_provider(self):
        _, mock_search = self._get("/authors/OL31353A/books?media_type=audiobook")
        assert "prefer_provider" not in mock_search.call_args.kwargs

    def test_unknown_sort_is_rejected(self):
        resp, _ = self._get("/authors/OL31353A/books?sort=bogus")
        assert resp.status_code == 422

    def test_sort_reaches_the_facets(self):
        with patch(FETCH_AUTHOR_INFO_PATCH_TARGET, return_value=_author_info("A")), \
             patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[_make_record()], total=1)), \
             patch("app.routes.opds.OpenLibraryDataProvider.build_author_facets", return_value=[]) as facets:
            client.get("/authors/OL31353A/books?sort=title")
        assert facets.call_args.kwargs["sort"] == "title"
        assert facets.call_args.kwargs["path"] == "/authors/OL31353A/books"

    def test_cache_keys_tell_sorts_apart_and_store_the_info(self):
        keys = []

        class RecordingCache(NullCacheBackend):
            async def cached(self, key, ttl, fetch, is_valid=None):
                keys.append(key)
                return await fetch()

            async def cached_swr(self, key, fresh_ttl, stale_ttl, fetch, is_valid=None):
                keys.append(key)
                return await fetch()

        fastapi_app.dependency_overrides[get_cache] = RecordingCache
        self._get("/authors/OL31353A")
        self._get("/authors/OL31353A/books")
        self._get("/authors/OL31353A/books?sort=title")
        catalog_keys = [k for k in keys if k.startswith("opds:author_books_answer:")]
        assert len(set(catalog_keys)) == 2
        assert sum(k.startswith("opds:author_page:") for k in keys) == 1
        assert any(k.startswith("opds:author_info_swr:") for k in keys)

    @pytest.mark.parametrize("path", ["/authors/OL31353A", "/authors/OL31353A/books"])
    def test_the_info_is_kept_stale_and_never_when_the_fetch_failed(self, path):
        from app import cache as cache_module
        calls = {}

        class SwrCache(NullCacheBackend):
            async def cached_swr(self, key, fresh_ttl, stale_ttl, fetch, is_valid=None):
                calls[key] = (fresh_ttl, stale_ttl, is_valid)
                return await fetch()

        fastapi_app.dependency_overrides[get_cache] = SwrCache
        self._get(path)
        [(fresh, stale, is_valid)] = [v for k, v in calls.items() if k.startswith("opds:author_info_swr:")]
        assert fresh == cache_module.TTL_AUTHOR_INFO_SECONDS
        assert stale == cache_module.TTL_AUTHOR_INFO_STALE_SECONDS
        assert not is_valid(_author_info(None, None)._asdict())
        assert is_valid(_author_info("Ursula K. Le Guin", None)._asdict())


class TestFetchAuthorBio:
    def test_happy_path_string_bio(self):
        from pyopds2_openlibrary import fetch_author_bio
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "name": "James McBride",
            "bio": "An American author and musician.",
        }
        with patch("pyopds2_openlibrary._get", return_value=mock_resp):
            name, bio = fetch_author_bio("OL1234A")
        assert name == "James McBride"
        assert bio == "<p>An American author and musician.</p>"

    def test_dict_bio_normalized(self):
        from pyopds2_openlibrary import fetch_author_bio
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "name": "Anton Chekhov",
            "bio": {"type": "/type/text", "value": "Russian playwright."},
        }
        with patch("pyopds2_openlibrary._get", return_value=mock_resp):
            name, bio = fetch_author_bio("OL19677A")
        assert name == "Anton Chekhov"
        assert bio == "<p>Russian playwright.</p>"

    def test_no_bio_field_returns_none_bio(self):
        from pyopds2_openlibrary import fetch_author_bio
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"name": "No Bio Author"}
        with patch("pyopds2_openlibrary._get", return_value=mock_resp):
            name, bio = fetch_author_bio("OL9999A")
        assert name == "No Bio Author"
        assert bio is None

    def test_returns_none_none_on_network_error(self):
        from pyopds2_openlibrary import fetch_author_bio
        with patch("pyopds2_openlibrary._get", side_effect=Exception("timeout")):
            name, bio = fetch_author_bio("OL1234A")
        assert name is None
        assert bio is None

    def test_personal_name_fallback(self):
        from pyopds2_openlibrary import fetch_author_bio
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"personal_name": "Fallback Name"}
        with patch("pyopds2_openlibrary._get", return_value=mock_resp):
            name, bio = fetch_author_bio("OL5678A")
        assert name == "Fallback Name"


# ---------------------------------------------------------------------------
# AuthorNotFound exception
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Author OPDS link in publication contributors
# ---------------------------------------------------------------------------

class TestAuthorOpdsLink:
    def test_author_has_opds_link(self):
        from pyopds2_openlibrary import OpenLibraryDataRecord, OpenLibraryDataProvider
        OpenLibraryDataProvider.OPDS_BASE_URL = "https://opds.example.com"
        record = OpenLibraryDataRecord.model_validate({
            "key": "/works/OL1W",
            "title": "Test Book",
            "author_name": ["James McBride"],
            "author_key": ["OL1234A"],
            "editions": {
                "numFound": 1, "start": 0, "numFoundExact": True,
                "docs": [{"key": "/books/OL1M", "title": "Test Book"}],
            },
        })
        meta = record.metadata()
        assert meta.author is not None
        author = meta.author[0]
        link_types = [l.type for l in (author.links or [])]
        assert "application/opds+json" in link_types
        # The pages are rel=author; the portrait beside them is not a page.
        pages = [l for l in author.links if l.type != "image/jpeg"]
        assert all(l.rel == "author" for l in pages)

    def test_author_has_a_portrait_link_by_id(self):
        from pyopds2_openlibrary import OpenLibraryDataRecord, OpenLibraryDataProvider
        OpenLibraryDataProvider.OPDS_BASE_URL = "https://opds.example.com"
        record = OpenLibraryDataRecord.model_validate({
            "key": "/works/OL1W",
            "title": "Test Book",
            "author_name": ["James McBride"],
            "author_key": ["OL1234A"],
            "editions": {
                "numFound": 1, "start": 0, "numFoundExact": True,
                "docs": [{"key": "/books/OL1M", "title": "Test Book"}],
            },
        })
        [author] = record.metadata().author
        [portrait] = [l for l in author.links if l.rel == "https://openlibrary.org/opds/rel/portrait"]
        assert portrait.href == "https://covers.openlibrary.org/a/olid/OL1234A-L.jpg?default=false"
        assert portrait.type == "image/jpeg"

    def test_opds_link_href_contains_olid(self):
        from pyopds2_openlibrary import OpenLibraryDataRecord, OpenLibraryDataProvider
        OpenLibraryDataProvider.OPDS_BASE_URL = "https://opds.example.com"
        record = OpenLibraryDataRecord.model_validate({
            "key": "/works/OL1W",
            "title": "Test Book",
            "author_name": ["James McBride"],
            "author_key": ["OL1234A"],
            "editions": {
                "numFound": 1, "start": 0, "numFoundExact": True,
                "docs": [{"key": "/books/OL1M", "title": "Test Book"}],
            },
        })
        meta = record.metadata()
        author = meta.author[0]
        opds_link = next(
            (l for l in (author.links or []) if l.type == "application/opds+json"),
            None,
        )
        assert opds_link is not None
        assert "OL1234A" in opds_link.href
        assert opds_link.href.startswith("https://opds.example.com/authors/")

    def test_name_only_author_has_no_opds_link(self):
        from pyopds2_openlibrary import OpenLibraryDataRecord
        record = OpenLibraryDataRecord.model_validate({
            "key": "/works/OL2W",
            "title": "Name Only Book",
            "author_name": ["Anonymous"],
            "editions": {
                "numFound": 1, "start": 0, "numFoundExact": True,
                "docs": [{"key": "/books/OL2M", "title": "Name Only Book"}],
            },
        })
        meta = record.metadata()
        author = meta.author[0]
        opds_link = next(
            (l for l in (author.links or []) if l.type == "application/opds+json"),
            None,
        )
        assert opds_link is None


# ---------------------------------------------------------------------------
# AuthorNotFound exception
# ---------------------------------------------------------------------------

class TestAuthorNotFound:
    def test_exception_message(self):
        from app.exceptions import AuthorNotFound
        exc = AuthorNotFound("OL123A")
        assert str(exc) == "Author not found: OL123A"
        assert exc.author_olid == "OL123A"


# ---------------------------------------------------------------------------
# Issue #75: Smart description fallback
# ---------------------------------------------------------------------------

class TestSmartDescriptionFallback:
    def _make_record_with_desc(self, edition_desc=None, work_desc=None, lang=None):
        from pyopds2_openlibrary import OpenLibraryDataRecord
        doc: dict = {
            "key": "/works/OL1W",
            "title": "Test Book",
            "editions": {
                "numFound": 1, "start": 0, "numFoundExact": True,
                "docs": [{"key": "/books/OL1M", "title": "Test Book"}],
            },
        }
        if work_desc:
            doc["description"] = work_desc
        if lang:
            doc["editions"]["docs"][0]["language"] = lang
        if edition_desc:
            doc["editions"]["docs"][0]["description"] = edition_desc
        return OpenLibraryDataRecord.model_validate(doc)

    def test_edition_description_used_when_present(self):
        record = self._make_record_with_desc(edition_desc="Edition desc.", work_desc="Work desc.", lang=["eng"])
        assert record.metadata().description == "<p>Edition desc.</p>"

    def test_work_description_fallback_for_english(self):
        record = self._make_record_with_desc(work_desc="Work desc.", lang=["eng"])
        assert record.metadata().description == "<p>Work desc.</p>"

    def test_no_fallback_for_non_english(self):
        record = self._make_record_with_desc(work_desc="Work desc.", lang=["fre"])
        assert record.metadata().description is None

    def test_no_fallback_when_no_work_desc(self):
        record = self._make_record_with_desc(lang=["eng"])
        assert record.metadata().description is None

    def test_no_fallback_when_no_language(self):
        record = self._make_record_with_desc(work_desc="Work desc.")
        assert record.metadata().description is None


# ---------------------------------------------------------------------------
# Issue #76: Group descriptions
# ---------------------------------------------------------------------------

class TestGroupDescriptions:
    def test_standard_ebooks_group_has_description(self, mock_single_record):
        # Standard Ebooks is the last group — scan all pages until we find it.
        num_pages = 3
        se_group = None
        for p in range(1, num_pages + 1):
            data = client.get(f"/?page={p}").json()
            se_group = next(
                (g for g in data.get("groups", []) if g.get("metadata", {}).get("title") == "Standard Ebooks"),
                None,
            )
            if se_group:
                break
        assert se_group is not None, "Standard Ebooks group not found on any homepage page"
        assert se_group["metadata"].get("description") is not None
        assert "Standard Ebooks" in se_group["metadata"]["description"]

    def test_group_descriptions_dict_has_standard_ebooks(self):
        from pyopds2_openlibrary import _GROUP_DESCRIPTIONS
        assert "Standard Ebooks" in _GROUP_DESCRIPTIONS
        assert len(_GROUP_DESCRIPTIONS["Standard Ebooks"]) > 10

    def test_group_descriptions_dict_has_classic_books(self):
        from pyopds2_openlibrary import _GROUP_DESCRIPTIONS
        assert "Classic Books" in _GROUP_DESCRIPTIONS
        assert len(_GROUP_DESCRIPTIONS["Classic Books"]) > 10

    def test_group_descriptions_dict_has_kids(self):
        from pyopds2_openlibrary import _GROUP_DESCRIPTIONS
        assert "Kids" in _GROUP_DESCRIPTIONS
        assert len(_GROUP_DESCRIPTIONS["Kids"]) > 10


# ---------------------------------------------------------------------------
# Issue #73: Access facet post-filter
# ---------------------------------------------------------------------------

class TestAccessFilter:
    def test_printdisabled_records_excluded_by_default(self):
        from pyopds2_openlibrary import OpenLibraryDataProvider, OpenLibraryDataRecord

        pd_record = OpenLibraryDataRecord.model_validate({
            "key": "/works/OL2W", "title": "Print Disabled Book",
            "ebook_access": "printdisabled",
            "editions": {"numFound": 1, "start": 0, "numFoundExact": True,
                         "docs": [{"key": "/books/OL2M", "title": "PD Book",
                                   "ebook_access": "printdisabled",
                                   "providers": [{"provider_name": "ia", "url": "https://archive.org/x"}],
                                   "ia": ["someident"], "cover_i": 1}]},
        })
        borrowable_record = OpenLibraryDataRecord.model_validate({
            "key": "/works/OL3W", "title": "Borrowable Book",
            "ebook_access": "borrowable",
            "editions": {"numFound": 1, "start": 0, "numFoundExact": True,
                         "docs": [{"key": "/books/OL3M", "title": "Borrow Book",
                                   "ebook_access": "borrowable",
                                   "providers": [{"provider_name": "ia", "url": "https://archive.org/y"}],
                                   "ia": ["otherid"], "cover_i": 2}]},
        })

        with patch("pyopds2_openlibrary._get") as mock_get:
            mock_get.return_value.json.return_value = {
                "docs": [pd_record.model_dump(), borrowable_record.model_dump()],
                "numFound": 2,
            }
            resp = OpenLibraryDataProvider.search(
                query="test", require_cover=False, access=None,
            )
        titles = [r.title for r in resp.records]
        assert "Borrowable Book" in titles
        assert "Print Disabled Book" not in titles

    def test_printdisabled_records_shown_with_access_param(self):
        from pyopds2_openlibrary import OpenLibraryDataProvider, OpenLibraryDataRecord

        pd_record = OpenLibraryDataRecord.model_validate({
            "key": "/works/OL2W", "title": "Print Disabled Book",
            "ebook_access": "printdisabled",
            "editions": {"numFound": 1, "start": 0, "numFoundExact": True,
                         "docs": [{"key": "/books/OL2M", "title": "PD Book",
                                   "ebook_access": "printdisabled",
                                   "providers": [{"provider_name": "ia", "url": "https://archive.org/x"}],
                                   "ia": ["someident"], "cover_i": 1}]},
        })

        with patch("pyopds2_openlibrary._get") as mock_get:
            mock_get.return_value.json.return_value = {
                "docs": [pd_record.model_dump()],
                "numFound": 1,
            }
            resp = OpenLibraryDataProvider.search(
                query="test", require_cover=False, access="print_disabled",
            )
        titles = [r.title for r in resp.records]
        assert "Print Disabled Book" in titles

    def test_access_param_forwarded_to_search_from_route(self, mock_empty_search):
        client.get("/search?query=test&access=print_disabled")
        _, kwargs = mock_empty_search.call_args
        assert kwargs.get("access") == "print_disabled"

    def test_author_access_param_forwarded(self):
        record = _make_record()
        with patch(FETCH_AUTHOR_INFO_PATCH_TARGET, return_value=_author_info("Author", None)), \
             patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[record], total=1)) as mock_s:
            client.get("/authors/OL1234A?access=print_disabled")
        _, kwargs = mock_s.call_args
        assert kwargs.get("access") == "print_disabled"

    def test_access_facet_links_preserve_current_access(self):
        record = _make_record()
        with patch(FETCH_AUTHOR_INFO_PATCH_TARGET, return_value=_author_info("Author", None)), \
             patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[record], total=1)):
            data = client.get("/authors/OL1234A/books?access=print_disabled&mode=ebooks").json()
        access_facet = _group(data["facets"], REL_ACCESS)
        pd_link = next(l for l in access_facet["links"] if l["title"] == "Print Disabled")
        assert "access=print_disabled" in pd_link["href"]

    def _make_pd_and_borrowable(self):
        from pyopds2_openlibrary import OpenLibraryDataRecord
        pd = OpenLibraryDataRecord.model_validate({
            "key": "/works/OL2W", "title": "Print Disabled Book",
            "ebook_access": "printdisabled",
            "editions": {"numFound": 1, "start": 0, "numFoundExact": True,
                         "docs": [{"key": "/books/OL2M", "title": "PD Book",
                                   "ebook_access": "printdisabled",
                                   "providers": [{"provider_name": "ia", "url": "https://archive.org/x"}],
                                   "ia": ["someident"], "cover_i": 1}]},
        })
        borrowable = OpenLibraryDataRecord.model_validate({
            "key": "/works/OL3W", "title": "Borrowable Book",
            "ebook_access": "borrowable",
            "editions": {"numFound": 1, "start": 0, "numFoundExact": True,
                         "docs": [{"key": "/books/OL3M", "title": "Borrow Book",
                                   "ebook_access": "borrowable",
                                   "providers": [{"provider_name": "ia", "url": "https://archive.org/y"}],
                                   "ia": ["otherid"], "cover_i": 2}]},
        })
        return pd, borrowable

    def test_printdisabled_excluded_with_ebooks_mode(self):
        from pyopds2_openlibrary import OpenLibraryDataProvider
        pd, borrowable = self._make_pd_and_borrowable()
        with patch("pyopds2_openlibrary._get") as mock_get:
            mock_get.return_value.json.return_value = {
                "docs": [pd.model_dump(), borrowable.model_dump()],
                "numFound": 2,
            }
            resp = OpenLibraryDataProvider.search(
                query="test", require_cover=False, access=None,
                facets={"mode": "ebooks"},
            )
        titles = [r.title for r in resp.records]
        assert "Borrowable Book" in titles
        assert "Print Disabled Book" not in titles

    def test_printdisabled_excluded_with_language_filter(self):
        from pyopds2_openlibrary import OpenLibraryDataProvider
        pd, borrowable = self._make_pd_and_borrowable()
        with patch("pyopds2_openlibrary._get") as mock_get, \
             patch("pyopds2_openlibrary.iso_639_1_to_marc", return_value="eng"):
            mock_get.return_value.json.return_value = {
                "docs": [pd.model_dump(), borrowable.model_dump()],
                "numFound": 2,
            }
            resp = OpenLibraryDataProvider.search(
                query="test", require_cover=False, access=None,
                language="en",
            )
        titles = [r.title for r in resp.records]
        assert "Borrowable Book" in titles
        assert "Print Disabled Book" not in titles

    def test_printdisabled_excluded_with_media_type_ebook(self):
        from pyopds2_openlibrary import OpenLibraryDataProvider
        pd, borrowable = self._make_pd_and_borrowable()
        with patch("pyopds2_openlibrary._get") as mock_get:
            mock_get.return_value.json.return_value = {
                "docs": [pd.model_dump(), borrowable.model_dump()],
                "numFound": 2,
            }
            resp = OpenLibraryDataProvider.search(
                query="test", require_cover=False, access=None,
                media_type="ebook",
            )
        titles = [r.title for r in resp.records]
        assert "Borrowable Book" in titles
        assert "Print Disabled Book" not in titles

    def test_printdisabled_excluded_with_all_facets_combined(self):
        from pyopds2_openlibrary import OpenLibraryDataProvider
        pd, borrowable = self._make_pd_and_borrowable()
        with patch("pyopds2_openlibrary._get") as mock_get, \
             patch("pyopds2_openlibrary.iso_639_1_to_marc", return_value="eng"):
            mock_get.return_value.json.return_value = {
                "docs": [pd.model_dump(), borrowable.model_dump()],
                "numFound": 2,
            }
            resp = OpenLibraryDataProvider.search(
                query="test", require_cover=False, access=None,
                facets={"mode": "ebooks"}, language="en", media_type="ebook",
            )
        titles = [r.title for r in resp.records]
        assert "Borrowable Book" in titles
        assert "Print Disabled Book" not in titles

    def _make_public_record(self, edition_access: str = "public"):
        from pyopds2_openlibrary import OpenLibraryDataRecord
        return OpenLibraryDataRecord.model_validate({
            "key": "/works/OL9W", "title": "Public Book",
            "ebook_access": "public",
            "editions": {"numFound": 1, "start": 0, "numFoundExact": True,
                         "docs": [{"key": "/books/OL9M", "title": "Public Edition",
                                   "ebook_access": edition_access,
                                   "providers": [{"provider_name": "ia", "url": "https://archive.org/p"}],
                                   "ia": ["pubident"], "cover_i": 9}]},
        })

    def test_public_excluded_from_borrow_mode_when_query_has_ebook_access(self):
        """Standard Ebooks scenario: query bakes in ebook_access:public, user
        selects Available to Borrow. No public domain book is lent: the query
        keeps its clause beside the mode's, and no result is expected."""
        from pyopds2_openlibrary import OpenLibraryDataProvider
        public = self._make_public_record()
        captured: dict = {}

        def fake_get(url, params=None, **kwargs):
            captured["q"] = (params or {}).get("q")
            mock = MagicMock()
            mock.json.return_value = {"docs": [public.model_dump()], "numFound": 1}
            return mock

        with patch("pyopds2_openlibrary._get", side_effect=fake_get):
            resp = OpenLibraryDataProvider.search(
                query='publisher:"Standard Ebooks" ebook_access:public',
                require_cover=False, access=None,
                facets={"mode": "ebooks"},
            )
        # Both clauses: Solr finds no book that is both.
        assert "ebook_access:public" in captured["q"]
        assert "ebook_access:(borrowable OR printdisabled)" in captured["q"]
        # Post-filter must strip the public record even if Solr returned it.
        assert resp.records == []

    def test_public_edition_excluded_from_borrow_mode_when_work_is_borrowable(self):
        """Displayed-edition rule: work=borrowable but the surfaced edition is
        public — must not appear under Available to Borrow because the user
        would see an open-access book."""
        from pyopds2_openlibrary import OpenLibraryDataRecord, OpenLibraryDataProvider
        record = OpenLibraryDataRecord.model_validate({
            "key": "/works/OL10W", "title": "Mixed Book",
            "ebook_access": "borrowable",
            "editions": {"numFound": 1, "start": 0, "numFoundExact": True,
                         "docs": [{"key": "/books/OL10M", "title": "Public Edition",
                                   "ebook_access": "public",
                                   "providers": [{"provider_name": "ia", "url": "https://archive.org/m"}],
                                   "ia": ["mixedid"], "cover_i": 10}]},
        })
        with patch("pyopds2_openlibrary._get") as mock_get:
            mock_get.return_value.json.return_value = {
                "docs": [record.model_dump()], "numFound": 1,
            }
            resp = OpenLibraryDataProvider.search(
                query="test", require_cover=False, access=None,
                facets={"mode": "ebooks"},
            )
        assert resp.records == []


class TestLanguageFacetCounts:
    """Language facet must hide zero-count languages and surface counts."""

    @staticmethod
    def _seed_language_map():
        """Seed in-process language caches with a tiny known map for tests."""
        import pyopds2_openlibrary as m
        m._languages_map_cache = {"eng": "en", "fre": "fr", "spa": "es"}
        m._languages_names_cache = {"en": "English", "fr": "French", "es": "Spanish"}
        m._languages_map_fetched_at = 9e18  # far future; never refetch
        m._iso_to_marc_cache.clear()
        m._iso_to_marc_cache.update({"en": "eng", "fr": "fre", "es": "spa"})

    def test_build_language_links_hides_zero_count_languages(self):
        from pyopds2_openlibrary import _build_language_links
        self._seed_language_map()
        links = _build_language_links(
            language=None,
            href_fn=lambda c: f"/?language={c}" if c else "/",
            counts={"en": 100, "es": 50},  # fr omitted → count 0 → hidden
        )
        titles = [l["title"] for l in links]
        assert "All" in titles
        assert "English" in titles
        assert "Spanish" in titles
        assert "French" not in titles

    def test_build_language_links_shows_count_in_properties(self):
        from pyopds2_openlibrary import _build_language_links
        self._seed_language_map()
        links = _build_language_links(
            language=None,
            href_fn=lambda c: f"/?language={c}" if c else "/",
            counts={"en": 100, "fr": 7},
        )
        by_title = {l["title"]: l for l in links}
        assert by_title["English"]["properties"]["numberOfItems"] == 100
        assert by_title["French"]["properties"]["numberOfItems"] == 7

    def test_build_language_links_falls_back_when_counts_none(self):
        """No counts available → emit full language list (back-compat path)."""
        from pyopds2_openlibrary import _build_language_links
        self._seed_language_map()
        links = _build_language_links(
            language=None,
            href_fn=lambda c: f"/?language={c}" if c else "/",
            counts=None,
        )
        titles = {l["title"] for l in links}
        assert {"All", "English", "French", "Spanish"} <= titles

    def test_build_language_links_keeps_active_language_even_if_zero(self):
        """Active language must always be emitted so the UI can show it as selected."""
        from pyopds2_openlibrary import _build_language_links
        self._seed_language_map()
        links = _build_language_links(
            language="fr",
            href_fn=lambda c: f"/?language={c}" if c else "/",
            counts={"en": 100},  # fr count is 0
        )
        fr = next((l for l in links if l["title"] == "French"), None)
        assert fr is not None
        assert has_rel(fr, "self")

    def test_fetch_language_counts_parses_languages_endpoint(self):
        self._seed_language_map()
        with patch(LANG_COUNTS_PATCH_TARGET, _REAL_FETCH_LANG_COUNTS), \
             patch("pyopds2_openlibrary._get") as mock_get:
            mock_get.return_value.json.return_value = [
                {"name": "English", "marc_code": "eng", "ebook_edition_count": 123},
                {"name": "French", "marc_code": "fre", "ebook_edition_count": 45},
                {"name": "Spanish", "marc_code": "spa", "ebook_edition_count": 7},
                {"name": "Pali", "marc_code": "pli", "ebook_edition_count": 0},
            ]
            counts = OpenLibraryDataProvider.fetch_language_counts()
        assert counts == {"en": 123, "fr": 45, "es": 7}

    def test_counts_are_kept_stale_and_never_when_the_fetch_failed(self, mock_empty_search):
        from app import cache as cache_module
        calls = {}

        class SwrCache(NullCacheBackend):
            async def cached_swr(self, key, fresh_ttl, stale_ttl, fetch, is_valid=None):
                calls[key] = (fresh_ttl, stale_ttl, is_valid)
                return await fetch()

        fastapi_app.dependency_overrides[get_cache] = SwrCache
        client.get("/search?query=dune")
        [(fresh, stale, is_valid)] = [v for k, v in calls.items() if k.startswith("opds:global_lang_counts_swr:")]
        assert fresh == cache_module.TTL_LANG_COUNTS_SECONDS
        assert stale == cache_module.TTL_LANG_COUNTS_STALE_SECONDS
        assert not is_valid({"counts": {}})
        assert is_valid({"counts": {"en": 5}})

    def test_stale_ttls_stay_below_memcacheds_absolute_expiry(self):
        """Memcached reads an expiry above 30 days as a Unix timestamp, and
        the jitter adds up to 10 %."""
        from app import cache as cache_module
        for ttl in (cache_module.TTL_AUTHOR_INFO_STALE_SECONDS, cache_module.TTL_LANG_COUNTS_STALE_SECONDS):
            assert ttl * 1.1 < 30 * 24 * 60 * 60

    def test_fetch_language_counts_returns_none_on_error(self):
        with patch(LANG_COUNTS_PATCH_TARGET, _REAL_FETCH_LANG_COUNTS), \
             patch("pyopds2_openlibrary._get", side_effect=RuntimeError("boom")):
            counts = OpenLibraryDataProvider.fetch_language_counts("q", mode="ebooks")
        assert counts is None


# ---------------------------------------------------------------------------
# Issue #87: language/availability/media-type facet consistency
# ---------------------------------------------------------------------------

# Servable floor for mode=everything: only books OL can serve over OPDS
# (an ebook of some kind), excluding the lexicographically-adjacent ``no_ebook``
# (print-only) value that an unfiltered query would otherwise return.
_EVERYTHING_FLOOR = "ebook_access:(borrowable OR printdisabled OR public)"


class TestEverythingModeServableFloor:
    """Bug 2: mode=everything returned print-only works that were then dropped
    by _has_acquisition_options, leaving an empty feed with an inflated total."""

    def test_everything_search_query_floors_to_servable(self):
        from pyopds2_openlibrary import OpenLibraryDataProvider as P
        with patch("pyopds2_openlibrary._get") as mock_get:
            mock_get.return_value.json.return_value = {"docs": [], "numFound": 0}
            P.search(query="subject:fiction", facets={"mode": "everything"}, require_cover=False)
        q = mock_get.call_args.kwargs["params"]["q"]
        assert _EVERYTHING_FLOOR in q

    def test_everything_count_query_floors_to_servable(self):
        """_count_for_mode must apply the same floor so the Everything badge
        matches the (now servable-only) result total."""
        from pyopds2_openlibrary import OpenLibraryDataProvider as P
        with patch("pyopds2_openlibrary._get") as mock_get:
            mock_get.return_value.json.return_value = {"numFound": 3}
            P._count_for_mode("subject:fiction", "everything")
        q = mock_get.call_args.kwargs["params"]["q"]
        assert _EVERYTHING_FLOOR in q


class TestFacetCountsLanguage:
    """Bug 1: per-mode availability counts ignored the active language filter,
    so a subset mode (open_access) could report a larger count than the
    superset (everything)."""

    def test_count_for_mode_adds_language_clause(self):
        from pyopds2_openlibrary import OpenLibraryDataProvider as P
        with patch("pyopds2_openlibrary._get") as mock_get, \
             patch("pyopds2_openlibrary.iso_639_1_to_marc", return_value="zul"):
            mock_get.return_value.json.return_value = {"numFound": 5}
            P._count_for_mode("subject:fiction", "open_access", language="zu")
        q = mock_get.call_args.kwargs["params"]["q"]
        assert "language:zul" in q

    def test_fetch_facet_counts_threads_language(self):
        from pyopds2_openlibrary import OpenLibraryDataProvider as P
        seen: list = []

        def fake(query, mode, language=None):
            seen.append((mode, language))
            return 1

        # Restore the real fetch_facet_counts (the autouse fixture mocks it).
        with patch(FACET_COUNTS_PATCH_TARGET, _REAL_FETCH_FACET_COUNTS), \
             patch.object(P, "_count_for_mode", side_effect=fake):
            P.fetch_facet_counts("subject:fiction", language="zu")
        # Every counted (non-buyable) mode must carry the language.
        assert seen and all(lang == "zu" for _, lang in seen)


class TestHomeEmptyGroupsFilteredBeforePagination:
    """Bug 3: empty carousels were dropped *after* pagination, so a page whose
    slice happened to contain empty groups (common for minority languages)
    showed fewer than GROUPS_PER_PAGE carousels — typically only Trending."""

    def test_non_empty_groups_fill_page_one(self):
        rec = _make_record()

        def fake_search(**kwargs):
            # Simulate a minority-language corpus: only Trending + Kids fill.
            if kwargs.get("title") in ("Trending Books", "Kids"):
                return _make_search_response(records=[rec], total=1)
            return _make_search_response()

        with patch(SEARCH_PATCH_TARGET, side_effect=fake_search):
            data = client.get("/?language=zu").json()
        titles = [g["metadata"]["title"] for g in _carousels(data)]
        # Both content-bearing groups must surface on page 1, with no empties.
        assert "Trending Books" in titles
        assert "Kids" in titles
        assert all(t in ("Trending Books", "Kids") for t in titles)


# ---------------------------------------------------------------------------
# Issue #86: aggregateRating on publications
# ---------------------------------------------------------------------------

class TestAggregateRating:
    def _rated_record(self, average=4.213573, count=1002):
        from pyopds2_openlibrary import OpenLibraryDataRecord
        data = {
            "key": "/works/OL1W",
            "title": "Rated Book",
            "editions": {"numFound": 1, "start": 0, "numFoundExact": True,
                         "docs": [{"key": "/books/OL1M", "title": "Rated Book"}]},
        }
        if average is not None:
            data["ratings_average"] = average
        if count is not None:
            data["ratings_count"] = count
        return OpenLibraryDataRecord.model_validate(data)

    def test_metadata_includes_full_aggregate_rating(self):
        meta = self._rated_record().metadata().model_dump(by_alias=True, exclude_none=True)
        ar = meta.get("aggregateRating")
        assert ar == {
            "@type": "AggregateRating",
            "ratingValue": 4.21,   # rounded to 2 decimals
            "ratingCount": 1002,
            "bestRating": 5,
            "worstRating": 1,
        }

    def test_no_aggregate_rating_when_count_zero(self):
        meta = self._rated_record(average=0, count=0).metadata().model_dump(by_alias=True, exclude_none=True)
        assert "aggregateRating" not in meta

    def test_no_aggregate_rating_when_fields_absent(self):
        meta = self._rated_record(average=None, count=None).metadata().model_dump(by_alias=True, exclude_none=True)
        assert "aggregateRating" not in meta

    def test_search_requests_rating_fields(self):
        from pyopds2_openlibrary import OpenLibraryDataProvider as P
        with patch("pyopds2_openlibrary._get") as mock_get:
            mock_get.return_value.json.return_value = {"docs": [], "numFound": 0}
            P.search(query="test", require_cover=False)
        fields = mock_get.call_args.kwargs["params"]["fields"]
        assert "ratings_average" in fields
        assert "ratings_count" in fields


# ---------------------------------------------------------------------------
# Issue #85: subjects on publications
# ---------------------------------------------------------------------------

class TestPublicationSubjects:
    def _record_with_subjects(self, subjects):
        from pyopds2_openlibrary import OpenLibraryDataRecord
        return OpenLibraryDataRecord.model_validate({
            "key": "/works/OL1W",
            "title": "Subject Book",
            "subject": subjects,
            "editions": {"numFound": 1, "start": 0, "numFoundExact": True,
                         "docs": [{"key": "/books/OL1M", "title": "Subject Book"}]},
        })

    def test_metadata_emits_subject_objects(self):
        meta = self._record_with_subjects(["Historical fiction", "Fiction in translation"]) \
            .metadata().model_dump(by_alias=True, exclude_none=True)
        # The work's genre leads them (Fiction); the rest are its own.
        subs = [s for s in meta.get("subject") if "scheme" not in s]
        assert isinstance(subs, list) and len(subs) == 2
        first = subs[0]
        assert first["name"] == "Historical fiction"
        link = first["links"][0]
        assert link["type"] == "application/opds+json"
        # Browse link is an in-app /search by subject name.
        assert "/search?" in link["href"]
        assert 'subject:"Historical fiction"' in unquote_plus(link["href"])

    def test_subjects_capped_at_ten(self):
        many = [f"Subject {i}" for i in range(25)]
        meta = self._record_with_subjects(many).metadata().model_dump(by_alias=True, exclude_none=True)
        subs = meta["subject"]
        assert len(subs) == 10
        assert [s["name"] for s in subs] == many[:10]

    def test_no_subject_key_when_absent(self):
        from pyopds2_openlibrary import OpenLibraryDataRecord
        rec = OpenLibraryDataRecord.model_validate({
            "key": "/works/OL1W", "title": "No Subjects",
            "editions": {"numFound": 1, "start": 0, "numFoundExact": True,
                         "docs": [{"key": "/books/OL1M", "title": "No Subjects"}]},
        })
        meta = rec.metadata().model_dump(by_alias=True, exclude_none=True)
        assert "subject" not in meta

    def test_embedded_quote_does_not_break_query(self):
        meta = self._record_with_subjects(['Quote " inside']) \
            .metadata().model_dump(by_alias=True, exclude_none=True)
        href = unquote_plus(meta["subject"][0]["links"][0]["href"])
        # Exactly one opening and one closing quote around the value.
        assert 'subject:"Quote  inside"' in href
        # Name field keeps the original text.
        assert meta["subject"][0]["name"] == 'Quote " inside'

    def test_search_requests_subject_field(self):
        from pyopds2_openlibrary import OpenLibraryDataProvider as P
        with patch("pyopds2_openlibrary._get") as mock_get:
            mock_get.return_value.json.return_value = {"docs": [], "numFound": 0}
            P.search(query="test", require_cover=False)
        assert "subject" in mock_get.call_args.kwargs["params"]["fields"]


# ---------------------------------------------------------------------------
# Issue #88 follow-up: provider version skew must not 500 the catalog.
# The deployed provider can lag the app's route code (e.g. missing
# fetch_language_counts); routes must degrade gracefully, not crash.
# ---------------------------------------------------------------------------

class TestProviderVersionSkew:
    def test_home_survives_missing_fetch_language_counts(self, mock_single_record):
        # Simulate an older provider where the method is absent.
        with patch.object(OpenLibraryDataProvider, "fetch_language_counts", None):
            resp = client.get("/")
        assert resp.status_code == 200
        assert resp.json().get("groups")

    def test_search_survives_missing_fetch_language_counts(self, mock_empty_search):
        with patch.object(OpenLibraryDataProvider, "fetch_language_counts", None):
            resp = client.get("/search?query=test")
        assert resp.status_code == 200

    def test_home_survives_fetch_language_counts_raising(self, mock_single_record):
        def boom(*a, **k):
            raise RuntimeError("upstream down")
        with patch.object(OpenLibraryDataProvider, "fetch_language_counts", staticmethod(boom)):
            resp = client.get("/")
        assert resp.status_code == 200


# ---------------------------------------------------------------------------
# Issue #38: 429 responses from OL must be captured in Sentry for visibility.
# ---------------------------------------------------------------------------

class TestRateLimitSentryCapture:
    """Verify that OL 429 responses are sent to Sentry as warning events."""

    def _make_429_error(self, url="https://openlibrary.org/search.json", retry_after="60"):
        """Build an httpx.HTTPStatusError for a 429 response."""
        request = httpx.Request("GET", url)
        response = httpx.Response(429, headers={"Retry-After": retry_after}, request=request)
        return httpx.HTTPStatusError("rate limited", request=request, response=response)

    def _sentry_patches(self, mock_capture):
        """Common sentry patches: new_scope as context manager + capture_message.

        Returns (scope_patch, capture_patch, mock_scope) so callers can assert
        on scope.set_extra / scope.fingerprint / scope.set_tag.
        """
        mock_scope = MagicMock()
        mock_scope.__enter__ = MagicMock(return_value=mock_scope)
        mock_scope.__exit__ = MagicMock(return_value=False)
        return (
            patch("app.routes.opds.sentry_sdk.new_scope", return_value=mock_scope),
            patch("app.routes.opds.sentry_sdk.capture_message", mock_capture),
            mock_scope,
        )

    def test_429_captured_as_sentry_warning(self):
        """When OL returns 429, sentry_sdk.capture_message is called at warning level."""
        exc_429 = self._make_429_error()
        mock_capture = MagicMock()
        scope_patch, capture_patch, _ = self._sentry_patches(mock_capture)
        with (
            patch("app.routes.opds.OpenLibraryDataProvider.search", side_effect=exc_429),
            patch("app.routes.opds.OpenLibraryDataProvider.fetch_language_counts", return_value={}),
            scope_patch,
            capture_patch,
        ):
            resp = client.get("/search?query=python")
        assert resp.status_code == 502  # 429 from OL surfaces as 502 UpstreamError
        mock_capture.assert_called_once()
        message, = mock_capture.call_args.args
        assert "rate-limited" in message.lower()
        assert mock_capture.call_args.kwargs.get("level") == "warning"

    def test_429_with_a_real_sentry_scope_is_502(self):
        """The scope calls must exist on the installed sentry-sdk, not just on a mock."""
        with (
            patch("app.routes.opds.OpenLibraryDataProvider.search", side_effect=self._make_429_error()),
            patch("app.routes.opds.OpenLibraryDataProvider.fetch_language_counts", return_value={}),
        ):
            resp = client.get("/search?query=python")
        assert resp.status_code == 502

    def test_non_429_errors_do_not_capture_sentry(self):
        """Non-rate-limit HTTP errors must NOT trigger a Sentry capture_message."""
        request = httpx.Request("GET", "https://openlibrary.org/search.json")
        response = httpx.Response(500, request=request)
        exc_500 = httpx.HTTPStatusError("server error", request=request, response=response)
        mock_capture = MagicMock()
        scope_patch, capture_patch, _ = self._sentry_patches(mock_capture)
        with (
            patch("app.routes.opds.OpenLibraryDataProvider.search", side_effect=exc_500),
            patch("app.routes.opds.OpenLibraryDataProvider.fetch_language_counts", return_value={}),
            scope_patch,
            capture_patch,
        ):
            resp = client.get("/search?query=python")
        assert resp.status_code == 502
        mock_capture.assert_not_called()

    def test_retry_after_header_value_in_sentry_extras(self):
        """Retry-After header value must appear in Sentry scope extras, not the message.

        The capture_message text is stable so all 429s group into one Sentry
        issue; the per-event Retry-After value lives in extras for analysis.
        """
        exc_429 = self._make_429_error(retry_after="120")
        mock_capture = MagicMock()
        scope_patch, capture_patch, mock_scope = self._sentry_patches(mock_capture)
        with (
            patch("app.routes.opds.OpenLibraryDataProvider.search", side_effect=exc_429),
            patch("app.routes.opds.OpenLibraryDataProvider.fetch_language_counts", return_value={}),
            scope_patch,
            capture_patch,
        ):
            client.get("/search?query=test")
        mock_capture.assert_called_once()
        mock_scope.set_extra.assert_any_call("retry_after", "120")
        assert mock_scope.fingerprint == ["ol-rate-limited"]
        mock_scope.set_tag.assert_any_call("ol_rate_limited", "true")

    def test_retry_after_header_absent_defaults_to_unknown(self):
        """When Retry-After is absent, extras must record 'unknown' as the value."""
        request = httpx.Request("GET", "https://openlibrary.org/search.json")
        response = httpx.Response(429, request=request)  # no Retry-After header
        exc_429 = httpx.HTTPStatusError("rate limited", request=request, response=response)
        mock_capture = MagicMock()
        scope_patch, capture_patch, mock_scope = self._sentry_patches(mock_capture)
        with (
            patch("app.routes.opds.OpenLibraryDataProvider.search", side_effect=exc_429),
            patch("app.routes.opds.OpenLibraryDataProvider.fetch_language_counts", return_value={}),
            scope_patch,
            capture_patch,
        ):
            client.get("/search?query=test")
        mock_capture.assert_called_once()
        mock_scope.set_extra.assert_any_call("retry_after", "unknown")


# ---------------------------------------------------------------------------
# language as a list: language=en,fr
# ---------------------------------------------------------------------------

class TestLanguageList:
    """The reader sends the languages it reads in, primary first; the feed
    canonicalises the spelling once and carries the list through every link."""

    @staticmethod
    def _seed_language_map():
        import pyopds2_openlibrary as m
        m._languages_map_cache = {"eng": "en", "fre": "fr", "ger": "de"}
        m._languages_names_cache = {"en": "English", "fr": "French", "de": "German"}
        m._languages_map_fetched_at = 9e18
        m._iso_to_marc_cache.clear()
        m._iso_to_marc_cache.update({"en": "eng", "fr": "fre", "de": "ger"})

    def test_home_hands_the_provider_the_canonical_list(self, mock_empty_search):
        client.get("/?language=EN,%20fr")
        assert all(call.kwargs["language"] == "en,fr" for call in mock_empty_search.call_args_list)

    def test_home_without_english_relaxes_the_groups(self, mock_empty_search):
        client.get("/?language=fr,de")
        assert all(call.kwargs["require_cover"] is False for call in mock_empty_search.call_args_list)
        assert all(call.kwargs["limit"] == 50 for call in mock_empty_search.call_args_list)

    def test_home_with_english_keeps_the_english_rules(self, mock_empty_search):
        client.get("/?language=en,fr")
        assert all(call.kwargs["require_cover"] is True for call in mock_empty_search.call_args_list)
        assert all(call.kwargs["limit"] == 25 for call in mock_empty_search.call_args_list)

    def test_search_hands_the_list_to_the_search_and_the_facets(self, mock_empty_search):
        with patch(BUILD_FACETS_PATCH_TARGET, create=True, return_value=[]) as build_facets:
            client.get("/search?query=x&language=EN,%20fr&mode=ebooks")
        assert mock_empty_search.call_args.kwargs["language"] == "en,fr"
        assert build_facets.call_args.kwargs["language"] == "en,fr"

    def test_search_pagination_keeps_every_filter(self):
        # pyopds2's own params know only query, limit, page and sort;
        # following ``next`` used to drop the rest.
        self._seed_language_map()
        with patch("pyopds2_openlibrary._get") as mock_get:
            mock_get.return_value.json.return_value = {
                "numFound": 100,
                "docs": [_make_record().model_dump()],
            }
            data = client.get(
                "/search?query=x&language=en,fr&mode=ebooks&media_type=ebook"
                "&access=print_disabled&limit=10&page=2"
            ).json()
        by_rel = {l["rel"]: unquote_plus(l["href"]) for l in data["links"] if isinstance(l.get("rel"), str)}
        for rel in ("first", "previous", "next", "last"):
            assert "language=en,fr" in by_rel[rel], rel
            assert "mode=ebooks" in by_rel[rel], rel
            assert "media_type=ebook" in by_rel[rel], rel
            assert "access=print_disabled" in by_rel[rel], rel
        assert "language:(eng OR fre)" in mock_get.call_args.kwargs["params"]["q"]
        assert mock_get.call_args.kwargs["params"]["lang"] == "en"

    def test_home_cache_key_is_the_same_for_every_spelling(self, mock_empty_search):
        rec = RecordingCacheBackend()
        fastapi_app.dependency_overrides[get_cache] = lambda: rec
        client.get("/?language=en,fr")
        client.get("/?language=EN,%20fr")
        client.get("/?language=fr,en")
        keys = [k for k, _ in rec.cached_calls if k.startswith("opds:home:")]
        assert len(keys) == 3
        assert keys[0] == keys[1]
        assert keys[2] != keys[0]

    def test_author_links_carry_the_list(self, mock_single_record):
        with patch(FETCH_AUTHOR_INFO_PATCH_TARGET, return_value=_author_info("Author", None)):
            data = client.get("/authors/OL1234A/books?language=en,fr&page=2").json()
        by_rel = {l["rel"]: unquote_plus(l["href"]) for l in data["links"] if isinstance(l.get("rel"), str)}
        for rel in ("self", "first", "previous"):
            assert "language=en,fr" in by_rel[rel], rel

    def test_search_template_takes_the_languages_and_a_page_size(self, mock_empty_search):
        with patch(FETCH_AUTHOR_INFO_PATCH_TARGET, return_value=_author_info("Author", None)):
            for path in ("/search?query=x", "/authors/OL1234A"):
                data = client.get(path).json()
                search = next(l for l in data["links"] if l.get("rel") == "search")
                assert search["href"].endswith("/search{?query,language,mode,media_type,limit}"), path
                assert search["templated"] is True, path


# ---------------------------------------------------------------------------
# mode and media_type as lists: mode=ebooks,open_access
# ---------------------------------------------------------------------------

class TestFacetLists:
    """The reader renders Availability and Media Type as checkboxes; the feed
    takes the ticked values as a list, one spelling of it everywhere."""

    def test_search_hands_the_canonical_lists_on(self, mock_empty_search):
        with patch(BUILD_FACETS_PATCH_TARGET, create=True, return_value=[]) as build_facets:
            client.get("/search?query=x&mode=open_access,%20EBOOKS&media_type=audiobook,ebook")
        assert mock_empty_search.call_args.kwargs["facets"] == {"mode": "open_access,ebooks"}
        assert mock_empty_search.call_args.kwargs["media_type"] == "ebook,audiobook"
        assert build_facets.call_args.kwargs["mode"] == "open_access,ebooks"

    def test_home_cache_key_is_the_same_for_every_spelling(self, mock_empty_search):
        rec = RecordingCacheBackend()
        fastapi_app.dependency_overrides[get_cache] = lambda: rec
        client.get("/?mode=ebooks,open_access")
        client.get("/?mode=open_access,ebooks")
        keys = [k for k, _ in rec.cached_calls if k.startswith("opds:home:")]
        assert len(keys) == 2
        assert keys[0] == keys[1]


# ---------------------------------------------------------------------------
# Link relations
# ---------------------------------------------------------------------------

REL_AVAILABILITY = "https://openlibrary.org/opds/rel/facet/availability"
REL_ACCESS = "https://openlibrary.org/opds/rel/facet/access"

# The groups in order, by title and relation.
FACET_RELS = [
    ("Access", REL_AVAILABILITY),
    ("Language", "https://openlibrary.org/opds/rel/facet/language"),
    ("Format", "https://openlibrary.org/opds/rel/facet/media-type"),
    ("Accessibility", REL_ACCESS),
]
REL_SORT_POPULAR = "http://opds-spec.org/sort/popular"


def _group(facets, rel):
    """The facet group whose options carry ``rel``: a group is told by its
    relation, not its title."""
    return next((g for g in facets if any(has_rel(l, rel) for l in g["links"])), None)


def _assert_facet_rels(facets):
    """Every option link carries its group's relation; the applied one
    ``["self", <relation>]``; nothing carries another group's."""
    assert [g["metadata"]["title"] for g in facets] == [title for title, _ in FACET_RELS]
    for group, (_, rel) in zip(facets, FACET_RELS):
        for link in group["links"]:
            rels = link["rel"] if isinstance(link["rel"], list) else [link["rel"]]
            assert [r for r in rels if r != "self"] == [rel], link
        applied = [l for l in group["links"] if has_rel(l, "self")]
        assert len(applied) == 1, group["metadata"]["title"]
        assert applied[0]["rel"] == ["self", rel]


class TestLinkRels:
    """The relations the feed emits so a client selects by kind, not title."""

    def test_search_facet_links_carry_their_group_rel(self, mock_empty_search):
        with patch(BUILD_FACETS_PATCH_TARGET, _REAL_BUILD_FACETS):
            data = client.get("/search?query=test&mode=ebooks&access=print_disabled").json()
        _assert_facet_rels(data["facets"])

    def test_home_facet_links_carry_their_group_rel(self, mock_single_record):
        with patch(BUILD_HOME_FACETS_PATCH_TARGET, _REAL_BUILD_HOME_FACETS):
            data = client.get("/?media_type=audiobook").json()
        _assert_facet_rels(data["facets"])

    def test_author_facet_links_carry_their_group_rel(self):
        record = _make_record()
        with patch(FETCH_AUTHOR_INFO_PATCH_TARGET, return_value=_author_info("Author", None)), \
             patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[record], total=1)):
            data = client.get("/authors/OL1234A/books?mode=ebooks").json()
        _assert_facet_rels(data["facets"])

    def test_the_rels_do_not_follow_the_base_url(self, mock_empty_search):
        with patch(BUILD_FACETS_PATCH_TARGET, _REAL_BUILD_FACETS), \
             patch("app.routes.opds.OPDS_BASE_URL", "http://localhost:8090"):
            data = client.get("/search?query=test").json()
        self_link = next(l for l in data["links"] if has_rel(l, "self"))
        assert self_link["href"].startswith("http://localhost:8090/")
        _assert_facet_rels(data["facets"])

    def test_only_the_trending_carousel_carries_sort_popular(self, mock_single_record):
        data = client.get("/").json()
        groups = _carousels(data)
        assert groups, "no carousels"
        trending = [g for g in groups if g["metadata"]["title"] == "Trending Books"]
        assert len(trending) == 1
        for group in groups:
            self_link = next(l for l in group["links"] if has_rel(l, "self"))
            if group is trending[0]:
                assert self_link["rel"] == ["self", REL_SORT_POPULAR]
            else:
                assert self_link["rel"] == "self", group["metadata"]["title"]

    def test_the_trending_rel_is_the_registered_one(self):
        assert REL_SORT_POPULAR == "http://opds-spec.org/sort/popular"


class TestRelRoute:
    """The feed's own relations resolve to the page documenting them."""

    def test_each_facet_rel_resolves_to_html(self):
        for rel in (rel for _, rel in FACET_RELS):
            path = rel.removeprefix("https://openlibrary.org/opds")
            r = client.get(path)
            assert r.status_code == 200, rel
            assert r.headers["content-type"].startswith("text/html")
            assert rel in r.text

    def test_the_page_anchors_each_relation(self):
        r = client.get("/rel/facet/media-type")
        assert 'id="facet-media-type"' in r.text
        assert 'id="facet-availability"' in r.text

    def test_the_index_lists_them_all(self):
        for path in ("/rel", "/rel/"):
            r = client.get(path)
            assert r.status_code == 200
            assert all(rel in r.text for rel in (rel for _, rel in FACET_RELS))

    def test_a_relation_never_coined_is_404(self):
        r = client.get("/rel/facet/colour")
        assert r.status_code == 404
        assert "colour" in r.json()["detail"]
        assert client.get("/rel/carousel/trending").status_code == 404

    def test_a_trailing_slash_still_resolves(self):
        assert client.get("/rel/facet/access/").status_code == 200

    def test_the_genre_authors_rel_resolves(self):
        r = client.get("/rel/genre/authors")
        assert r.status_code == 200
        assert 'id="genre-authors"' in r.text

    def test_the_authors_books_rel_resolves(self):
        r = client.get("/rel/authors/books")
        assert r.status_code == 200
        assert 'id="authors-books"' in r.text

    def test_the_all_rel_resolves(self):
        from pyopds2_openlibrary import REL_ALL

        r = client.get(REL_ALL.removeprefix("https://openlibrary.org/opds"))
        assert r.status_code == 200
        assert 'id="all"' in r.text

    def test_the_genre_scheme_resolves_too(self):
        from pyopds2_openlibrary import SCHEME_GENRE

        r = client.get(SCHEME_GENRE.removeprefix("https://openlibrary.org/opds"))
        assert r.status_code == 200
        assert 'id="genre"' in r.text


# ---------------------------------------------------------------------------
# /genres/authors
# ---------------------------------------------------------------------------

FETCH_GENRE_AUTHORS_PATCH_TARGET = "app.routes.opds.fetch_genre_authors"


class TestGenreAuthors:
    @staticmethod
    def _authors(prefix, n):
        from pyopds2_openlibrary import GenreAuthor
        return [GenreAuthor(f"OL{prefix}{i}A", f"{prefix}{i}", 100 - i, 2) for i in range(n)]

    def _get(self, path, by_genre):
        def fake(subject, language=None):
            return by_genre[subject["code"]]
        with patch(FETCH_GENRE_AUTHORS_PATCH_TARGET, side_effect=fake) as mock_fetch:
            resp = client.get(path)
        return resp, mock_fetch

    def test_each_author_is_a_link_to_their_page_with_a_portrait(self):
        resp, _ = self._get("/genres/authors?genre=fantasy", {"fantasy": self._authors("1", 2)})
        assert resp.status_code == 200
        assert "application/opds+json" in resp.headers["content-type"]
        first = resp.json()["navigation"][0]
        assert first["title"] == "10"
        assert first["rel"] == "author"
        assert first["href"].endswith("/authors/OL10A")
        assert first["properties"]["portrait"] == {
            "href": "https://covers.openlibrary.org/a/olid/OL10A-L.jpg?default=false",
            "type": "image/jpeg",
            "rel": "https://openlibrary.org/opds/rel/portrait",
        }

    def test_the_genres_are_taken_in_turn_and_cut_at_twelve(self):
        resp, _ = self._get(
            "/genres/authors?genre=fantasy,crime",
            {"fantasy": self._authors("1", 10), "crime": self._authors("2", 10)},
        )
        titles = [n["title"] for n in resp.json()["navigation"]]
        assert titles[:4] == ["10", "20", "11", "21"]
        assert len(titles) == 12

    def test_each_page_links_the_next_while_there_are_more(self):
        by_genre = {"fantasy": self._authors("1", 30)}
        first, _ = self._get("/genres/authors?genre=fantasy", by_genre)
        links = {l["rel"]: l["href"] for l in first.json()["links"]}
        assert links["next"].endswith("/genres/authors?genre=fantasy&page=2")
        assert "previous" not in links

        second, _ = self._get("/genres/authors?genre=fantasy&page=2", by_genre)
        assert [n["title"] for n in second.json()["navigation"]][:2] == ["112", "113"]
        links = {l["rel"]: l["href"] for l in second.json()["links"]}
        assert links["self"].endswith("&page=2")
        assert links["next"].endswith("&page=3")

        last, _ = self._get("/genres/authors?genre=fantasy&page=3", by_genre)
        assert len(last.json()["navigation"]) == 6
        assert "next" not in {l["rel"] for l in last.json()["links"]}

    def test_a_page_past_the_end_is_empty(self):
        resp, _ = self._get("/genres/authors?genre=fantasy&page=9", {"fantasy": self._authors("1", 3)})
        assert resp.status_code == 200
        assert resp.json().get("navigation", []) == []
        assert "next" not in {l["rel"] for l in resp.json()["links"]}

    def test_the_languages_reach_the_search_and_the_author_pages(self):
        resp, mock_fetch = self._get("/genres/authors?genre=romance&language=EN,fr", {"romance": self._authors("1", 1)})
        assert mock_fetch.call_args.kwargs["language"] == "en,fr"
        assert resp.json()["navigation"][0]["href"].endswith("/authors/OL10A?language=en%2Cfr")
        [self_link] = [l for l in resp.json()["links"] if l["rel"] == "self"]
        assert self_link["href"].endswith("/genres/authors?genre=romance&language=en%2Cfr")

    def test_an_unknown_genre_is_400(self):
        resp, mock_fetch = self._get("/genres/authors?genre=fantasy,westerns", {"fantasy": []})
        assert resp.status_code == 400
        assert not mock_fetch.called

    def test_no_genre_is_an_error(self):
        assert client.get("/genres/authors").status_code == 422
        assert client.get("/genres/authors?genre=").status_code == 400

    def test_a_genre_with_no_authors_answers_none(self):
        resp, _ = self._get("/genres/authors?genre=cooking", {"cooking": []})
        assert resp.status_code == 200
        assert resp.json().get("navigation", []) == []

    def test_an_upstream_failure_is_answered_as_one(self):
        request = httpx.Request("GET", "https://openlibrary.org/search.json")
        error = httpx.HTTPStatusError("boom", request=request, response=httpx.Response(500, request=request))
        with patch(FETCH_GENRE_AUTHORS_PATCH_TARGET, side_effect=error):
            resp = client.get("/genres/authors?genre=fantasy")
        assert resp.status_code >= 500

    def test_a_crawl_that_holds_every_author_slot_does_not_stop_it(self, monkeypatch):
        import asyncio
        monkeypatch.setattr(opds_module, "_author_slots", asyncio.Semaphore(0))
        monkeypatch.setattr(opds_module, "AUTHOR_SLOT_WAIT_SECONDS", 0.01)
        resp, mock_fetch = self._get("/genres/authors?genre=fantasy", {"fantasy": self._authors("1", 2)})
        assert resp.status_code == 200
        assert mock_fetch.called

    def test_the_route_reads_what_the_warmer_wrote(self):
        import asyncio
        from pyopds2_openlibrary import READING_INTERESTS

        class ReadingStore(StoreCacheBackend):
            async def cached(self, key, ttl, fetch, is_valid=None):
                if key not in self.store:
                    self.store[key] = await fetch()
                return self.store[key]

        store = ReadingStore()
        code = READING_INTERESTS[0]["code"]
        by_genre = {s["code"]: self._authors("1", 2) for s in READING_INTERESTS}
        with patch(FETCH_GENRE_AUTHORS_PATCH_TARGET, side_effect=lambda subject, language=None: by_genre[subject["code"]]):
            asyncio.run(opds_module.warm_genre_authors(store))
        fastapi_app.dependency_overrides[get_cache] = lambda: store
        resp, mock_fetch = self._get(f"/genres/authors?genre={code}&language=en", {})
        assert resp.status_code == 200
        assert not mock_fetch.called
        assert [n["title"] for n in resp.json()["navigation"]] == ["10", "11"]

    def test_a_miss_with_every_genre_authors_slot_held_is_503(self, monkeypatch):
        import asyncio
        monkeypatch.setattr(opds_module, "_genre_authors_slots", asyncio.Semaphore(0))
        monkeypatch.setattr(opds_module, "AUTHOR_SLOT_WAIT_SECONDS", 0.01)
        resp, mock_fetch = self._get("/genres/authors?genre=fantasy", {"fantasy": []})
        assert resp.status_code == 503
        assert resp.headers["Retry-After"] == "5"
        assert not mock_fetch.called


class TestGenreAuthorsWarmer:
    @staticmethod
    def _pass(store, fail=()):
        import asyncio
        asked: list[tuple[str, str | None]] = []

        def fake(subject, language=None):
            asked.append((subject["code"], language))
            if subject["code"] in fail:
                raise RuntimeError("upstream down")
            return []

        with patch(FETCH_GENRE_AUTHORS_PATCH_TARGET, side_effect=fake):
            fetched = asyncio.run(opds_module.warm_genre_authors(store))
        return fetched, asked

    def test_a_pass_fetches_each_reading_interest_in_english(self):
        from pyopds2_openlibrary import READING_INTERESTS
        store = StoreCacheBackend()
        fetched, asked = self._pass(store)
        assert fetched == len(READING_INTERESTS)
        assert asked == [(s["code"], "en") for s in READING_INTERESTS]
        assert all(opds_module._genre_authors_key(s["code"], "en") in store.store for s in READING_INTERESTS)

    def test_a_fresh_entry_is_not_fetched_again(self):
        store = StoreCacheBackend()
        self._pass(store)
        assert self._pass(store) == (0, [])

    def test_an_old_entry_is_fetched_again_before_it_expires(self, monkeypatch):
        import time
        from app import cache as cache_module
        from pyopds2_openlibrary import READING_INTERESTS
        assert opds_module.GENRE_AUTHORS_WARM_AGE_SECONDS + opds_module.GENRE_AUTHORS_WARM_INTERVAL_SECONDS \
            < cache_module.TTL_GENRE_AUTHORS_SECONDS
        store = StoreCacheBackend()
        self._pass(store)
        later = time.time() + opds_module.GENRE_AUTHORS_WARM_AGE_SECONDS + 1
        monkeypatch.setattr(opds_module.time, "time", lambda: later)
        fetched, _ = self._pass(store)
        assert fetched == len(READING_INTERESTS)

    def test_an_entry_the_route_wrote_without_a_time_is_fetched_again(self):
        from pyopds2_openlibrary import READING_INTERESTS
        store = StoreCacheBackend()
        code = READING_INTERESTS[0]["code"]
        self._pass(store)
        store.store[opds_module._genre_authors_key(code, "en")] = {"authors": []}
        assert self._pass(store) == (1, [(code, "en")])

    def test_a_genre_that_fails_is_tried_on_the_next_pass(self):
        from pyopds2_openlibrary import READING_INTERESTS
        store = StoreCacheBackend()
        code = READING_INTERESTS[0]["code"]
        fetched, _ = self._pass(store, fail={code})
        assert fetched == len(READING_INTERESTS) - 1
        assert self._pass(store) == (1, [(code, "en")])


# ---------------------------------------------------------------------------
# /authors/books
# ---------------------------------------------------------------------------

class TestAuthorsBooks:
    def _get(self, path, facets=None):
        with patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[_make_record()], total=1)) as mock_search, \
             patch(BUILD_FACETS_PATCH_TARGET, create=True, return_value=facets or []):
            resp = client.get(path)
        return resp, mock_search

    def test_asks_for_the_authors_books_the_most_read_first(self):
        resp, mock_search = self._get("/authors/books?author=OL2A,OL1A&language=en,fr&limit=13")
        assert resp.status_code == 200
        assert "application/opds+json" in resp.headers["content-type"]
        kwargs = mock_search.call_args.kwargs
        assert kwargs["query"] == "author_key:(OL1A OR OL2A)"
        assert kwargs["sort"] == "readinglog,editions"
        assert kwargs["limit"] == 13
        assert kwargs["language"] == "en,fr"
        assert len(resp.json()["publications"]) == 1

    def test_one_set_of_authors_is_one_feed_in_any_order(self):
        rec = RecordingCacheBackend()
        fastapi_app.dependency_overrides[get_cache] = lambda: rec
        first, _ = self._get("/authors/books?author=OL10A,OL9A")
        second, _ = self._get("/authors/books?author=OL9A,OL10A,OL9A")
        [(a, _), (b, _)] = [(k, t) for k, t in rec.cached_calls if k.startswith("opds:search_answer:")]
        assert a == b
        selfs = [[l["href"] for l in r.json()["links"] if l["rel"] == "self"][0] for r in (first, second)]
        assert selfs[0] == selfs[1]
        assert selfs[0].endswith("/authors/books?author=OL9A%2COL10A")

    def test_the_title_is_the_clients(self):
        resp, mock_search = self._get("/authors/books?author=OL1A&title=From+authors+you+follow")
        assert resp.json()["metadata"]["title"] == "From authors you follow"
        self_href = [l["href"] for l in resp.json()["links"] if l["rel"] == "self"][0]
        assert "title=From+authors+you+follow" in self_href

    def test_a_filter_stays_on_the_feed(self):
        query = "author_key:(OL1A OR OL2A)"
        facets = [{
            "metadata": {"title": "Format"},
            "links": [
                {"href": f"http://testserver/search?{urlencode({'query': query, 'sort': 'readinglog,editions', 'media_type': 'audiobook', 'title': 'T'})}"},
                {"href": "http://testserver/search?query=other&sort=trending"},
            ],
        }]
        resp, _ = self._get("/authors/books?author=OL1A,OL2A&title=T", facets=facets)
        links = resp.json()["facets"][0]["links"]
        assert links[0]["href"] == "http://testserver/authors/books?author=OL1A%2COL2A&media_type=audiobook&title=T"
        assert links[1]["href"] == "http://testserver/search?query=other&sort=trending"

    @pytest.mark.parametrize("author", ["", "OL1W", "OL1A,books", ",".join(f"OL{i}A" for i in range(11))])
    def test_refuses_what_is_not_a_few_author_keys(self, author):
        resp, mock_search = self._get(f"/authors/books?author={author}")
        assert resp.status_code == 400
        assert not mock_search.called

    def test_an_author_page_is_still_an_author_page(self):
        with patch(FETCH_AUTHOR_INFO_PATCH_TARGET, return_value=_author_info("A", "B")), \
             patch(SEARCH_PATCH_TARGET, return_value=_make_search_response(records=[_make_record()], total=1)):
            assert client.get("/authors/OL1A").status_code == 200
