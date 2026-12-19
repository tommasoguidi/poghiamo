"""Spotify import: the upload API and its pages. The payload comes from
tests/fixtures/spotify_payload.json, which tests/js checks the browser module
produces, so both sides are held to one contract."""

import copy
import json
from pathlib import Path

import pytest
from conftest import login, make_user

from poghiamo.database.models import ImportCandidate, SpotifyImport, User

CONTRACT = json.loads((Path(__file__).parent / "fixtures" / "spotify_payload.json").read_text())


@pytest.fixture
def payload():
    return copy.deepcopy(CONTRACT)


@pytest.fixture
def alice(client, db):
    user = make_user(db, username="alice", password="testpass123")
    login(client, "alice", "testpass123")
    return user


def _upload(client, body):
    return client.post("/api/import", json=body, follow_redirects=False)


def test_the_browser_payload_is_stored_as_a_queued_import(client, db, alice, payload):
    resp = _upload(client, payload)
    assert resp.status_code == 200
    imp = db.get(SpotifyImport, resp.json()["id"])
    assert resp.json()["url"] == f"/artists/import/{imp.id}"
    assert (imp.user_id, imp.status, imp.format) == (alice.id, "queued", "extended")
    assert (imp.period_from, imp.period_to, imp.streams, imp.artists_total) == ("2021-05", "2026-06", 354, 7)

    rows = imp.candidates
    assert [c.name for c in rows] == [a["name"] for a in payload["artists"]]
    assert [c.position for c in rows] == list(range(len(rows)))
    cani = next(c for c in rows if c.name == "I Cani")
    assert (cani.name_normalized, cani.albums, cani.label) == ("i cani", ["Glamour", "Aurora"], "ora")
    assert next(c for c in rows if c.name == "Zen Sounds").ambient is True
    assert not any(c.resolved or c.section for c in rows)  # the lookup comes later


def test_upload_requires_login(client, payload):
    assert _upload(client, payload).status_code == 303


@pytest.mark.parametrize(
    "where, field, value",
    [
        ("top", "ts", "2026-06-30T20:00:00Z"),  # nothing outside the contract is stored
        ("row", "ip_addr", "192.0.2.44"),
        ("row", "tracks", ["Tormentone"]),
    ],
)
def test_unknown_fields_are_refused(client, db, alice, payload, where, field, value):
    target = payload if where == "top" else payload["artists"][0]
    target[field] = value
    assert _upload(client, payload).status_code == 422
    assert db.query(SpotifyImport).count() == 0


@pytest.mark.parametrize(
    "change",
    [
        lambda p: p.update(artists=[dict(p["artists"][0], name=f"A{i}") for i in range(601)]),
        lambda p: p["artists"][0].update(name="x" * 201),
        lambda p: p["artists"][0].update(name="   "),
        lambda p: p["artists"][0].update(albums=["a", "b", "c", "d", "e", "f"]),
        lambda p: p["artists"][0].update(score=1.5),
        lambda p: p["artists"][0].update(label="boh"),
        lambda p: p.update(format="apple"),
        lambda p: p.update(period_to="2026-13"),
        lambda p: p.update(artists=[]),
    ],
)
def test_caps(client, db, alice, payload, change):
    change(payload)
    assert _upload(client, payload).status_code == 422


def test_a_repeated_name_keeps_its_first_row(client, db, alice, payload):
    twin = dict(payload["artists"][1], name="MARCO  CASTELLO", score=0.0001)
    payload["artists"].append(twin)
    imp = db.get(SpotifyImport, _upload(client, payload).json()["id"])
    assert [c.name for c in imp.candidates].count("Marco Castello") == 1
    assert len(imp.candidates) == len(CONTRACT["artists"])


def test_a_new_upload_replaces_the_open_one_but_not_a_running_one(client, db, alice, payload):
    first = _upload(client, payload).json()["id"]
    db.get(SpotifyImport, first).status = "ready"
    db.commit()
    second = _upload(client, payload).json()["id"]
    db.expire_all()
    assert db.get(SpotifyImport, first) is None
    assert db.query(ImportCandidate).filter(ImportCandidate.import_id == first).count() == 0

    db.get(SpotifyImport, second).status = "running"
    db.commit()
    resp = _upload(client, payload)
    assert resp.status_code == 409 and resp.json() == {"error": "running"}
    assert [i.id for i in db.query(SpotifyImport)] == [second]


def test_status_and_page_are_for_the_owner_only(client, db, alice, payload):
    imp_id = _upload(client, payload).json()["id"]
    status = client.get(f"/api/import/{imp_id}/status").json()
    assert status == {"status": "queued", "progress": 0, "total": len(CONTRACT["artists"])}
    page = client.get(f"/artists/import/{imp_id}").text
    assert "In coda" in page and "da maggio 2021 a giugno 2026" in page

    client.post("/logout")
    make_user(db, username="bob", password="testpass123")
    login(client, "bob", "testpass123")
    assert client.get(f"/api/import/{imp_id}/status").status_code == 404
    assert client.get(f"/artists/import/{imp_id}", follow_redirects=False).headers["location"] == "/artists/import"
    assert client.get("/api/import/999/status").status_code == 404


def test_upload_page_explains_and_points_at_the_open_import(client, db, alice, payload):
    page = client.get("/artists/import").text
    assert "Cronologia di streaming estesa" in page and "restano qui" in page
    assert "/static/js/spotify_import_worker.js?v=" in page
    assert "Hai un'importazione" not in page

    imp_id = _upload(client, payload).json()["id"]
    page = client.get("/artists/import").text
    assert "Hai un'importazione in lavorazione" in page and f"/artists/import/{imp_id}" in page


def test_the_worker_and_module_are_served(client, alice):
    worker = client.get("/static/js/spotify_import_worker.js")
    module = client.get("/static/js/spotify_import.js")
    assert worker.status_code == module.status_code == 200
    assert "javascript" in worker.headers["content-type"]
    assert "./spotify_import.js" in worker.text


def test_account_deletion_removes_imports(client, db, alice, payload):
    _upload(client, payload)
    resp = client.post("/account/delete", data={"password": "testpass123"}, follow_redirects=False)
    assert resp.status_code == 303
    db.expire_all()
    assert db.query(User).count() == 0
    assert db.query(SpotifyImport).count() == db.query(ImportCandidate).count() == 0
