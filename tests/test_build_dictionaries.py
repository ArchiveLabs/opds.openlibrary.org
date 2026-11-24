"""The dictionaries' build script: its files, from a small extract and a
small WordNet, with no network."""
from __future__ import annotations

import gzip
import hashlib
import importlib.util
import io
import json
import sqlite3
import tarfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("build_dictionaries", REPO / "scripts" / "build_dictionaries.py")
build = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build)


def sense(gloss, example=None, **more):
    return {"glosses": [gloss], **({"examples": [{"text": example}]} if example else {}), **more}


def test_an_entry_keeps_its_glosses_and_its_bases():
    entry = build.parse_entry({
        "lang_code": "fr",
        "word": "est",
        "pos": "noun",
        "senses": [
            sense("east", "le vent d'est"),
            {"glosses": ["third-person singular of être"], "form_of": [{"word": "être"}]},
            {"glosses": ["parent", "the sense's own"]},
            {"tags": ["no-gloss"]},
            sense("long", "x" * 300),
        ],
    })
    assert entry == build.Entry(
        "fr", "est", "noun",
        (("east", "le vent d'est"), ("the sense's own", None), ("long", None)),
        ("être",),
    )


def test_an_entry_the_app_cannot_select_is_left_out():
    assert build.parse_entry({"lang_code": "fr", "word": "pomme de terre", "pos": "noun", "senses": [sense("potato")]}) is None
    assert build.parse_entry({"lang_code": "fr", "word": "Paris", "pos": "name", "senses": [sense("Paris")]}) is None
    assert build.parse_entry({"lang_code": "fr", "word": "x", "pos": "noun", "senses": [{"tags": ["no-gloss"]}]}) is None
    assert build.parse_entry({"word": "x", "pos": "noun", "senses": [sense("x")]}) is None


def test_a_key_is_lower_case_with_a_straight_apostrophe():
    assert build.key_of("Aujourd’hui") == "aujourd'hui"
    assert build.key_of("Ärger") == "ärger"


def lines(*entries):
    return [json.dumps(e).encode() + b"\n" for e in entries] + [b"not json\n"]


def entry(lang, word, *senses, pos="noun"):
    return {"lang_code": lang, "word": word, "pos": pos, "senses": list(senses)}


def read(path: Path) -> sqlite3.Connection:
    raw = path.with_suffix("")
    raw.write_bytes(gzip.decompress(path.read_bytes()))
    return sqlite3.connect(raw)


def test_wiktionary_writes_a_file_for_each_language_with_enough_words(tmp_path):
    out, scratch = tmp_path / "out", tmp_path / "scratch"
    out.mkdir()
    scratch.mkdir()
    source = lines(
        entry("fr", "maison", sense("house"), sense("homemade", "une tarte maison"), pos="noun"),
        entry("fr", "maisons", {"glosses": ["plural of maison"], "form_of": [{"word": "maison"}]}),
        entry("fr", "aimer", sense("to love"), pos="verb"),
        entry("fr", "aimait", {"glosses": ["imperfect of aimer"], "form_of": [{"word": "aimer"}]}, pos="verb"),
        entry("fr", "Aujourd’hui", sense("today"), pos="adv"),
        entry("de", "Haus", sense("house")),
        entry("en", "house", sense("a building")),
        entry("sh", "kuća", sense("house")),
        entry("sh", "pas", sense("dog")),
        entry("enm", "hous", sense("house")),
    )
    index = build.build_wiktionary(source, out, scratch, "2026-11-23", min_words=2)

    # German has one word and English is WordNet's; Serbo-Croatian serves three.
    assert sorted(index) == ["bs", "fr", "hr", "sr"]
    fr = index["fr"]
    data = (out / "fr.sqlite.gz").read_bytes()
    assert fr["file"] == "fr.sqlite.gz"
    assert fr["size"] == len(data)
    assert fr["sha256"] == hashlib.sha256(data).hexdigest()
    assert fr["words"] == 3
    assert fr["source"] == "Wiktionary"

    db = read(out / "fr.sqlite.gz")
    meta = dict(db.execute("SELECT key, value FROM meta"))
    assert meta["format"] == "1" and meta["language"] == "fr" and meta["source"] == "Wiktionary"
    assert "CC BY-SA" in meta["license"]

    def senses(key):
        return db.execute(
            "SELECT w.word, s.pos, s.gloss, s.example FROM word w JOIN sense s ON s.word = w.id"
            " WHERE w.key = ? ORDER BY s.rowid", (key,)
        ).fetchall()

    def base(form):
        return [w for (w,) in db.execute("SELECT w.word FROM form f JOIN word w ON w.id = f.base WHERE f.form = ?", (form,))]

    assert senses("maison") == [("maison", "noun", "house", None), ("maison", "noun", "homemade", "une tarte maison")]
    assert senses("aujourd'hui") == [("Aujourd’hui", "adv", "today", None)]
    assert base("maisons") == ["maison"]
    assert base("aimait") == ["aimer"]
    assert senses("maisons") == []

    # The same input gives the same bytes.
    again = tmp_path / "again"
    again.mkdir()
    assert build.build_wiktionary(source, again, scratch, "2026-11-23", min_words=2)["fr"]["sha256"] == fr["sha256"]


def test_only_builds_the_languages_asked_for(tmp_path):
    source = lines(entry("fr", "maison", sense("house")), entry("sh", "pas", sense("dog")))
    index = build.build_wiktionary(source, tmp_path, tmp_path, "2026-11-23", min_words=1, only={"hr"})
    assert sorted(index) == ["hr"]


WORDNET = {
    "data.noun": (
        "  1 This software and database is being provided\n"
        "00000001 03 n 01 go 0 000 | a board game for two players\n"
        "00000002 03 n 02 house 0 abode 0 000 | a dwelling; \"he has a house on Cape Cod\"\n"
        "00000003 03 n 01 mouse 0 000 | a small rodent\n"
        "00000004 03 n 01 Paris 0 000 | the capital of France\n"
    ),
    "index.noun": (
        "  1 This software and database is being provided\n"
        "go n 1 0 1 0 00000001\n"
        "house n 1 0 1 1 00000002\n"
        "mouse n 1 0 1 1 00000003\n"
        "paris n 1 0 1 0 00000004\n"
        "go_board n 1 0 1 0 00000001\n"
    ),
    "data.verb": "00000010 29 v 01 go 0 000 | change location; move\n00000011 29 v 01 house 0 000 | contain\n",
    "index.verb": "go v 1 0 1 9 00000010\nhouse v 1 0 1 0 00000011\n",
    "data.adj": "00000020 00 a 01 galore(ip) 0 000 | in great numbers\n",
    "index.adj": "galore a 1 0 1 0 00000020\n",
    "data.adv": "",
    "index.adv": "",
    "noun.exc": "mice mouse\n",
    "verb.exc": "went go\n",
}


def wordnet_archive() -> io.BytesIO:
    packed = io.BytesIO()
    with tarfile.open(fileobj=packed, mode="w:gz") as tar:
        for name, text in WORDNET.items():
            data = text.encode("latin-1")
            info = tarfile.TarInfo(f"dict/{name}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    packed.seek(0)
    return packed


def test_wordnet_writes_english_in_wordnets_order(tmp_path):
    index = build.build_wordnet(wordnet_archive(), tmp_path, tmp_path, "2026-11-23")
    assert index["source"] == "WordNet"
    db = read(tmp_path / "en.sqlite.gz")

    def senses(key):
        return db.execute(
            "SELECT w.word, s.pos, s.gloss, s.example FROM word w JOIN sense s ON s.word = w.id"
            " WHERE w.key = ? ORDER BY s.rowid", (key,)
        ).fetchall()

    # The verb is seen more often in the tagged texts, so it comes first.
    assert senses("go") == [("go", "verb", "change location; move", None), ("go", "noun", "a board game for two players", None)]
    assert senses("house")[0] == ("house", "noun", "a dwelling", "he has a house on Cape Cod")
    assert senses("paris") == [("Paris", "noun", "the capital of France", None)]
    assert senses("galore") == [("galore", "adj", "in great numbers", None)]
    assert senses("go_board") == []
    assert [w for (w,) in db.execute("SELECT w.word FROM form f JOIN word w ON w.id = f.base WHERE f.form = 'mice'")] == ["mouse"]
    assert "Princeton" in dict(db.execute("SELECT key, value FROM meta"))["license"]


def test_the_index_lists_the_files(tmp_path):
    build.write_index(tmp_path, "2026-11-23", {"fr": {"file": "fr.sqlite.gz"}, "en": {"file": "en.sqlite.gz"}})
    index = json.loads((tmp_path / "index.json").read_text())
    assert index == {
        "format": 1,
        "built": "2026-11-23",
        "dictionaries": {"en": {"file": "en.sqlite.gz"}, "fr": {"file": "fr.sqlite.gz"}},
    }
