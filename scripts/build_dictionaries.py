#!/usr/bin/env python3
"""Build the reader app's offline dictionaries: one small SQLite file per
language, and ``index.json``, which lists them.

The reader app on Android shows a definition when the reader selects a word
in a book. It downloads the dictionary of each of the reader's reading
languages, so a lookup works with no network. The files are too large for
git and for the image, so they live in an archive.org item, and
``GET /dictionaries/<file>`` on this service redirects there (see
``app/routes/dictionaries.py``). Run this script by hand from time to time,
then upload the output directory to that item:

    python3 scripts/build_dictionaries.py --out build/dictionaries
    ia upload openlibrary-reader-dictionaries build/dictionaries/*

The sources:

- **English** comes from Princeton WordNet 3.1 (about 85,000 words, a 6 MB
  download). The words are the ones the app's online lookup (dict.org's
  WordNet) gave before.
- **Every other language** comes from English Wiktionary, as extracted by
  wiktextract (kaikki.org): the definitions are in English. The extract is
  one 3 GB gzipped JSON Lines file, read as a stream and never kept. A
  language gets a file only when it has at least ``--min-words`` words
  (5,000 by default). Wiktionary has one Serbo-Croatian (``sh``), which is
  written once for each of ``sr``, ``hr`` and ``bs``.

A file keeps only what the app's card shows: the word, its part of speech,
each definition with one short example, and the inflected forms that point
at a word ("aimait" to "aimer"). A word of more than one word ("pomme de
terre") and a proper name are left out: the app looks up one word, never a
phrase. A file is about 8 MB gzipped for a large language (French, German),
and less than 1 MB for most.

The file's tables (format 1)::

    meta(key, value)          format, language, source, license, built
    word(id, word, key)       key: the word lower-cased, ’ written '
    sense(word, pos, gloss, example)   in the source's order (rowid)
    form(form, base)          form: a key; base: a word id

``index.json`` lists each file under its ISO 639-1 code, with its size and
its SHA-256. The app downloads a file again only when its SHA-256 changes.
The gzip header has no timestamp, so a build with no change upstream gives
the same SHA-256. Stdlib only, so it runs outside the app's venv.
"""
from __future__ import annotations

import argparse
import datetime
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path
from typing import IO, Iterable, Iterator, NamedTuple

WIKTIONARY_URL = "https://kaikki.org/dictionary/raw-wiktextract-data.jsonl.gz"
WORDNET_URL = "https://wordnetcode.princeton.edu/wn3.1.dict.tar.gz"
USER_AGENT = "opds.openlibrary.org dictionaries build (opds@openlibrary.org)"
FORMAT = 1
MIN_WORDS = 5000
MAX_EXAMPLE = 200

WIKTIONARY_SOURCE = "Wiktionary"
WIKTIONARY_LICENSE = (
    "CC BY-SA 4.0. From English Wiktionary (https://en.wiktionary.org), by its "
    "contributors, as extracted by wiktextract (https://kaikki.org)."
)
WORDNET_SOURCE = "WordNet"
WORDNET_LICENSE = (
    "WordNet 3.1 Copyright 2011 by Princeton University. All rights reserved. "
    "Permission to use, copy, modify and distribute this software and database "
    "and its documentation for any purpose and without fee or royalty is hereby "
    "granted, provided that you agree to comply with the following copyright "
    "notice and statements, including the disclaimer, and that the same appear "
    "on ALL copies of the software, database and documentation, including "
    "modifications that you make for internal use or for distribution. "
    "THIS SOFTWARE AND DATABASE IS PROVIDED \"AS IS\" AND PRINCETON UNIVERSITY "
    "MAKES NO REPRESENTATIONS OR WARRANTIES, EXPRESS OR IMPLIED. "
    "https://wordnet.princeton.edu/license-and-commercial-use"
)

# Wiktionary's one Serbo-Croatian, and the reading languages it serves.
ALIASES = {"sh": ("sr", "hr", "bs")}
# Parts of speech the app never looks up: one word cannot select them.
SKIPPED_POS = {"name", "phrase", "prep_phrase", "proverb", "character", "symbol"}
WORDNET_POS = {"noun": "noun", "verb": "verb", "adj": "adj", "adv": "adv"}


def key_of(word: str) -> str:
    """The form a lookup matches on: lower-cased, with the curly apostrophe
    that books print written as the straight one that Wiktionary uses. The
    app's ``DictionaryLookup.keyOf`` must agree."""
    return word.replace("\u2019", "'").lower()


class Entry(NamedTuple):
    """One entry of the extract, reduced to what a file keeps."""

    lang: str
    word: str
    pos: str
    senses: tuple[tuple[str, str | None], ...]
    bases: tuple[str, ...]


def parse_entry(raw: dict) -> Entry | None:
    """An entry the app can look up, or None. A sense that says the word is
    a form of another ("plural of maison") gives a base, not a gloss."""
    lang = raw.get("lang_code")
    word = raw.get("word")
    pos = raw.get("pos") or ""
    if not isinstance(lang, str) or not isinstance(word, str) or not word.strip():
        return None
    if " " in word.strip() or pos in SKIPPED_POS:
        return None
    senses: list[tuple[str, str | None]] = []
    bases: list[str] = []
    for sense in raw.get("senses") or []:
        base = next(
            (link.get("word") for link in (sense.get("form_of") or sense.get("alt_of") or []) if link.get("word")),
            None,
        )
        if base:
            if base != word and base not in bases:
                bases.append(base)
            continue
        glosses = [g for g in sense.get("glosses") or [] if isinstance(g, str) and g.strip()]
        if not glosses:
            continue
        example = next(
            (x.get("text") for x in sense.get("examples") or [] if isinstance(x.get("text"), str) and x.get("text").strip()),
            None,
        )
        if example is not None and len(example) > MAX_EXAMPLE:
            example = None
        # The last gloss is the sense's own; the ones before it are its parents'.
        senses.append((glosses[-1].strip(), example.strip() if example else None))
    if not senses and not bases:
        return None
    return Entry(lang, word.strip(), pos, tuple(senses), tuple(bases))


class Draft:
    """One language's words while the extract streams by, in a scratch
    database, so that a hundred languages do not have to fit in memory."""

    def __init__(self, path: Path):
        self.path = path
        self.db = sqlite3.connect(path)
        self.db.executescript(
            "PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;"
            "CREATE TABLE sense(word TEXT NOT NULL, pos TEXT NOT NULL, gloss TEXT NOT NULL, example TEXT);"
            "CREATE TABLE form(form TEXT NOT NULL, base TEXT NOT NULL);"
        )

    def add(self, entry: Entry) -> None:
        self.db.executemany(
            "INSERT INTO sense VALUES (?, ?, ?, ?)",
            [(entry.word, entry.pos, gloss, example) for gloss, example in entry.senses],
        )
        self.db.executemany(
            "INSERT INTO form VALUES (?, ?)", [(key_of(entry.word), base) for base in entry.bases]
        )

    def words(self) -> int:
        return self.db.execute("SELECT COUNT(DISTINCT word) FROM sense").fetchone()[0]

    def senses(self) -> Iterator[tuple[str, str, str, str | None]]:
        return self.db.execute("SELECT word, pos, gloss, example FROM sense ORDER BY rowid")

    def forms(self) -> Iterator[tuple[str, str]]:
        return self.db.execute("SELECT form, base FROM form ORDER BY rowid")

    def close(self) -> None:
        self.db.close()
        self.path.unlink(missing_ok=True)


def write_file(
    path: Path,
    language: str,
    source: str,
    license_text: str,
    built: str,
    senses: Iterable[tuple[str, str, str, str | None]],
    forms: Iterable[tuple[str, str]],
) -> int:
    """Write one language's file. Returns its number of words. A form keeps
    only the bases the file has a word for."""
    path.unlink(missing_ok=True)
    db = sqlite3.connect(path)
    db.executescript(
        "PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF; PRAGMA page_size=4096;"
        "CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;"
        "CREATE TABLE word(id INTEGER PRIMARY KEY, word TEXT NOT NULL UNIQUE, key TEXT NOT NULL);"
        "CREATE TABLE sense(word INTEGER NOT NULL, pos TEXT NOT NULL, gloss TEXT NOT NULL, example TEXT);"
        "CREATE TABLE form(form TEXT NOT NULL, base INTEGER NOT NULL, PRIMARY KEY (form, base)) WITHOUT ROWID;"
    )
    db.executemany(
        "INSERT INTO meta VALUES (?, ?)",
        [
            ("format", str(FORMAT)),
            ("language", language),
            ("source", source),
            ("license", license_text),
            ("built", built),
        ],
    )
    ids: dict[str, int] = {}
    for word, pos, gloss, example in senses:
        word_id = ids.get(word)
        if word_id is None:
            word_id = ids[word] = len(ids) + 1
            db.execute("INSERT INTO word VALUES (?, ?, ?)", (word_id, word, key_of(word)))
        db.execute("INSERT INTO sense VALUES (?, ?, ?, ?)", (word_id, pos, gloss, example))
    db.executemany(
        "INSERT OR IGNORE INTO form VALUES (?, ?)",
        ((form, ids[base]) for form, base in forms if base in ids),
    )
    db.execute("CREATE INDEX word_key ON word(key)")
    db.execute("CREATE INDEX sense_word ON sense(word)")
    db.commit()
    db.execute("VACUUM")
    db.close()
    return len(ids)


def publish(sqlite_path: Path, out_dir: Path, code: str, source: str, words: int) -> dict:
    """Gzip the file into the output as ``<code>.sqlite.gz`` and give its
    entry in the index."""
    target = out_dir / f"{code}.sqlite.gz"
    with open(sqlite_path, "rb") as raw, open(target, "wb") as sink:
        # No name and no time in the header: the same data gives the same bytes.
        with gzip.GzipFile(filename="", mode="wb", fileobj=sink, compresslevel=9, mtime=0) as packed:
            shutil.copyfileobj(raw, packed)
    data = target.read_bytes()
    return {
        "file": target.name,
        "size": len(data),
        "unpacked": sqlite_path.stat().st_size,
        "sha256": hashlib.sha256(data).hexdigest(),
        "source": source,
        "words": words,
    }


def build_wiktionary(
    lines: Iterable[bytes | str],
    out_dir: Path,
    scratch: Path,
    built: str,
    min_words: int = MIN_WORDS,
    only: set[str] | None = None,
) -> dict[str, dict]:
    """Stream the extract and write a file for each two-letter language with
    enough words. English is left to WordNet. Returns the index entries."""
    drafts: dict[str, Draft] = {}
    for line in lines:
        try:
            raw = json.loads(line)
        except ValueError:
            continue
        if not isinstance(raw, dict):
            continue
        entry = parse_entry(raw)
        if entry is None or len(entry.lang) != 2 or entry.lang == "en":
            continue
        if only is not None and entry.lang not in only and not set(ALIASES.get(entry.lang, ())) & only:
            continue
        draft = drafts.get(entry.lang)
        if draft is None:
            draft = drafts[entry.lang] = Draft(scratch / f"draft-{entry.lang}.sqlite")
        draft.add(entry)

    index: dict[str, dict] = {}
    for lang, draft in sorted(drafts.items()):
        try:
            if draft.words() < min_words:
                continue
            for code in ALIASES.get(lang, (lang,)):
                if only is not None and code not in only:
                    continue
                path = scratch / f"{code}.sqlite"
                words = write_file(
                    path, code, WIKTIONARY_SOURCE, WIKTIONARY_LICENSE, built, draft.senses(), draft.forms()
                )
                index[code] = publish(path, out_dir, code, WIKTIONARY_SOURCE, words)
                path.unlink()
                print(f"{code}: {words} words, {index[code]['size'] / 1e6:.1f} MB", file=sys.stderr)
        finally:
            draft.close()
    return index


class Synset(NamedTuple):
    words: tuple[str, ...]
    gloss: str
    example: str | None


def parse_wordnet_data(text: str) -> dict[str, Synset]:
    """The synsets of one WordNet ``data.<pos>`` file, by offset: a line is
    the offset, the synset's words, then ``| gloss; "example"``."""
    synsets: dict[str, Synset] = {}
    for line in text.splitlines():
        if line.startswith("  ") or "|" not in line:
            continue
        head, _, gloss = line.partition("| ")
        parts = head.split()
        count = int(parts[3], 16)
        gloss = gloss.strip()
        examples = re.findall(r'"([^"]*)"', gloss)
        definition = re.split(r';?\s*"', gloss, maxsplit=1)[0].strip().rstrip(";").strip()
        example = examples[0].strip() if examples and examples[0].strip() else None
        # An adjective's word can carry its position: "galore(ip)".
        words = tuple(re.sub(r"\([a-z]+\)$", "", parts[4 + 2 * i]) for i in range(count))
        synsets[parts[0]] = Synset(words, definition, example)
    return synsets


def parse_wordnet_index(text: str) -> Iterator[tuple[str, int, list[str]]]:
    """The words of one WordNet ``index.<pos>`` file, each with the number
    of its senses seen in WordNet's tagged texts and its synset offsets in
    WordNet's order, the most frequent sense first."""
    for line in text.splitlines():
        if line.startswith(" ") or not line.strip():
            continue
        parts = line.split()
        count = int(parts[2])
        yield parts[0], int(parts[-count - 1]), parts[-count:]


def wordnet_senses(files: dict[str, str]) -> list[tuple[str, str, str, str | None]]:
    """Every word of one word, with its senses as WordNet lists them. The
    part of speech seen most often in WordNet's tagged texts comes first
    ("go": the verb, then the noun); on a tie, the nouns, the verbs, the
    adjectives, then the adverbs. A word is spelt as its synset spells it
    ("Paris", where the index has "paris")."""
    groups: dict[str, list[tuple[int, int, list[tuple[str, str, str, str | None]]]]] = {}
    for order, (f, pos) in enumerate(WORDNET_POS.items()):
        synsets = parse_wordnet_data(files[f"data.{f}"])
        for lemma, tagged, offsets in parse_wordnet_index(files[f"index.{f}"]):
            if "_" in lemma:
                continue
            senses = []
            for offset in offsets:
                synset = synsets.get(offset)
                if synset is None:
                    continue
                word = next((w for w in synset.words if w.lower() == lemma), lemma)
                senses.append((word, pos, synset.gloss, synset.example))
            if senses:
                groups.setdefault(lemma, []).append((-tagged, order, senses))
    return [s for lemma in groups for _, _, senses in sorted(groups[lemma], key=lambda g: g[:2]) for s in senses]


def parse_wordnet_exceptions(text: str) -> Iterator[tuple[str, str]]:
    """The irregular forms of one WordNet ``<pos>.exc`` file: ``form base…``."""
    for line in text.splitlines():
        parts = line.split()
        for base in parts[1:]:
            if "_" not in base:
                yield key_of(parts[0]), base


def build_wordnet(archive: IO[bytes], out_dir: Path, scratch: Path, built: str) -> dict:
    """Write the English file from the WordNet 3.1 database archive. The
    regular forms ("houses", "running") are the app's to undo
    (``EnglishForms``); the file has only the irregular ones ("mice")."""
    files: dict[str, str] = {}
    with tarfile.open(fileobj=archive, mode="r:gz") as tar:
        for member in tar.getmembers():
            name = member.name.rsplit("/", 1)[-1]
            if member.isfile() and (name.startswith(("data.", "index.")) or name.endswith(".exc")):
                handle = tar.extractfile(member)
                if handle is not None:
                    files[name] = handle.read().decode("latin-1")
    senses = wordnet_senses(files)
    forms = [x for f in WORDNET_POS for x in parse_wordnet_exceptions(files.get(f"{f}.exc", ""))]
    path = scratch / "en.sqlite"
    words = write_file(path, "en", WORDNET_SOURCE, WORDNET_LICENSE, built, senses, forms)
    entry = publish(path, out_dir, "en", WORDNET_SOURCE, words)
    path.unlink()
    print(f"en: {words} words, {entry['size'] / 1e6:.1f} MB", file=sys.stderr)
    return entry


def write_index(out_dir: Path, built: str, dictionaries: dict[str, dict]) -> None:
    index = {"format": FORMAT, "built": built, "dictionaries": dict(sorted(dictionaries.items()))}
    (out_dir / "index.json").write_text(json.dumps(index, indent=1, ensure_ascii=False) + "\n")


def open_source(where: str) -> IO[bytes]:
    if re.match(r"^https?://", where):
        request = urllib.request.Request(where, headers={"User-Agent": USER_AGENT})
        return urllib.request.urlopen(request, timeout=120)
    return open(where, "rb")


def lines_of(stream: IO[bytes], name: str) -> Iterator[bytes]:
    if name.endswith(".gz"):
        return iter(gzip.GzipFile(fileobj=stream))
    return iter(stream)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", type=Path, required=True, help="directory to write the files and index.json into")
    parser.add_argument("--wiktionary", default=WIKTIONARY_URL, help="the wiktextract JSON Lines, a URL or a path (.gz or not)")
    parser.add_argument("--wordnet", default=WORDNET_URL, help="the WordNet 3.1 dict archive, a URL or a path")
    parser.add_argument("--min-words", type=int, default=MIN_WORDS)
    parser.add_argument("--only", help="comma-separated codes to build, e.g. en,fr (default: every one)")
    args = parser.parse_args(argv)

    only = {c.strip() for c in args.only.split(",") if c.strip()} if args.only else None
    built = datetime.date.today().isoformat()
    args.out.mkdir(parents=True, exist_ok=True)
    index: dict[str, dict] = {}
    with tempfile.TemporaryDirectory() as scratch_dir:
        scratch = Path(scratch_dir)
        if only is None or "en" in only:
            with open_source(args.wordnet) as stream:
                index["en"] = build_wordnet(io.BytesIO(stream.read()), args.out, scratch, built)
        if only is None or only - {"en"}:
            with open_source(args.wiktionary) as stream:
                index.update(
                    build_wiktionary(lines_of(stream, args.wiktionary), args.out, scratch, built, args.min_words, only)
                )
    write_index(args.out, built, index)
    total = sum(entry["size"] for entry in index.values())
    print(f"{len(index)} dictionaries, {total / 1e6:.0f} MB, in {args.out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
