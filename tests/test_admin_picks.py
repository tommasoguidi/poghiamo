"""The admin's artists offered to the other users ("Fidati di <admin>")."""

import datetime as dt
import re

import pytest
from conftest import login, make_user
from sqlalchemy import select

from poghiamo.database.models import FOLLOW_FROM_ADMIN, Artist, Event, Follow, Notification, PushSubscription
from poghiamo.services import admin_picks, notifications
from poghiamo.services.feed import now_utc_naive
from poghiamo.services.follows import added_by_hand, follow_known_artist

SOON = dt.date.today() + dt.timedelta(days=20)


@pytest.fixture
def admin(db):
    return make_user(db, username="masa", is_admin=True)


@pytest.fixture
def alice(client, db, admin):
    user = make_user(db)
    login(client, "alice", "testpass123")
    return user


def _artist(db, name, *followers, dates=(), scanned=True):
    """An artist followed by these users; dates are (days from SOON, city, province, region)."""
    artist = Artist(name=name, name_normalized=name.lower(), last_scanned_at=now_utc_naive() if scanned else None)
    db.add(artist)
    db.flush()
    for user in followers:
        db.add(Follow(user_id=user.id, artist_id=artist.id))
    for days, city, province, region in dates:
        db.add(Event(artist_id=artist.id, date=SOON + dt.timedelta(days=days), city=city,
                     city_normalized=city.lower(), province=province, region=region,
                     first_seen_at=now_utc_naive() - dt.timedelta(hours=1), last_seen_at=now_utc_naive()))
    db.commit()
    return artist


MILANO = ("Milano", "MI", "Lombardia")
ROMA = ("Roma", "RM", "Lazio")


def _names(sections):
    return {key: [p.artist.name for p in rows] for key, rows in sections.items() if rows}


def _follow(db, user, artist):
    return db.execute(
        select(Follow).where(Follow.user_id == user.id, Follow.artist_id == artist.id)
    ).scalar_one_or_none()


def test_sections_follow_the_zones_and_what_the_user_did(db, admin, alice):
    alice.regions = ["Lombardia"]
    both = _artist(db, "Both", admin, dates=[(0, *ROMA), (5, *MILANO), (9, *MILANO)])
    _artist(db, "Away", admin, dates=[(1, *ROMA)])
    _artist(db, "Quiet", admin)
    _artist(db, "Shared", admin, alice, dates=[(0, *MILANO)])
    removed = _artist(db, "Dropped", admin, alice, dates=[(0, *MILANO)])
    _artist(db, "Only Alice", alice)
    _follow(db, alice, removed).state = "removed"
    db.commit()

    sections = admin_picks.review(db, alice, admin)
    assert _names(sections) == {
        "near": ["Both"], "dates": ["Away"], "no_dates": ["Quiet"], "removed": ["Dropped"], "followed": ["Shared"],
    }
    [pick] = sections["near"]
    # The next date shown is the first in the user's zones, not the first of all.
    assert (pick.artist.id, pick.dates, pick.dates_near, pick.next_event.city) == (both.id, 3, 2, "Milano")

    alice.regions = []
    assert _names(admin_picks.review(db, alice, admin))["dates"] == ["Away", "Both"]


def test_the_page_offers_and_ticks_nobody(client, db, admin, alice):
    _artist(db, "Faccianuvola", admin, dates=[(0, *MILANO)])
    _artist(db, "Nuovissimo", admin, scanned=False)
    page = client.get("/artists/picks").text
    assert "Fidati di masa" in page
    assert "Faccianuvola" in page and "1 data in arrivo" in page
    assert "Sto ancora cercando le date" in page
    assert not re.search(r"<input[^>]*\bchecked\b", page)


def test_confirm_follows_only_what_the_admin_follows(client, db, admin, alice):
    chosen = _artist(db, "Chosen", admin)
    left = _artist(db, "Left", admin)
    dropped = _artist(db, "Dropped", admin, alice)
    shared = _artist(db, "Shared", admin, alice)
    stranger = _artist(db, "Stranger", make_user(db, username="bob"))
    _follow(db, alice, dropped).state = "removed"
    db.commit()

    ids = [chosen.id, dropped.id, shared.id, stranger.id, 9999]
    resp = client.post("/artists/picks", data={"a": ids}, follow_redirects=False)
    assert resp.headers["location"] == "/artists?picked=2"
    db.expire_all()
    assert (_follow(db, alice, chosen).state, _follow(db, alice, chosen).source) == ("active", FOLLOW_FROM_ADMIN)
    assert _follow(db, alice, dropped).state == "active"
    assert _follow(db, alice, shared).source == "manual"
    assert _follow(db, alice, left) is None
    assert _follow(db, alice, stranger) is None
    assert "Aggiunti 2 artisti, garantisce masa" in client.get("/artists?picked=2").text


def test_nothing_chosen_changes_nothing(client, db, admin, alice):
    _artist(db, "Faccianuvola", admin)
    assert client.post("/artists/picks", follow_redirects=False).headers["location"] == "/artists?picked=0"
    assert db.query(Follow).filter_by(user_id=alice.id).count() == 0


def test_the_users_choice_outlives_the_admins(client, db, admin, alice):
    artist = _artist(db, "Faccianuvola", admin)
    client.post("/artists/picks", data={"a": [artist.id]})
    _follow(db, admin, artist).state = "removed"
    db.commit()
    assert _follow(db, alice, artist).state == "active"


def test_everything_followed_already(client, db, admin, alice):
    _artist(db, "Shared", admin, alice)
    page = client.get("/artists/picks").text
    assert "Niente di nuovo da masa" in page
    assert 'id="pick-dock"' not in page and 'id="pick-blind"' not in page


def test_entry_points(client, db, admin, alice):
    _artist(db, "Faccianuvola", admin)
    for url in ("/artists", "/artists/import"):
        page = client.get(url).text
        assert 'href="/artists/picks"' in page
        assert "Troppo sbatti Spotify? Fidati di masa." in page
    assert "Non sai da dove partire? Fidati di masa." in client.get("/artists/picks").text


def test_not_offered_to_the_admin_nor_when_there_is_nothing_to_offer(client, db, admin, alice):
    # The admin follows nobody yet.
    for url in ("/artists", "/artists/import"):
        assert 'href="/artists/picks"' not in client.get(url).text
    assert client.get("/artists/picks", follow_redirects=False).headers["location"] == "/artists"

    _artist(db, "Faccianuvola", admin)
    client.post("/logout")
    login(client, "masa", "testpass123")
    assert 'href="/artists/picks"' not in client.get("/artists").text
    assert client.get("/artists/picks", follow_redirects=False).headers["location"] == "/artists"
    assert client.post("/artists/picks", data={"a": [1]}, follow_redirects=False).headers["location"] == "/artists"


def test_picks_need_a_login(client):
    assert client.get("/artists/picks", follow_redirects=False).headers["location"] == "/login"
    assert client.post("/artists/picks", data={"a": [1]}, follow_redirects=False).headers["location"] == "/login"


def test_a_username_is_escaped_in_the_pitch(client, db, alice, admin):
    admin.username = "<b>masa</b>"
    _artist(db, "Faccianuvola", admin)
    for url in ("/artists", "/artists/import", "/artists/picks"):
        page = client.get(url).text
        assert "&lt;b&gt;masa" in page and "<b>masa" not in page


def test_a_bulk_pick_waits_behind_the_adds_by_hand_and_never_demotes_one(db, admin, alice):
    artist = _artist(db, "Faccianuvola")
    by_hand = select(Artist.id).where(added_by_hand())
    follow_known_artist(db, alice, artist, source=FOLLOW_FROM_ADMIN)
    db.commit()
    assert db.execute(by_hand).scalars().all() == []
    follow_known_artist(db, alice, artist)
    follow_known_artist(db, alice, artist, source=FOLLOW_FROM_ADMIN)
    db.commit()
    assert _follow(db, alice, artist).source == "manual"
    assert db.execute(by_hand).scalars().all() == [artist.id]


def test_picking_brings_no_push_for_dates_already_known(client, db, admin, alice):
    artist = _artist(db, "Faccianuvola", admin, dates=[(0, *MILANO)])
    db.add(PushSubscription(user_id=alice.id, endpoint="https://push/x", p256dh="k", auth="a"))
    db.commit()
    client.post("/artists/picks", data={"a": [artist.id]})
    notifications.collect(db)
    db.commit()
    assert db.query(Notification).count() == 0


def test_privacy_page_says_the_admins_list_is_visible(client):
    assert "la lista dei tuoi artisti non compare a nessun altro utente" in " ".join(client.get("/privacy").text.split())
