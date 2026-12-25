"""Following an artist, the same way from every entry point: the search box, a
custom event, the Spotify import, and the admin's artists.

The artist is shared across users and found by Deezer id first, then by
normalized name, so a free-text add and a pick from the suggestions land on the
same row. The web never scans nor asks MusicBrainz: a new artist waits, never
scanned and 'pending', for the scheduler's lanes.
"""

from __future__ import annotations

from sqlalchemy import select

from poghiamo.database.models import FOLLOWED_IN_BULK, Artist, Follow
from poghiamo.services.artist_search import normalize_name


def find_or_create_artist(
    db, name: str, *, deezer_id: int | None = None, image_url: str | None = None
) -> Artist:
    normalized = normalize_name(name)
    artist = None
    if deezer_id is not None:
        artist = db.query(Artist).filter(Artist.deezer_id == deezer_id).first()
    if artist is None:
        artist = db.query(Artist).filter(Artist.name_normalized == normalized).first()
    if artist is None:
        artist = Artist(
            name=name, name_normalized=normalized, deezer_id=deezer_id, image_url=image_url or None
        )
        db.add(artist)
        db.flush()
    elif artist.deezer_id is None and deezer_id is not None:
        # A free-text artist now picked from the suggestions gets its Deezer page.
        artist.deezer_id = deezer_id
        if not artist.image_url and image_url:
            artist.image_url = image_url
    return artist


def follow_artist(
    db,
    user,
    name: str,
    *,
    deezer_id: int | None = None,
    image_url: str | None = None,
    source: str = "manual",
) -> Artist:
    """Make the user's follow of this artist active and return the artist, found
    or created from its name and Deezer page. The caller commits."""
    artist = find_or_create_artist(db, name, deezer_id=deezer_id, image_url=image_url)
    follow_known_artist(db, user, artist, source=source)
    return artist


def follow_known_artist(db, user, artist: Artist, *, source: str = "manual") -> None:
    """The same for an artist already at hand. The caller commits.

    A removed follow comes back as the same row. On a follow already active,
    an add by hand wins over a bulk one, so the artist moves up the scan queue;
    a bulk one never demotes an add by hand."""
    follow = (
        db.query(Follow).filter(Follow.user_id == user.id, Follow.artist_id == artist.id).first()
    )
    if follow is None:
        db.add(Follow(user_id=user.id, artist_id=artist.id, source=source))
        # The session does not autoflush: without this, a second call in the
        # same transaction (an import confirming many rows) would not see the
        # row and would insert a duplicate.
        db.flush()
    elif follow.state != "active":
        follow.state = "active"
        follow.removed_at = None
        follow.source = source
    elif source not in FOLLOWED_IN_BULK:
        follow.source = source


def followed_artist_ids():
    """Subquery: the artists with at least one active follow."""
    return select(Follow.artist_id).where(Follow.state == "active").distinct()


def added_by_hand():
    """Correlated EXISTS on Artist: the artist has an active follow that was not
    made in bulk (an add from search, a custom event). The scheduler's lanes
    serve these artists before the ones followed only in bulk."""
    return (
        select(Follow.id)
        .where(
            Follow.artist_id == Artist.id,
            Follow.state == "active",
            Follow.source.not_in(FOLLOWED_IN_BULK),
        )
        .exists()
    )
