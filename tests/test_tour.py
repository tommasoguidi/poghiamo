"""Guided tour: starts at login until finished or skipped, replayable from settings."""

import re
from datetime import datetime

from sqlalchemy import inspect, text

from conftest import login, make_invite, make_user, signup
from poghiamo.database.models import Artist, Follow, User


def test_signup_starts_the_tour(client, db):
    admin = make_user(db, username="admin", is_admin=True)
    invite = make_invite(db, creator=admin)
    resp = signup(client, invite_code=invite.token)
    assert resp.headers["location"] == "/settings?tour=1"


def test_tour_keeps_starting_until_done_even_after_setting_zones(client, db):
    # Setting zones half-way through used to count as "onboarded"; only
    # finishing or skipping the tour does now.
    user = make_user(db)
    user.regions = ["Toscana"]
    db.commit()
    assert login(client, "alice", "testpass123").headers["location"] == "/settings?tour=1"


def test_finishing_the_tour_stops_it_and_keeps_the_first_date(client, db):
    make_user(db)
    login(client, "alice", "testpass123")

    assert client.post("/tour/done").status_code == 204
    first = db.query(User).one().tour_done_at
    assert first is not None

    client.post("/tour/done")  # replayed from Impostazioni
    db.expire_all()
    assert db.query(User).one().tour_done_at == first

    client.post("/logout")
    assert login(client, "alice", "testpass123").headers["location"] == "/calendario"


def test_marking_the_tour_done_needs_a_login(client):
    resp = client.post("/tour/done", follow_redirects=False)
    assert resp.headers["location"] == "/login"


def test_pages_carry_the_tour_and_settings_can_replay_it(client, db):
    make_user(db)
    login(client, "alice", "testpass123")
    page = client.get("/settings").text
    assert 'href="/settings?tour=1"' in page  # Rivedi
    assert 'done: "/tour/done"' in page
    # Zones, artists, the Spotify button, concerti, and the calendar with the install hint.
    steps = re.findall(r'next: (?:"([^"]+)"|null)', page.split("var TOUR = {")[1].split("var NEWS = {")[0])
    assert steps == ["/artists?tour=2", "/artists?tour=3", "/?tour=4", "/calendario?tour=5", ""]
    assert 'target: "#spotify-open", title: "Oppure parti da Spotify"' in page
    # The step's target is on the Artisti page.
    assert 'id="spotify-open"' in client.get("/artists").text


def _news_pending(client, path="/calendario"):
    page = client.get(path).text
    return re.search(r"var NEWS_PENDING = (true|false);", page).group(1) == "true"


def test_accounts_that_took_the_tour_get_the_news_once(client, db):
    user = make_user(db)
    user.tour_done_at = datetime(2026, 11, 1)
    db.commit()
    login(client, "alice", "testpass123")
    assert _news_pending(client) and _news_pending(client, "/artists")
    page = client.get("/calendario").text
    assert 'title: "Novità: i tuoi artisti da Spotify"' in page and 'done: "/news/done"' in page

    assert client.post("/news/done").status_code == 204
    db.expire_all()
    assert db.get(User, user.id).news_seen == 1
    assert not _news_pending(client)


def test_new_accounts_see_the_news_in_the_full_tour_only(client, db):
    make_user(db)
    login(client, "alice", "testpass123")
    assert not _news_pending(client)  # the full tour comes first
    client.post("/tour/done")
    assert not _news_pending(client)  # and it already showed the Spotify button
    db.expire_all()
    assert db.query(User).one().news_seen == 1


def test_marking_the_news_seen_needs_a_login(client):
    resp = client.post("/news/done", follow_redirects=False)
    assert resp.headers["location"] == "/login"
    assert "NEWS_PENDING" not in client.get("/login").text  # no tours without a user


def test_migration_spares_the_news_to_who_already_imported(db):
    from poghiamo.database.engine import _run_migrations, engine

    for name, imported in (("used", datetime(2026, 12, 19, 16, 1)), ("not_yet", None)):
        user = User(username=name, hashed_password="x", tour_done_at=datetime(2026, 11, 1))
        user.spotify_imported_at = imported
        db.add(user)
    db.commit()
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE users DROP COLUMN news_seen"))

    _run_migrations()
    _run_migrations()  # idempotent

    with engine.begin() as conn:
        rows = dict(conn.execute(text("SELECT username, news_seen FROM users")).all())
    assert rows == {"used": 1, "not_yet": 0}


def test_migration_marks_set_up_accounts_as_done():
    from poghiamo.database.engine import SessionLocal, _run_migrations, engine

    with SessionLocal() as s:
        zones, follows, fresh = (User(username=n, hashed_password="x") for n in ("z", "f", "n"))
        zones.regions = ["Lazio"]
        artist = Artist(name="Rares", name_normalized="rares")
        s.add_all([zones, follows, fresh, artist])
        s.flush()
        s.add(Follow(user_id=follows.id, artist_id=artist.id, state="active"))
        s.commit()

    # Put users back the way it was before the column existed.
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE users DROP COLUMN tour_done_at"))

    _run_migrations()

    assert "tour_done_at" in [c["name"] for c in inspect(engine).get_columns("users")]
    with engine.begin() as conn:
        rows = dict(conn.execute(text("SELECT username, tour_done_at IS NOT NULL FROM users")).all())
    assert rows == {"z": 1, "f": 1, "n": 0}
    _run_migrations()  # idempotent
