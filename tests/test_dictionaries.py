"""The dictionaries' route: a redirect to the archive.org item."""
from __future__ import annotations

from fastapi.testclient import TestClient

from app.config import DICTIONARIES_ITEM
from app.main import app

client = TestClient(app)


def test_a_file_redirects_to_the_item():
    for name in ("index.json", "fr.sqlite.gz"):
        response = client.get(f"/dictionaries/{name}", follow_redirects=False)
        assert response.status_code == 302
        assert response.headers["location"] == f"https://archive.org/download/{DICTIONARIES_ITEM}/{name}"


def test_any_other_name_is_not_found():
    for name in ("fr.sqlite", "french.sqlite.gz", "..%2Fsecret", "index.html"):
        assert client.get(f"/dictionaries/{name}", follow_redirects=False).status_code == 404
