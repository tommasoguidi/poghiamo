"""Read queries for the Concerti feed, the Calendario section and artist pages.

Area filtering (region OR province, empty = all Italy) is done in Python via
geo.area_matches, since its "empty means everything" semantics don't map cleanly
to SQL; volumes here are tiny (a user's followed artists), so this is fine.
"""

from __future__ import annotations

import datetime as dt

from sqlalchemy import func, select
from sqlalchemy.orm import joinedload

from poghiamo import geo
from poghiamo.config import EVENT_STALE_DAYS
from poghiamo.database.models import Event, Follow, SavedEvent


def now_utc_naive() -> dt.datetime:
    """Naive-UTC 'now', matching how timestamps read back from SQLite so that
    comparisons never mix aware and naive datetimes."""
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


def followed_artist_ids(db, user) -> set[int]:
    return set(
        db.execute(
            select(Follow.artist_id).where(Follow.user_id == user.id, Follow.state == "active")
        ).scalars()
    )


def saved_event_ids(db, user) -> set[int]:
    return set(
        db.execute(select(SavedEvent.event_id).where(SavedEvent.user_id == user.id)).scalars()
    )


def _load(db, whereclause, order):
    return (
        db.execute(
            select(Event)
            .options(joinedload(Event.artist), joinedload(Event.sources))
            .where(whereclause)
            .order_by(order)
        )
        .unique()
        .scalars()
        .all()
    )


def annotate(events, *, last_seen, saved_ids, user=None):
    """Attach transient display flags used by the templates."""
    stale_before = now_utc_naive() - dt.timedelta(days=EVENT_STALE_DAYS)
    today = dt.date.today()
    uid = getattr(user, "id", None)
    is_admin = getattr(user, "is_admin", False)
    for e in events:
        e.is_new = last_seen is None or (e.first_seen_at is not None and e.first_seen_at > last_seen)
        e.is_saved = e.id in saved_ids
        e.is_past = e.date < today  # dims the card (Calendario keeps past concerts)
        e.is_custom = e.added_by_user_id is not None
        # "Da ricontrollare" is about upcoming concerts the sources stopped
        # listing. Sources drop a concert once it has happened, and never list
        # the ones added by hand, so neither kind can be stale.
        e.is_stale = (
            not e.is_past
            and not e.is_custom
            and e.last_seen_at is not None
            and e.last_seen_at < stale_before
        )
        e.can_delete = e.is_custom and (is_admin or e.added_by_user_id == uid)
    return events


def unplaced_events(db):
    """Upcoming events whose province and region could not be resolved: the
    area filter hides them from everyone who has set zones."""
    return _load(db, Event.region.is_(None) & (Event.date >= dt.date.today()), Event.date.asc())


def feed_events(db, user, all_italy: bool = False):
    """Upcoming events for the user's followed artists, area-filtered by default."""
    ids = followed_artist_ids(db, user)
    if not ids:
        return []
    events = _load(db, (Event.artist_id.in_(ids)) & (Event.date >= dt.date.today()), Event.date.asc())
    if not all_italy:
        events = [
            e for e in events if geo.area_matches(user.regions, user.provinces, e.region, e.province)
        ]
    return events


def feed_split(db, user):
    """Upcoming events for followed artists, split into (in the user's areas,
    elsewhere). With no area set, nothing is 'in zona' and everything falls
    under 'altre' (the Concerti page then invites the user to set their zones)."""
    events = feed_events(db, user, all_italy=True)
    if not (user.regions or user.provinces):
        return [], events
    in_zona, altre = [], []
    for e in events:
        if geo.area_matches(user.regions, user.provinces, e.region, e.province):
            in_zona.append(e)
        else:
            altre.append(e)
    return in_zona, altre


def calendar_events(db, user):
    """The user's saved events, split into (upcoming, past-most-recent-first)."""
    ids = saved_event_ids(db, user)
    if not ids:
        return [], []
    events = _load(db, Event.id.in_(ids), Event.date.asc())
    today = dt.date.today()
    upcoming = [e for e in events if e.date >= today]
    past = [e for e in reversed(events) if e.date < today]
    return upcoming, past


def saved_events_chrono(db, user):
    """All the user's saved events, oldest first (for a single timeline view)."""
    ids = saved_event_ids(db, user)
    if not ids:
        return []
    return _load(db, Event.id.in_(ids), Event.date.asc())


def calendar_month_groups(db, user):
    """Month groups of the user's saved events (chronological), each tagged
    is_past / is_current, with `anchor` on the current-or-next month so the view
    can focus there on load."""
    events = saved_events_chrono(db, user)
    today = dt.date.today()
    cur = (today.year, today.month)
    groups = []
    anchor_done = False
    for first, evs in group_by_month(events):
        ym = (first.year, first.month)
        is_past = ym < cur
        g = {"first": first, "events": evs, "is_past": is_past, "is_current": ym == cur, "anchor": False}
        if not is_past and not anchor_done:
            g["anchor"] = True
            anchor_done = True
        groups.append(g)
    return groups


def group_by_month(events):
    """Ordered [(date-of-first-in-month, [events]), ...], preserving input order."""
    groups: list[tuple[dt.date, list]] = []
    for e in events:
        key = (e.date.year, e.date.month)
        if groups and (groups[-1][0].year, groups[-1][0].month) == key:
            groups[-1][1].append(e)
        else:
            groups.append((e.date, [e]))
    return groups


def artist_events(db, artist_id: int):
    """All upcoming events for one artist (not area-filtered: it's the artist's page)."""
    return _load(db, (Event.artist_id == artist_id) & (Event.date >= dt.date.today()), Event.date.asc())


def upcoming_by_artist(db, artist_ids) -> dict[int, list[Event]]:
    """The dates the page of each of these artists lists, soonest first, by the
    same rule as artist_events. Artists with none are left out."""
    if not artist_ids:
        return {}
    query = (
        select(Event)
        .where(Event.artist_id.in_(artist_ids), Event.date >= dt.date.today())
        .order_by(Event.date)
    )
    by_artist: dict[int, list[Event]] = {}
    for event in db.execute(query).scalars():
        by_artist.setdefault(event.artist_id, []).append(event)
    return by_artist


def upcoming_date_counts(db, artist_ids) -> dict[int, int]:
    """How many dates the page of each of these artists lists, by the same rule
    as artist_events. Artists with none are left out."""
    if not artist_ids:
        return {}
    query = (
        select(Event.artist_id, func.count())
        .where(Event.artist_id.in_(artist_ids), Event.date >= dt.date.today())
        .group_by(Event.artist_id)
    )
    return dict(db.execute(query).all())
