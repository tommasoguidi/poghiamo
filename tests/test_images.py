"""Artist pictures go through our server: pages never point the browser at Deezer."""

import datetime as dt
import os
import time

import pytest
from conftest import login, make_user

from poghiamo.database.models import Artist, Event, Follow
from poghiamo.services import artist_search, images

HASH = "a2a4c902e7398007eb856d979b2c0cbb"
DEEZER = f"https://cdn-images.dzcdn.net/images/artist/{HASH}/250x250-000000-80-0-0.jpg"
LOCAL = f"/img/artist/{HASH}.jpg"
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 2000


class Answer:
    def __init__(self, status, body):
        self.status_code, self.body = status, body

    def iter_content(self, size):
        for i in range(0, len(self.body), size):
            yield self.body[i : i + size]

    def close(self):
        pass


class Upstream:
    def __init__(self):
        self.status, self.body, self.calls = 200, JPEG, []

    def get(self, url, timeout=None, stream=False):
        self.calls.append(url)
        return Answer(self.status, self.body)


@pytest.fixture
def upstream(monkeypatch, tmp_path):
    fake = Upstream()
    monkeypatch.setattr(images, "_http", fake)
    monkeypatch.setattr(images, "IMAGE_CACHE_DIR", str(tmp_path / "cache"))
    images._misses.clear()
    monkeypatch.setitem(images._files, "at", float("-inf"))
    return fake


@pytest.fixture
def alice(client, db):
    user = make_user(db, username="alice", password="testpass123")
    login(client, "alice", "testpass123")
    return user


@pytest.mark.parametrize(
    "url, local",
    [
        (DEEZER, LOCAL),
        (f"https://e-cdns-images.dzcdn.net/images/artist/{HASH}/56x56-000000-80-0-0.jpg", LOCAL),
        (f"https://cdn-images.dzcdn.net/images/artist/{HASH}/1000x1000-000000-80-0-0.jpg", LOCAL),
        (DEEZER + "?x=1", None),
        (DEEZER.replace("https://", "http://"), None),
        (DEEZER.replace("cdn-images.dzcdn.net", "cdn-images.dzcdn.net.evil.test"), None),
        ("https://cdn-images.dzcdn.net/images/artist//250x250-000000-80-0-0.jpg", None),  # no picture
        (f"https://cdn-images.dzcdn.net/images/cover/{HASH}/250x250-000000-80-0-0.jpg", None),
        ("https://tracker.test/pixel.jpg", None),
        ("", None),
        (None, None),
    ],
)
def test_only_deezer_artist_pictures_get_our_address(url, local):
    assert images.local_url(url) == local


def test_a_picture_is_fetched_once_then_served_from_disk(client, alice, upstream):
    first = client.get(LOCAL)
    assert first.status_code == 200 and first.content == JPEG
    assert first.headers["content-type"] == "image/jpeg"
    assert "immutable" in first.headers["cache-control"]
    assert client.get(LOCAL).content == JPEG
    assert upstream.calls == [images.UPSTREAM.format(HASH)]


@pytest.mark.parametrize(
    "status, body",
    [
        (404, b""),
        (200, b"<html>not an image</html>"),
        (200, b"\x89PNG\r\n\x1a\n" + b"\x00" * 100),
        (200, b"\xff\xd8\xff" + b"\x00" * images.MAX_BYTES),
    ],
    ids=["missing", "html", "png", "too-big"],
)
def test_what_is_not_a_small_jpeg_is_not_served(client, alice, upstream, tmp_path, status, body):
    upstream.status, upstream.body = status, body
    resp = client.get(LOCAL)
    assert resp.status_code == 404 and resp.headers["cache-control"] == "no-store"
    assert not (tmp_path / "cache").exists() or not any((tmp_path / "cache").iterdir())
    client.get(LOCAL)
    assert len(upstream.calls) == 1  # not asked again for a while


@pytest.mark.parametrize("name", ["A2A4C902E7398007EB856D979B2C0CBB", "g" * 32, "abc", "..%2F..%2Fsecret"])
def test_malformed_names_never_reach_deezer(client, alice, upstream, name):
    assert client.get(f"/img/artist/{name}.jpg").status_code == 404
    assert upstream.calls == []


def test_a_full_cache_fetches_no_more(client, alice, upstream, monkeypatch):
    monkeypatch.setattr(images, "MAX_FILES", 1)
    assert client.get(LOCAL).status_code == 200
    other = "b" * 32
    assert client.get(f"/img/artist/{other}.jpg").status_code == 404
    assert client.get(LOCAL).status_code == 200  # what is cached is still served
    assert upstream.calls == [images.UPSTREAM.format(HASH)]


def test_pictures_are_for_logged_in_users(client, upstream):
    resp = client.get(LOCAL, follow_redirects=False)
    assert resp.status_code == 303 and upstream.calls == []


def test_pages_show_pictures_from_our_address(client, db, alice):
    shown = Artist(name="Camomilla", name_normalized="camomilla", image_url=DEEZER, resolution_status="matched")
    odd = Artist(name="Zibibbo", name_normalized="zibibbo", image_url="https://tracker.test/pixel.jpg",
                 resolution_status="matched")
    db.add_all([shown, odd])
    db.flush()
    db.add_all([Follow(user_id=alice.id, artist_id=shown.id), Follow(user_id=alice.id, artist_id=odd.id)])
    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    db.add(Event(artist_id=shown.id, date=dt.date.today() + dt.timedelta(days=30), venue="Arci", city="Firenze",
                 city_normalized="firenze", first_seen_at=now, last_seen_at=now))
    db.commit()
    for path in ("/artists", f"/artists/{shown.id}", f"/artists/{odd.id}"):
        page = client.get(path).text
        assert "dzcdn" not in page and "tracker.test" not in page, path
    assert LOCAL in client.get("/artists").text
    detail = client.get(f"/artists/{shown.id}").text
    assert detail.count(LOCAL) >= 2  # the header and the concert card


def test_search_results_carry_both_addresses(client, alice, monkeypatch):
    monkeypatch.setattr(
        artist_search,
        "search_deezer",
        lambda q: [artist_search.ArtistSuggestion(deezer_id=1, name="Camomilla", image_url=DEEZER)],
    )
    result = client.get("/api/artists/search?q=camo").json()["results"][0]
    # The page shows ours; the add form stores Deezer's, which pages turn into ours.
    assert (result["image"], result["image_url"]) == (LOCAL, DEEZER)


def test_nightly_prune(upstream, tmp_path):
    folder = tmp_path / "cache"
    folder.mkdir()
    now = time.time()
    ages = {"old.jpg": 31 * 86400, "fresh.jpg": 86400, "crash.part": 7200, "writing.part": 10}
    for name, age in ages.items():
        (folder / name).write_bytes(b"x")
        os.utime(folder / name, (now - age, now - age))
    assert images.prune(now) == 2
    assert sorted(p.name for p in folder.iterdir()) == ["fresh.jpg", "writing.part"]
