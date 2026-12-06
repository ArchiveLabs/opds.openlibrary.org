# Link relations

Every link in this feed carries a `rel`, one relation or a list of them,
saying what kind of link it is: `self`, `next`, `search`, or one of OPDS's
own such as `http://opds-spec.org/acquisition/borrow`. The values come from
the [IANA link relations registry](https://www.iana.org/assignments/link-relations/)
or the [OPDS registry](https://specs.opds.io/). Where neither has a word for
what a link is, [RFC 8288](https://www.rfc-editor.org/rfc/rfc8288#section-2.1.2)
lets a feed coin an extension relation: a URL it controls, which resolves to
the page that documents it. This page is that for
`https://openlibrary.org/opds/rel/…`.

The strings are fixed. A relation names a kind of link, so it is the same on
every deployment of the feed, whatever base URL the feed is served from.
A `rel` may be a single string or a list, so check for membership rather than
equality: `has_rel` in pyopds2 does that, as does `hasRel` in the reader.

## Facet groups

A facet group ([OPDS 2.0 §2.4](https://drafts.opds.io/opds-2.0#24-facets))
is a collection with a title and option links; the applied option carries
`self`. The title is for people and may one day be translated; the relation
is for clients. Every option link in a group carries the group's relation,
the applied option as `["self", <relation>]`, so a client finds the
availability picker by relation whatever its title says. The options' own
identity stays the query parameter and value in their href.

### facet/availability

`https://openlibrary.org/opds/rel/facet/availability`

The group titled Access. Its options set `mode`: `everything`, the
option with no `mode`, applies no availability filter; `ebooks` keeps books
that can be borrowed or read for free; `open_access` keeps books free to read;
`buyable`, on search pages only, keeps books that can be bought. Several
may be applied as a comma-separated list, and then every listed option
carries `self`.

### facet/language

`https://openlibrary.org/opds/rel/facet/language`

The group titled Language. Its options set `language`, ISO 639-1 codes,
comma-separated with the reader's preferred language first. The option with
no `language` applies no language filter. The links stay single-select: a
selection of several languages marks no option `self`.

### facet/media-type

`https://openlibrary.org/opds/rel/facet/media-type`

The group titled Format. Its options set `media_type`: `ebook`,
`audiobook`, or both comma-separated; the option with no `media_type` keeps
both.

### facet/access

`https://openlibrary.org/opds/rel/facet/access`

The group titled Accessibility. Its options set `access`: `general`, the option
with no `access`, hides print-disabled-only books; `print_disabled` shows
them beside all the other books, for a reader with print-disability access.
To show only the print-disabled books, add `mode=print_disabled`.

### facet/sort

`https://openlibrary.org/opds/rel/facet/sort`

The group titled Sort, offered on a search page opened in an order (one
with `sort`): a shelf or a genre, but not the Trending Books shelf, and not
a search for words, whose order is relevance. Its options set `sort`:
`trending` (Trending), `new` (Recent) and `title` (Title). The applied
option is the order `sort` leads with. An order OPDS has a relation for
carries it beside the group's: Trending
`http://opds-spec.org/sort/popular`, Recent `http://opds-spec.org/sort/new`.

## Carousels

A feed's `groups` are its carousels, each a collection with a `self` link
to the feed it is the first page of. Besides `self`, a carousel's self link
may carry a relation saying what the carousel is. The home feed's Trending
Books carousel and the author page's Popular books carousel both carry the
registered `http://opds-spec.org/sort/popular`, so a client finds the
popular carousel of any feed by relation. A carousel that needs a relation
of its own will be coined under `https://openlibrary.org/opds/rel/` and
documented here.

## Author pages

An author page, `/authors/<olid>`, is the feed about an author. Its
`metadata.title` is the author's name, `metadata.subtitle` the one-line
summary openlibrary.org shows under their portrait (the English
description of the author's Wikidata item, e.g. "French philosopher,
author, and journalist (1913–1960)") and `metadata.description` their
full biography from the Open Library author record, all three fields of
the Readium Web Publication Manifest metadata that OPDS 2.0's feed
metadata reuses. Either text is absent when its source has none: an
author without a Wikidata description has no subtitle, one without a
biography no description. The feed's `links` carry `alternate` to the
author's page on openlibrary.org, and every book's author contributor
links to the page twice with `rel` `author`: the HTML page as
`text/html`, this feed as `application/opds+json`. The page has the
Popular books carousel, the author's best-rated books, and lists no
books itself: its one `navigation` entry, titled "All <name>'s books"
and carrying the registered relation `subsection`, leads to
`/authors/<olid>/books`, the paginated feed of all the author's books
with its facets and sorts. The carousel's self link is that feed with
`sort=rating`, and the feed's `up` link (also registered) leads back to
the author page. Filters given to the page (`mode`, `language`,
`media_type`, `access`) narrow the carousel and are carried into both
links.

### portrait

`https://openlibrary.org/opds/rel/portrait`

A picture of the person a feed is about. OPDS 2.0 gives a publication an
`images` collection; its feed schema admits the same collection on a feed,
and this relation on an entry says the image is the person's portrait
rather than a cover or a banner. On an author page it is the author's photo
at `https://covers.openlibrary.org/a/id/<photo>-L.jpg`, with `width` and
`height` the pixel size of that file when it is known.

The same relation pictures an author wherever a publication names them:
each author contributor with a page of their own carries, beside its two
`author` links, a link with this `rel` to
`https://covers.openlibrary.org/a/olid/<olid>-L.jpg?default=false`, of
type `image/jpeg` and with no size. It is addressed by the author's id, so
a search result pictures its authors without a request per author, and
answers 404 for an author with no photo rather than a blank image.

## Genres

The front page's navigation is the catalogue's genres, its seventeen browsing
categories, one link each to the category's feed. Each link's `properties`
say its `code` (`fantasy`), the category's own name, and the `icon` a
client draws it with (`browse-fantasy`).

A category's feed is `/search?sort=trending&category=<code>`, and one of
its subcategories' `/search?sort=trending&category=<code>&subcategory=<code>`.
The catalogue makes the query from the codes, and titles both with the
category's name. A non-fiction category (History, Science and learning and
the others) leaves out the books tagged as fiction, except in Poetry and
Theater under Arts. Their `navigation` is All (the whole category, marked
`all`) and the category's subcategories, the one shown marked `rel="self"`,
each keeping the page's order, filter and languages. A category with no
subcategories (Classics) has no navigation.

### all

`https://openlibrary.org/opds/rel/all`

The navigation entry that is the whole of what the other entries narrow: a
category's All, beside its subcategories. On the category's own feed it is
also `self`, so its `rel` is `["self", "https://openlibrary.org/opds/rel/all"]`.
A client may leave this entry out and draw the others as choices with none
chosen; when the reader unchooses the one chosen, it opens this entry's
`href`.

### reading-interest

`https://openlibrary.org/opds/rel/reading-interest`

The front page's groups start with one titled Reading interests, whose
`navigation` is the 26 interests a client asks a new reader to pick, each
marked with this relation. An interest leads to one category's feed, or to
one subcategory's (True crime to Crime and thrillers' True crime). Its
`properties` say its `code` (`true-crime`), what `genre/authors` takes, and
the `icon` a client draws it with (`interest-true-crime`).

### genre/authors

`https://openlibrary.org/opds/rel/genre/authors`

On the front page, a templated link to the authors the readers of some
genres read: `/genres/authors{?genre,language}`, where `genre` is one or
more reading interest codes (or category codes), comma-separated, and
`language` the reader's languages as
everywhere else. It answers a feed whose `navigation` is one entry per
author, `rel="author"`, linking the author's page, with the author's
portrait in `properties.portrait` (a link of the `portrait` relation, which
answers 404 for an author with no photo). They are the authors of each
genre's most-read books that can be had, ranked by the reading-log entries
of their books there, the genres taken in turn, twelve a page unless
`limit` says otherwise, each page linking the next (`rel="next"`) while
there are more. What a client offers a new reader to follow.

### authors/books

`https://openlibrary.org/opds/rel/authors/books`

On the front page, a templated link to the books of some authors together:
`/authors/books{?author,language,limit,title}`, where `author` is one to
ten author keys (`OL23919A`), comma-separated, `language` the reader's
languages as everywhere else, `limit` how many books a page, and `title`
the feed's title. It answers a feed of their books that can be had, the
most read first, the number of editions breaking a tie
(`sort=readinglog,editions`), paged with `rel="next"` and
faceted as a search is. The keys are a set: their order does not change
the feed. What a client shows from the authors a reader follows.

## Subject schemes

A publication's `metadata.subject` is a list of subject objects
([Readium Web Publication Manifest](https://readium.org/webpub-manifest/contexts/default/#subjects)),
each with a `name` and a link to the feed of books under it. Open Library's
subjects are free text from the catalogue record and carry no `scheme`.
Two are not.

### genre

`https://openlibrary.org/opds/rel/genre`

The subject whose `scheme` is this URL is the work's genre: the one of the
catalogue's browsing categories (the front page's navigation) that the most of its
subjects name. It comes first in the list, its `code` is the genre's code
(`sci-fi`), the one the front page's genre link says, and its link is that genre's feed, the same one the
work's "Popular in" related feed points at. A work in no genre has no such
subject. Not a link relation, but coined here all the same, so that the
scheme a client finds can be opened.

### interest

`https://openlibrary.org/opds/rel/interest`

The subject whose `scheme` is this URL is the reading interest the work
counts for: the most specific of the front page's Reading interests that
its subjects match, an interest that is a subcategory before one that is a
whole category (a fantasy romance is Fantasy romance, not Fantasy or
Romance). It comes after the genre, its `code` is the interest's code
(`fantasy-romance`), and its link is the interest's feed. A work in no
interest has no such subject. What a client counts a reader's library by,
in the words of the interests it asks them to pick.

## A work's editions

A work lists only the best edition under each language and access tier as
its `alternate` links (see [edition](#edition) below). It links all of them
with this relation.

### editions

`https://openlibrary.org/opds/rel/editions`

On a work, a link of type `application/opds+json` to
`/works/<olid>/editions`: a feed of every edition of the work in the
reader's languages that is free, lent or for sale. The link carries the
same `language` and `media_type` as the work's own `self` link. Each
publication of the feed is the work leading with one edition: its `self`
link is `/works/<olid>?edition=<OL…M>`, and its `alternate` links are that
edition's offers, with the [edition](#edition) hint. The order is free,
then a loan that can be taken now, then for sale (cheapest first), then a
loan that is checked out. The feed is paged with `rel="next"` and `rel="previous"`, and
`metadata.numberOfItems` is the number of editions.

## Link properties

A link's `properties` object is open for extension (Readium Web Publication
Manifest, link schema), and OPDS hangs `price`, `availability`,
`indirectAcquisition` and `authenticate` there. This feed adds one.

### edition

On a work's `rel="alternate"` link of type `application/opds-publication+json`
— one per edition of the work, best offer first — `properties.edition` is a
hint of what the link points at, so a client can list the editions without
fetching any of them. The document behind the link is the truth; the hint
is a summary of it, and may say less.

| Field | Meaning |
|---|---|
| `key` | The Open Library edition, `OL…M` |
| `@type` | `http://schema.org/Book` or `http://schema.org/Audiobook` |
| `author` | The work's author names |
| `published` | The year the printing came out, as an ISO date: `2010-01-01` |
| `language` | ISO 639-1 codes |
| `cover` | An image link: `href`, `type`, `width`, `height` (the `-M` rendition) |
| `distributor` | Who makes the offer, as a reader would read it: `Internet Archive`, `Standard Ebooks`, … |
| `offer` | `rel`, one of `http://opds-spec.org/acquisition/open-access`, `…/borrow`, `…/buy`; with OPDS's own `price` (`{value, currency}`) for a sale and `availability` (`{state}`) for a loan when known |

Every field but `offer` may be absent. A client that does not know the
property fetches the link, as it would any other.
