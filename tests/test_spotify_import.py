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


# The lookup, against a fake Deezer and Wikidata.

import re  # noqa: E402
import threading  # noqa: E402
from datetime import date, datetime, timedelta  # noqa: E402

import requests  # noqa: E402
from sqlalchemy import event, text  # noqa: E402

from poghiamo.database.engine import SessionLocal  # noqa: E402
from poghiamo.database.models import Artist, Follow  # noqa: E402
from poghiamo.scheduler import runner  # noqa: E402
from poghiamo.services import spotify_import  # noqa: E402

TODAY = date(2026, 12, 19)


class FakeResponse:
    def __init__(self, body, status=200):
        self.body, self.status_code = body, status

    def json(self):
        return self.body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")


def page(id, name, fans):
    return {"id": id, "name": name, "nb_fan": fans, "picture_medium": f"https://img.test/{id}.jpg"}


def release(title, day, kind="album"):
    return {"title": title, "release_date": day, "record_type": kind}


class FakeWeb:
    """Deezer search and album lists, and Wikidata, answered from dicts."""

    def __init__(self):
        self.search = {
            "Zen Sounds": [page(100, "Zen Sounds", 9000)],
            # Two pages with the exact name: the one with fewer fans has the album.
            "Marco Castello": [page(201, "Marco Castello", 50000), page(200, "Marco Castello", 20000),
                               page(202, "Marco Castello Trio", 10)],
            "Vecchio Amore": [page(300, "Vecchio Amore", 800)],
            "Diodato": [page(400, "Diodato", 300000)],
            "I Cani": [page(500, "I Cani", 90000)],
            "One Hit": [page(700, "One Hit Wonder", 5)],
        }
        self.albums = {
            100: [release("Sleep Well", "2026-02-01")],
            200: [release("Contenta tu (Deluxe)", "2025-03-07"), release("Le canzoni più belle", "2026-06-01", "compile")],
            201: [release("Greatest Hits", "2024-01-01")],
            300: [release("Gli anni d'oro", "2019-05-01"), release("Live", "0000-00-00")],
            500: [release("Glamour", "2013-05-14"), release("Aurora", "2016-01-29", "ep")],
        }
        self.wikidata = {300: {"dissolved": "2021-04-01T00:00:00Z"}}
        self.calls = []
        self.down = False
        self.wikidata_down = False
        self.quota_errors = 0

    def get(self, url, params=None, timeout=None):
        path = url.removeprefix(spotify_import.DEEZER_API + "/")
        self.calls.append((path, (params or {}).get("q")))
        if self.down:
            raise requests.ConnectionError("down")
        if self.quota_errors:
            self.quota_errors -= 1
            return FakeResponse({"error": {"type": "Exception", "message": "Quota limit exceeded", "code": 4}})
        if path == "search/artist":
            return FakeResponse({"data": self.search.get(params["q"], [])})
        artist_id = int(re.fullmatch(r"artist/(\d+)/albums", path).group(1))
        return FakeResponse({"data": self.albums.get(artist_id, [])})

    def post(self, url, data=None, headers=None, timeout=None):
        self.calls.append(("wikidata", None))
        if self.wikidata_down:
            raise requests.ConnectionError("down")
        ids = re.search(r"VALUES \?dz \{([^}]*)\}", data["query"]).group(1)
        rows = []
        for dz in re.findall(r'"(\d+)"', ids):
            for field, value in self.wikidata.get(int(dz), {}).items():
                rows.append({"dz": {"value": dz}, field: {"value": value}})
        return FakeResponse({"results": {"bindings": rows}})

    def searched(self, name):
        return sum(1 for path, q in self.calls if path == "search/artist" and q == name)


@pytest.fixture
def web(monkeypatch):
    fake = FakeWeb()
    monkeypatch.setattr(spotify_import, "_http", fake)
    monkeypatch.setattr(spotify_import, "_pause", lambda seconds: None)
    monkeypatch.setattr(spotify_import, "DEEZER_GAP", 0)
    runner._import_failures.clear()
    return fake


def drain(db):
    for _ in range(1000):
        if spotify_import.process_next(db, today=TODAY) is None:
            return
    raise AssertionError("the import never finished")


def rows_by_name(db, imp_id):
    db.expire_all()
    return {c.name: c for c in db.query(ImportCandidate).filter(ImportCandidate.import_id == imp_id)}


def follow(db, user, name, deezer_id=None, state="active"):
    from poghiamo.services.artist_search import normalize_name

    artist = Artist(name=name, name_normalized=normalize_name(name), deezer_id=deezer_id,
                    image_url="https://img.test/known.jpg")
    db.add(artist)
    db.flush()
    db.add(Follow(user_id=user.id, artist_id=artist.id, state=state))
    db.commit()


def test_lookup_sorts_every_artist_into_a_section(client, db, alice, payload, web):
    follow(db, alice, "Diodato", deezer_id=400)
    imp_id = _upload(client, payload).json()["id"]
    drain(db)

    imp = db.get(SpotifyImport, imp_id)
    assert (imp.status, imp.progress) == ("ready", 6)
    assert imp.started_at and imp.finished_at
    rows = rows_by_name(db, imp_id)
    got = {name: (c.section, c.reason) for name, c in rows.items()}
    assert got == {
        "Zen Sounds": ("check", "sembrano suoni per rilassarsi o dormire"),
        "Marco Castello": ("active", None),
        "Vecchio Amore": ("inactive", "gruppo sciolto nel 2021"),
        "Diodato": ("followed", None),
        "I Cani": ("check", "niente di nuovo da più di due anni"),
        "One Hit": ("not_found", None),
    }
    castello = rows["Marco Castello"]
    # The page with the listened album, not the one with more fans; compilations skipped.
    assert (castello.deezer_id, castello.album_overlap) == (200, 1)
    assert (castello.latest_release_date, castello.latest_release_title) == (date(2025, 3, 7), "Contenta tu (Deluxe)")
    assert castello.image_url == "https://img.test/200.jpg"
    assert rows["Vecchio Amore"].latest_release_date == date(2019, 5, 1)  # "0000-00-00" ignored
    assert rows["Vecchio Amore"].wd_dissolved == 2021
    # Already followed: no Deezer call, the known page is reused.
    assert web.searched("Diodato") == 0 and rows["Diodato"].deezer_id == 400
    assert [path for path, _ in web.calls].count("wikidata") == 1


def test_status_follows_the_lookup(client, db, alice, payload, web):
    imp_id = _upload(client, payload).json()["id"]
    spotify_import.process_next(db, today=TODAY)  # claim
    spotify_import.process_next(db, today=TODAY)  # first artist
    status = client.get(f"/api/import/{imp_id}/status").json()
    assert status == {"status": "running", "progress": 1, "total": 6}
    assert "Ho controllato 1 artisti su 6" in client.get(f"/artists/import/{imp_id}").text


@pytest.mark.parametrize(
    "spotify, deezer, same",
    [
        ("Barry Can't Swim", "Barry Can’t Swim", True),
        ("AC/DC", "ACDC", True),
        ("Rareș", "Rares", True),
        ("!!!", "!!!", True),
        ("!!!", "Chk Chk Chk", False),
        ("Marco Castello", "Marco Castello Trio", False),
    ],
)
def test_names_meet_their_deezer_spelling(spotify, deezer, same):
    assert (spotify_import._name_key(spotify) == spotify_import._name_key(deezer)) is same


def test_without_album_titles_the_most_followed_page_wins(web):
    web.search["Omonimo"] = [page(1, "Omonimo", 10), page(2, "omonimo", 5000)]
    web.albums[2] = [release("Primo", "2026-01-01")]
    match = spotify_import.lookup_deezer("Omonimo", [])
    assert (match.deezer_id, match.overlap) == (2, 0)


def test_a_page_already_followed_under_another_name(client, db, alice, payload, web):
    follow(db, alice, "Marco Castello Band", deezer_id=200, state="removed")
    imp_id = _upload(client, payload).json()["id"]
    drain(db)
    assert rows_by_name(db, imp_id)["Marco Castello"].section == "removed"


@pytest.mark.parametrize(
    "fields, follow_state, expected",
    [
        ({}, "active", ("followed", None)),
        ({}, "removed", ("removed", None)),
        ({"deezer_id": None}, None, ("not_found", None)),
        ({"wd_death": 2024, "latest_release_date": date(2025, 1, 1)}, None, ("inactive", "morte nel 2024")),
        ({"wd_dissolved": 2006, "latest_release_date": date(2024, 5, 1)}, None,
         ("check", "gruppo sciolto nel 2006, ma c'è un'uscita del 2024")),
        ({"wd_paused_since": 2022}, None, ("check", "in pausa dal 2022")),
        ({"wd_paused_since": 2015}, None, ("inactive", "attività ferma dal 2015")),
        ({"ambient": True}, None, ("check", "sembrano suoni per rilassarsi o dormire")),
        ({"album_overlap": 0}, None, ("check", "forse un omonimo: su questa pagina non c'è nessuno dei tuoi album")),
        ({"album_overlap": 0, "albums": []}, None, ("active", None)),  # account data: no titles to compare
        ({"latest_release_date": None}, None, ("check", "nessuna uscita su Deezer")),
        ({"latest_release_date": date(2024, 12, 1)}, None, ("check", "niente di nuovo da più di due anni")),
        ({"latest_release_date": date(2025, 1, 1)}, None, ("active", None)),
    ],
)
def test_classification_rules(fields, follow_state, expected):
    c = ImportCandidate(deezer_id=1, ambient=False, album_overlap=1, latest_release_date=date(2026, 10, 1))
    c.albums = ["Primo"]
    for key, value in fields.items():
        setattr(c, key, value)
    assert spotify_import.classify(c, follow_state, TODAY) == expected


def test_wikidata_answers_are_read_as_years(monkeypatch):
    rows = [
        {"dz": {"value": "1"}, "end": {"value": "2010-01-01T00:00:00Z"}, "start": {"value": "2018-01-01T00:00:00Z"}},
        {"dz": {"value": "2"}, "end": {"value": "2021-06-01T00:00:00Z"}},
        {"dz": {"value": "2"}, "end": {"value": "2019-06-01T00:00:00Z"}},
        {"dz": {"value": "3"}, "dissolved": {"value": "http://www.wikidata.org/.well-known/genid/abc"}},
        {"dz": {"value": "4"}, "death": {"value": "2024-03-02T00:00:00Z"}},
    ]
    sent = []

    class Web:
        def post(self, url, data=None, headers=None, timeout=None):
            sent.append(data["query"])
            return FakeResponse({"results": {"bindings": rows}})

    monkeypatch.setattr(spotify_import, "_http", Web())
    flags = spotify_import.wikidata_flags([4, 1, 2, 3, 2])
    assert flags[1]["paused"] is None  # came back after the break
    assert flags[2]["paused"] == 2021
    assert flags[3]["dissolved"] is None  # "unknown value"
    assert flags[4]["death"] == 2024
    assert len(sent) == 1 and '"1" "2" "3" "4"' in sent[0]
    assert spotify_import.wikidata_flags([]) == {} and len(sent) == 1


def test_without_wikidata_the_import_still_finishes(client, db, alice, payload, web):
    web.wikidata_down = True
    imp_id = _upload(client, payload).json()["id"]
    drain(db)
    assert db.get(SpotifyImport, imp_id).status == "ready"
    assert rows_by_name(db, imp_id)["Vecchio Amore"].section == "check"


def test_a_restart_resumes_without_looking_up_again(client, db, alice, payload, web):
    imp_id = _upload(client, payload).json()["id"]
    for _ in range(4):  # claim and three artists
        spotify_import.process_next(db, today=TODAY)
    db.close()
    fresh = SessionLocal()
    try:
        drain(fresh)
    finally:
        fresh.close()
    assert all(web.searched(name) == 1 for name in ("Zen Sounds", "Marco Castello", "One Hit"))
    assert db.get(SpotifyImport, imp_id).status == "ready"


def test_deezer_quota_errors_are_retried(client, db, alice, payload, web):
    web.quota_errors = 2
    imp_id = _upload(client, payload).json()["id"]
    drain(db)
    assert db.get(SpotifyImport, imp_id).status == "ready"
    assert web.searched("Zen Sounds") == 3


def test_deezer_down_fails_the_import_and_retry_resumes(client, db, alice, payload, web):
    imp_id = _upload(client, payload).json()["id"]
    for _ in range(3):  # claim and two artists
        spotify_import.process_next(db, today=TODAY)
    web.down = True
    for attempt in range(1, runner.IMPORT_MAX_FAILURES + 1):
        assert runner.run_imports() == runner.IMPORT_RETRY_SECONDS
        db.expire_all()
        assert db.get(SpotifyImport, imp_id).status == ("failed" if attempt == runner.IMPORT_MAX_FAILURES else "running")
    imp = db.get(SpotifyImport, imp_id)
    assert (imp.error, imp.progress) == ("deezer", 2)
    page_html = client.get(f"/artists/import/{imp_id}").text
    assert "Ho controllato 2 artisti su 6" in page_html and f"/artists/import/{imp_id}/retry" in page_html

    web.down = False
    resp = client.post(f"/artists/import/{imp_id}/retry", follow_redirects=False)
    assert resp.headers["location"] == f"/artists/import/{imp_id}"
    assert runner.run_imports() == runner.IMPORT_POLL_SECONDS
    db.expire_all()
    assert db.get(SpotifyImport, imp_id).status == "ready"
    assert web.searched("Zen Sounds") == 1 and web.searched("Marco Castello") == 1


def test_a_failing_step_does_not_block_the_queue(client, db, alice, payload, web, monkeypatch):
    first = _upload(client, payload).json()["id"]
    second = spotify_import.create_import(db, make_user(db, username="bob"), spotify_import.ImportIn(**payload)).id
    db.commit()
    monkeypatch.setattr(spotify_import, "classify", lambda *a: 1 / 0)
    for _ in range(runner.IMPORT_MAX_FAILURES):
        runner.run_imports()
    db.expire_all()
    assert (db.get(SpotifyImport, first).status, db.get(SpotifyImport, first).error) == ("failed", "error")
    runner.run_imports()
    db.expire_all()
    assert db.get(SpotifyImport, second).status == "running"  # its turn has come


def test_retry_is_for_the_owner_and_failed_imports_only(client, db, alice, payload, web):
    imp_id = _upload(client, payload).json()["id"]
    client.post(f"/artists/import/{imp_id}/retry")
    assert db.get(SpotifyImport, imp_id).status == "queued"

    db.get(SpotifyImport, imp_id).status = "failed"
    db.commit()
    client.post("/logout")
    make_user(db, username="bob", password="testpass123")
    login(client, "bob", "testpass123")
    client.post(f"/artists/import/{imp_id}/retry")
    db.expire_all()
    assert db.get(SpotifyImport, imp_id).status == "failed"


def test_an_import_deleted_during_its_lookup_is_dropped(client, db, alice, payload, web, monkeypatch):
    _upload(client, payload)
    spotify_import.process_next(db, today=TODAY)
    real = spotify_import.lookup_deezer

    def delete_meanwhile(name, albums):
        other = SessionLocal()
        spotify_import.delete_user_imports(other, alice.id)  # account deletion, say
        other.commit()
        other.close()
        return real(name, albums)

    monkeypatch.setattr(spotify_import, "lookup_deezer", delete_meanwhile)
    assert spotify_import.process_next(db, today=TODAY) is None
    assert spotify_import.process_next(db, today=TODAY) is None
    assert db.query(ImportCandidate).count() == 0


def test_an_upload_racing_the_claim_is_refused(client, db, alice, payload):
    imp_id = _upload(client, payload).json()["id"]
    flipped = []

    # The import thread claims the import between the upload's read and its deletes.
    @event.listens_for(SessionLocal, "do_orm_execute")
    def claim(state):
        if state.is_delete and not flipped:
            flipped.append(1)
            state.session.execute(text("UPDATE spotify_imports SET status = 'running'"))

    try:
        assert _upload(client, payload).status_code == 409
    finally:
        event.remove(SessionLocal, "do_orm_execute", claim)
    db.expire_all()
    assert [i.id for i in db.query(SpotifyImport)] == [imp_id]
    assert db.query(ImportCandidate).count() == len(CONTRACT["artists"])


def test_nightly_purge(client, db, alice, payload):
    data = spotify_import.ImportIn(**payload)
    now = datetime(2026, 12, 19, 4, 30)
    ages = {"queued": 10, "ready": 2, "failed": 8, "running": 9}
    for status, days in ages.items():
        user = make_user(db, username=f"u-{status}")
        imp = spotify_import.create_import(db, user, data)
        imp.status, imp.created_at = status, now - timedelta(days=days)
    db.commit()
    assert spotify_import.purge_expired(db, now=now) == 3
    db.commit()
    assert [i.status for i in db.query(SpotifyImport)] == ["ready"]
    assert db.query(ImportCandidate).count() == len(CONTRACT["artists"])


def test_import_thread_survives_an_error(monkeypatch):
    stop, calls = threading.Event(), []

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("database is locked")
        stop.set()
        return 0

    monkeypatch.setattr(runner, "run_imports", flaky)
    monkeypatch.setattr(runner, "IMPORT_POLL_SECONDS", 0.01)
    monkeypatch.setattr(runner, "IMPORT_RETRY_SECONDS", 0.01)
    runner._import_loop(stop)
    assert len(calls) == 2


def test_deezer_calls_are_spaced_and_retried(monkeypatch):
    pauses, answers = [], [FakeResponse({}, 503), requests.Timeout(), FakeResponse({"data": [1]})]

    class Web:
        def get(self, url, params=None, timeout=None):
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

    monkeypatch.setattr(spotify_import, "_http", Web())
    monkeypatch.setattr(spotify_import, "_pause", pauses.append)
    assert spotify_import._deezer_get("search/artist", {"q": "x"}) == {"data": [1]}
    assert [p for p in pauses if p >= 1] == [2, 4]

    answers[:] = [requests.ConnectionError()] * spotify_import.DEEZER_TRIES
    with pytest.raises(spotify_import._DeezerDown):
        spotify_import._deezer_get("search/artist", {"q": "x"})



# The push, the review page, confirming and discarding.

import json as _json  # noqa: E402

from poghiamo.database.models import Notification, PushSubscription  # noqa: E402
from poghiamo.services import notifications  # noqa: E402
from poghiamo.webapp import app as webapp  # noqa: E402

NIGHT = datetime(2026, 12, 19, 22, 30)  # 23:30 in Rome, quiet hours


@pytest.fixture
def pushes(monkeypatch):
    sent = []
    monkeypatch.setattr(notifications, "VAPID_PUBLIC_KEY", "pub")
    monkeypatch.setattr(notifications, "VAPID_PRIVATE_KEY", "priv")
    monkeypatch.setattr(
        notifications, "webpush", lambda subscription_info, data, **kw: sent.append(_json.loads(data))
    )
    return sent


def device(db, user):
    db.add(PushSubscription(user_id=user.id, endpoint="https://push.test/1", p256dh="k", auth="a", device="iPhone"))
    db.commit()


def ready_import(client, db, alice, payload):
    """The contract payload looked up: Zen Sounds and I Cani to check, Marco
    Castello active, Vecchio Amore inactive, Diodato followed, One Hit not found."""
    follow(db, alice, "Diodato", deezer_id=400)
    imp_id = _upload(client, payload).json()["id"]
    drain(db)
    return imp_id


def test_a_ready_import_is_pushed_even_at_night(client, db, alice, payload, web, pushes):
    device(db, alice)
    imp_id = ready_import(client, db, alice, payload)
    row = db.query(Notification).one()
    assert (row.user_id, row.kind, row.ref) == (alice.id, "import_ready", imp_id)
    db.add(Notification(user_id=alice.id, kind="new_in_zone", ref=12345, created_at=NIGHT))
    db.commit()

    assert notifications.send_pending(db, now=NIGHT) == 1
    db.commit()
    assert pushes == [{
        "title": "Importazione da Spotify pronta",
        "body": "Ho controllato i tuoi artisti: 5 da cui scegliere chi seguire.",
        "url": f"/artists/import/{imp_id}",
        "tag": "import",
    }]
    # The concert news waits for the morning.
    assert db.query(Notification).filter(Notification.sent_at.is_(None)).one().kind == "new_in_zone"


def test_no_device_no_push_row(client, db, alice, payload, web, pushes):
    ready_import(client, db, alice, payload)
    assert db.query(Notification).count() == 0


def test_a_push_for_an_import_already_handled_is_dropped(client, db, alice, payload, web, pushes):
    device(db, alice)
    imp_id = ready_import(client, db, alice, payload)
    client.post(f"/artists/import/{imp_id}/discard")
    assert notifications.send_pending(db, now=NIGHT) == 0
    db.commit()
    assert pushes == [] and db.query(Notification).one().sent_at is not None


def test_waiting_page_says_how_the_user_will_know(client, db, alice, payload, pushes):
    imp_id = _upload(client, payload).json()["id"]
    assert "lo trovi in Artisti" in client.get(f"/artists/import/{imp_id}").text
    device(db, alice)
    assert "Ti mando una notifica" in client.get(f"/artists/import/{imp_id}").text


def test_review_page(client, db, alice, payload, web):
    imp_id = ready_import(client, db, alice, payload)
    page_html = client.get(f"/artists/import/{imp_id}").text
    titles = ["Attivi (1)", "Da guardare (2)", "Probabilmente inattivi (1)", "Non trovati (1)", "Già seguiti (1)"]
    assert [page_html.index(t) for t in titles] == sorted(page_html.index(t) for t in titles)
    assert "Rimossi da te" not in page_html  # empty sections are left out
    rows = rows_by_name(db, imp_id)
    # Diodato is a name in a list, not a choice.
    assert f'value="{rows["Diodato"].id}"' not in page_html and f'value="{rows["One Hit"].id}"' in page_html
    assert " checked" not in page_html
    # The first 80% of the listening is in sight: I Cani and One Hit come after it.
    assert page_html.count("Mostra altri 1") == 2
    assert "Ultima uscita: Contenta tu (Deluxe), marzo 2025" in page_html
    assert "Gruppo sciolto nel 2021" in page_html
    assert ">4 ore di ascolto, 4 ore nell'ultimo anno<" in page_html
    assert ">10 ore di ascolto, nessuna nell'ultimo anno<" in page_html


def test_confirm_follows_the_chosen_in_rank_order(client, db, alice, payload, web):
    imp_id = ready_import(client, db, alice, payload)
    rows = rows_by_name(db, imp_id)
    bob = make_user(db, username="bob")
    other = spotify_import.create_import(db, bob, spotify_import.ImportIn(**payload))
    db.commit()
    stranger = other.candidates[0].id
    chosen = [rows[n].id for n in ("One Hit", "I Cani", "Vecchio Amore", "Marco Castello", "Diodato")] + [stranger]

    resp = client.post(f"/artists/import/{imp_id}/confirm", data={"c": chosen}, follow_redirects=False)
    assert resp.headers["location"] == "/artists?imported=4"
    db.expire_all()
    follows = (
        db.query(Follow).join(Artist).filter(Follow.user_id == alice.id, Follow.source == "import")
        .order_by(Artist.id).all()
    )
    assert [f.artist.name for f in follows] == ["Marco Castello", "Vecchio Amore", "I Cani", "One Hit"]
    assert follows[0].artist.deezer_id == 200 and follows[0].artist.image_url == "https://img.test/200.jpg"
    assert follows[3].artist.deezer_id is None
    assert db.get(SpotifyImport, imp_id) is None
    assert db.query(ImportCandidate).filter(ImportCandidate.import_id == imp_id).count() == 0
    assert db.query(Follow).filter(Follow.user_id == bob.id).count() == 0
    # Confirming twice does nothing.
    again = client.post(f"/artists/import/{imp_id}/confirm", data={"c": chosen}, follow_redirects=False)
    assert again.headers["location"] == "/artists"


def test_a_removed_artist_comes_back_only_if_chosen(client, db, alice, payload, web):
    follow(db, alice, "Marco Castello", deezer_id=200, state="removed")
    imp_id = _upload(client, payload).json()["id"]
    drain(db)
    rows = rows_by_name(db, imp_id)
    assert rows["Marco Castello"].section == "removed"
    client.post(f"/artists/import/{imp_id}/confirm", data={"c": [rows["I Cani"].id]})
    db.expire_all()
    castello = db.query(Follow).join(Artist).filter(Artist.name == "Marco Castello").one()
    assert castello.state == "removed"

    imp_id = _upload(client, payload).json()["id"]
    drain(db)
    chosen = rows_by_name(db, imp_id)["Marco Castello"].id
    client.post(f"/artists/import/{imp_id}/confirm", data={"c": [chosen]})
    db.expire_all()
    castello = db.query(Follow).join(Artist).filter(Artist.name == "Marco Castello").one()
    assert (castello.state, castello.source) == ("active", "import")


def test_only_a_ready_import_can_be_confirmed(client, db, alice, payload, web):
    imp_id = _upload(client, payload).json()["id"]
    chosen = [c.id for c in db.get(SpotifyImport, imp_id).candidates]
    resp = client.post(f"/artists/import/{imp_id}/confirm", data={"c": chosen}, follow_redirects=False)
    assert resp.headers["location"] == "/artists"
    assert db.query(Follow).count() == 0 and db.get(SpotifyImport, imp_id) is not None


def test_discard_is_for_the_owner(client, db, alice, payload):
    imp_id = _upload(client, payload).json()["id"]
    client.post("/logout")
    make_user(db, username="bob", password="testpass123")
    login(client, "bob", "testpass123")
    client.post(f"/artists/import/{imp_id}/discard")
    assert db.get(SpotifyImport, imp_id) is not None

    client.post("/logout")
    login(client, "alice", "testpass123")
    resp = client.post(f"/artists/import/{imp_id}/discard", follow_redirects=False)
    assert resp.headers["location"] == "/artists"
    db.expire_all()
    assert db.query(SpotifyImport).count() == db.query(ImportCandidate).count() == 0
    assert client.get(f"/api/import/{imp_id}/status").status_code == 404


def test_artists_page_entry_and_banners(client, db, alice, payload, web, monkeypatch):
    page_html = client.get("/artists").text
    assert 'href="/artists/import"' in page_html and "Importa da Spotify" in page_html

    imp_id = _upload(client, payload).json()["id"]
    page_html = client.get("/artists").text
    assert "Sto controllando gli artisti" in page_html and f'href="/artists/import/{imp_id}"' in page_html
    assert 'href="/artists/import"' not in page_html
    drain(db)
    assert "è pronta: scegli chi seguire" in client.get("/artists").text

    monkeypatch.setattr(
        webapp.pipeline, "scan_queue", lambda db, days: {"new": 120, "imports_wait": False}
    )
    page_html = client.get("/artists?imported=4").text
    assert "Aggiunti 4 artisti. Cerco i loro concerti: le date arrivano entro circa 30 minuti." in page_html
    assert "Nessun artista nuovo" in client.get("/artists?imported=0").text


def test_the_spotify_panel_tells_where_the_import_stands(client, db, alice, payload, web):
    def panel():
        page_html = client.get("/artists").text
        assert 'id="spotify-open"' in page_html
        start = page_html.index('<dialog id="spotify-dialog"')
        return " ".join(page_html[start:page_html.index("</dialog>", start)].split())

    def button():
        # Exact text, so no stray blank from the template is missed.
        return re.search(r'<a href="([^"]+)"[^>]*>([^<]*)</a>', panel()).groups()

    assert "Non hai ancora importato i tuoi ascolti." in panel()
    assert button() == ("/artists/import", "Importa da Spotify")

    imp_id = _upload(client, payload).json()["id"]
    assert "Sto controllando gli artisti del file che hai caricato." in panel()
    assert button() == (f"/artists/import/{imp_id}", "Vedi a che punto sono")
    db.query(SpotifyImport).update({"status": "failed"})
    db.commit()
    assert "si è interrotto" in panel() and button() == (f"/artists/import/{imp_id}", "Riprendi")
    # Throwing an import away leaves no trace.
    client.post(f"/artists/import/{imp_id}/discard")
    db.expire_all()
    assert "Non hai ancora importato" in panel() and db.get(User, alice.id).spotify_imported_at is None

    imp_id = ready_import(client, db, alice, payload)
    assert "Ho finito di controllare i tuoi artisti: scegli chi seguire." in panel()
    assert button() == (f"/artists/import/{imp_id}", "Scegli chi seguire")
    one = rows_by_name(db, imp_id)["Marco Castello"].id
    client.post(f"/artists/import/{imp_id}/confirm", data={"c": [one]})
    db.expire_all()
    user = db.get(User, alice.id)
    assert user.spotify_listened_to == "2026-06"
    day = webapp._it_local_date(user.spotify_imported_at)
    assert f"Ultima importazione: {day}, con gli ascolti fino a giugno 2026." in panel()
    assert button() == ("/artists/import", "Importa di nuovo")


def test_the_link_under_the_list_moved_to_the_panel(client, db, alice):
    page_html = client.get("/artists").text
    # The Spotify mark in our own colours.
    assert 'class="fill-primary"' in page_html and 'class="stroke-background"' in page_html
    assert "#1DB954" not in page_html
    assert page_html.count('href="/artists/import"') == 2  # the panel, and the empty page's button
    follow(db, alice, "Marco Castello", deezer_id=200)
    page_html = client.get("/artists").text
    assert page_html.count('href="/artists/import"') == 1
    assert "Importa artisti da Spotify" not in page_html


def test_migration_dates_imports_confirmed_before_the_record(db):
    from sqlalchemy import inspect

    from poghiamo.database.engine import _run_migrations, engine

    bob = make_user(db, username="bob")
    for name, source, when in [
        ("Marco Castello", "import", datetime(2026, 12, 19, 16, 1)),
        ("Vecchio Amore", "import", datetime(2026, 8, 17, 10, 0)),  # a removed follow brought back
        ("Diodato", "manual", datetime(2026, 12, 20, 9, 0)),
    ]:
        artist = Artist(name=name, name_normalized=name.lower())
        db.add(artist)
        db.flush()
        db.add(Follow(user_id=bob.id, artist_id=artist.id, source=source, created_at=when))
    make_user(db, username="carol")
    db.commit()
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE users DROP COLUMN spotify_imported_at"))
        conn.execute(text("ALTER TABLE users DROP COLUMN spotify_listened_to"))

    _run_migrations()
    _run_migrations()  # idempotent

    columns = [c["name"] for c in inspect(engine).get_columns("users")]
    assert "spotify_imported_at" in columns and "spotify_listened_to" in columns
    with engine.begin() as conn:
        rows = dict(conn.execute(text("SELECT username, spotify_imported_at FROM users WHERE username IN ('bob', 'carol')")).all())
        assert conn.execute(text("SELECT COUNT(*) FROM users WHERE spotify_listened_to IS NOT NULL")).scalar() == 0
    assert rows["bob"].startswith("2026-12-19 16:01") and rows["carol"] is None


@pytest.mark.parametrize(
    "new, wait, text",
    [
        (5, False, "arrivano tra pochi minuti"),
        (100, False, "arrivano entro circa 25 minuti"),
        (250, False, "arrivano entro circa un'ora"),
        (600, False, "arrivano entro circa 2 ore"),
        (600, True, "arriveranno, ma ora la ricerca va più piano del solito"),
    ],
)
def test_first_scans_eta(monkeypatch, new, wait, text):
    monkeypatch.setattr(webapp.pipeline, "scan_queue", lambda db, days: {"new": new, "imports_wait": wait})
    monkeypatch.setattr(webapp, "_FIRST_SCAN_SECONDS", 15)
    assert webapp._first_scans_eta(None) == text


@pytest.mark.parametrize(
    "hours, text", [(0.4, "meno di un'ora"), (1.0, "1 ora"), (2.5, "2,5 ore"), (4.0, "4 ore"), (53.4, "53 ore")]
)
def test_hours_in_italian(hours, text):
    assert webapp._hours_it(hours) == text


def test_privacy_page_describes_the_import(client, alice):
    page_html = client.get("/privacy").text
    assert "Importazione da Spotify" in page_html and "sette giorni dopo il caricamento" in page_html
    assert "collegherai Spotify" not in page_html
