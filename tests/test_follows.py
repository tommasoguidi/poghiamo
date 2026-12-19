"""Following an artist: one helper for the search add, custom events and imports."""

import datetime as dt

from conftest import login, make_user

from poghiamo.database.models import FOLLOW_FROM_IMPORT, Artist, Follow
from poghiamo.services.follows import follow_artist


def test_the_artist_is_found_by_deezer_id_then_by_name(db):
    user = make_user(db)
    picked = follow_artist(db, user, "Faccianuvola", deezer_id=42, image_url="https://img.example/f.jpg")
    # Another spelling, same Deezer page: the same artist.
    assert follow_artist(db, user, "Faccia Nuvola", deezer_id=42).id == picked.id
    # Free text, different casing and spacing: the same artist by name.
    assert follow_artist(db, user, "  FACCIANUVOLA ").id == picked.id
    db.commit()
    assert db.query(Artist).count() == 1 and db.query(Follow).count() == 1


def test_a_free_text_artist_gets_the_deezer_page_picked_later(db):
    user = make_user(db)
    typed = follow_artist(db, user, "Rares")
    picked = follow_artist(db, user, "Rares", deezer_id=7, image_url="https://img.example/r.jpg")
    db.commit()
    assert picked.id == typed.id
    assert (picked.deezer_id, picked.image_url) == (7, "https://img.example/r.jpg")


def test_source_rules(db):
    user = make_user(db)
    imported = follow_artist(db, user, "Imported", source=FOLLOW_FROM_IMPORT)
    added = follow_artist(db, user, "Added")
    db.commit()

    def source(artist):
        return db.query(Follow).filter(Follow.artist_id == artist.id).one().source

    assert source(imported) == FOLLOW_FROM_IMPORT and source(added) == "manual"
    # Added by hand after the import: it moves up the scan queue.
    follow_artist(db, user, "Imported")
    # An import never demotes an add by hand.
    follow_artist(db, user, "Added", source=FOLLOW_FROM_IMPORT)
    db.commit()
    assert source(imported) == "manual" and source(added) == "manual"


def test_a_removed_follow_comes_back_as_the_same_row(db):
    user = make_user(db)
    artist = follow_artist(db, user, "Tamango")
    db.commit()
    follow = db.query(Follow).one()
    follow.state, follow.removed_at = "removed", dt.datetime.now(dt.timezone.utc)
    db.commit()

    follow_artist(db, user, "Tamango", source=FOLLOW_FROM_IMPORT)
    db.commit()
    follow = db.query(Follow).one()
    assert (follow.artist_id, follow.state, follow.removed_at) == (artist.id, "active", None)
    assert follow.source == FOLLOW_FROM_IMPORT


def test_a_custom_event_follows_like_the_search_add(client, db):
    make_user(db, username="alice", password="testpass123")
    login(client, "alice", "testpass123")
    client.post("/artists/add", data={"name": "Rares"}, follow_redirects=False)
    client.post(
        "/events/create",
        data={"artist_name": "rares", "date": "2030-05-01", "city": "Torino", "deezer_id": "7"},
        follow_redirects=False,
    )
    artist = db.query(Artist).one()
    assert artist.deezer_id == 7  # backfilled, as the search add does
    assert db.query(Follow).one().source == "manual"
