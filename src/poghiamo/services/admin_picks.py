"""The admin's artists, offered to the other users to follow in a few taps
("Fidati di <admin>"), for those who do not want to go through the Spotify
export.

Nothing is stored: the page is built from what the admin follows now, so
opening it again later shows what the admin added since. A pick is an ordinary
follow, and what the admin does afterwards does not touch it.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.orm import joinedload

from poghiamo import geo
from poghiamo.database.models import FOLLOW_FROM_ADMIN, Artist, Event, Follow, User
from poghiamo.services import feed
from poghiamo.services.follows import follow_known_artist

SPOTIFY_PITCH = "Troppo sbatti Spotify? Fidati di {admin}."
PITCH = "Non sai da dove partire? Fidati di {admin}."

# In page order. "near" exists only for users who have set their zones.
SECTIONS = ("near", "dates", "no_dates", "removed", "followed")


@dataclass
class Pick:
    artist: Artist
    dates: int  # upcoming ones, all over Italy
    dates_near: int  # of those, in the user's zones
    next_event: Event | None  # the next one, in the user's zones when there is any


def trusted_admin(db, user) -> User | None:
    """The admin whose artists are offered to this user: the first one, and only
    while they follow someone. None for that admin."""
    admin = db.query(User).filter(User.is_admin).order_by(User.id).first()
    if admin is None or admin.id == user.id:
        return None
    if db.query(Follow.id).filter_by(user_id=admin.id, state="active").first() is None:
        return None
    return admin


def pitch(admin: User, *, spotify: bool = False) -> str:
    """The line that offers the admin's artists, next to Spotify or on its own."""
    return (SPOTIFY_PITCH if spotify else PITCH).format(admin=admin.username)


def _admin_artists(db, admin: User) -> list[Artist]:
    follows = (
        db.query(Follow)
        .options(joinedload(Follow.artist))
        .join(Artist, Follow.artist_id == Artist.id)
        .filter(Follow.user_id == admin.id, Follow.state == "active")
        .order_by(Artist.name_normalized)
    )
    return [f.artist for f in follows]


def review(db, user, admin: User) -> dict[str, list[Pick]]:
    """The admin's artists by section, each section in name order."""
    artists = _admin_artists(db, admin)
    states = dict(db.query(Follow.artist_id, Follow.state).filter(Follow.user_id == user.id).all())
    events = feed.upcoming_by_artist(db, [a.id for a in artists])
    zones = bool(user.regions or user.provinces)
    out: dict[str, list[Pick]] = {s: [] for s in SECTIONS}
    for artist in artists:
        dates = events.get(artist.id, [])
        near = [
            e for e in dates if zones and geo.area_matches(user.regions, user.provinces, e.region, e.province)
        ]
        state = states.get(artist.id)
        if state == "active":
            section = "followed"
        elif state == "removed":
            section = "removed"
        else:
            section = "near" if near else "dates" if dates else "no_dates"
        out[section].append(Pick(artist, len(dates), len(near), next(iter(near or dates), None)))
    return out


def confirm(db, user, admin: User, artist_ids: set[int]) -> int:
    """Follow the chosen artists and return how many are new to the user. Only
    artists the admin follows count, whatever ids were sent; one the user had
    removed comes back only because it was chosen. The caller commits."""
    already = feed.followed_artist_ids(db, user)
    chosen = [a for a in _admin_artists(db, admin) if a.id in artist_ids and a.id not in already]
    for artist in chosen:
        follow_known_artist(db, user, artist, source=FOLLOW_FROM_ADMIN)
    return len(chosen)
