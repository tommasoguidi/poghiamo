"""Push notifications to users' devices (Web Push: Android, desktop browsers, and
iPhone/iPad from iOS 16.4 for the app added to the Home Screen).

collect() turns what happened into Notification rows, once per (user, kind, ref):
  new_in_zone     a concert of a followed artist, in the user's zones, first seen
                  after they followed the artist; never a quiet event (the dates of
                  an artist's first scan, or stored before this feature) and never
                  one the user added by hand;
  saved_reminder  a saved concert exactly one week away;
  saved_stale     a saved upcoming concert the sources stopped listing, which is
                  often a cancellation or a change of date;
  ops             the home PC alerts, to admins;
  import_ready    a Spotify import looked up and ready for the user to choose
                  from, queued by services.spotify_import (ref is the import id).
Only users with a subscribed device and that kind switched on get rows; the
import push has no switch, since the user just asked for it.
send_pending() delivers them outside quiet hours (22 to 9, Italian time), one push
per artist when a scan found several dates at once. The import push goes out at
any hour: the user is waiting for it.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
from collections import defaultdict
from zoneinfo import ZoneInfo

from pywebpush import WebPushException, webpush
from sqlalchemy.orm import Session

from poghiamo import geo
from poghiamo.config import EVENT_STALE_DAYS, VAPID_PRIVATE_KEY, VAPID_PUBLIC_KEY, WEBAPP_URL
from poghiamo.database.models import (
    Artist,
    Event,
    Follow,
    Notification,
    OpsEvent,
    PushSubscription,
    SavedEvent,
    User,
)
from poghiamo.services.feed import now_utc_naive

logger = logging.getLogger(__name__)

ROME = ZoneInfo("Europe/Rome")
QUIET_FROM_HOUR, QUIET_TO_HOUR = 22, 9
LOOKBACK = dt.timedelta(days=3)  # how far back collect() looks for new dates
EXPIRE = dt.timedelta(days=3)  # not delivered by then: dropped, it is old news
MAX_ATTEMPTS = 5
TTL_SECONDS = 24 * 3600  # how long the push service keeps it for an offline phone
OPS_KINDS = ("home_down", "home_up", "home_still_down")
EVENT_KINDS = ("new_in_zone", "saved_reminder", "saved_stale")  # ref is an Event id
ANYTIME_KINDS = ("import_ready",)  # sent during quiet hours too

_MONTHS = ["gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno", "luglio",
           "agosto", "settembre", "ottobre", "novembre", "dicembre"]
_WEEKDAYS = ["lunedì", "martedì", "mercoledì", "giovedì", "venerdì", "sabato", "domenica"]


def configured() -> bool:
    return bool(VAPID_PUBLIC_KEY and VAPID_PRIVATE_KEY)


def local_now(now: dt.datetime) -> dt.datetime:
    return now.replace(tzinfo=dt.timezone.utc).astimezone(ROME)


def in_quiet_hours(now: dt.datetime) -> bool:
    hour = local_now(now).hour
    return hour >= QUIET_FROM_HOUR or hour < QUIET_TO_HOUR


# --- collect ---


def collect(db: Session, now: dt.datetime | None = None) -> int:
    """Create the Notification rows owed for what happened; returns how many.
    The caller commits."""
    now = now or now_utc_naive()
    subscribed = {uid for (uid,) in db.query(PushSubscription.user_id).distinct()}
    if not subscribed:
        return 0
    users = {u.id: u for u in db.query(User).filter(User.id.in_(list(subscribed)))}
    today = local_now(now).date()
    added: set[tuple[int, str, int]] = set()

    def add(user_id: int, kind: str, ref: int) -> None:
        key = (user_id, kind, ref)
        if key in added:
            return
        exists = db.query(Notification.id).filter_by(user_id=user_id, kind=kind, ref=ref).first()
        if exists is None:
            db.add(Notification(user_id=user_id, kind=kind, ref=ref, created_at=now))
            added.add(key)

    # New concerts in the user's zones.
    fresh = (
        db.query(Event)
        .filter(~Event.quiet, Event.first_seen_at >= now - LOOKBACK, Event.date >= today)
        .all()
    )
    if fresh:
        followers = defaultdict(list)
        for f in db.query(Follow).filter(
            Follow.state == "active",
            Follow.user_id.in_(list(subscribed)),
            Follow.artist_id.in_({e.artist_id for e in fresh}),
        ):
            followers[f.artist_id].append(f)
        for event in fresh:
            for follow in followers[event.artist_id]:
                user = users[follow.user_id]
                if not user.notify_new_in_zone or event.added_by_user_id == user.id:
                    continue
                # Already there when they started following: not news to them.
                if follow.created_at is not None and event.first_seen_at <= follow.created_at:
                    continue
                if geo.area_matches(user.regions, user.provinces, event.region, event.province):
                    add(user.id, "new_in_zone", event.id)

    saved = db.query(SavedEvent, Event).join(Event, SavedEvent.event_id == Event.id).filter(
        SavedEvent.user_id.in_(list(subscribed))
    )
    # A week before a saved concert.
    for s, event in saved.filter(Event.date == today + dt.timedelta(days=7)):
        if users[s.user_id].notify_saved_reminder:
            add(s.user_id, "saved_reminder", event.id)
    # A saved concert the sources stopped listing (hand-added ones are never listed).
    stale_before = now - dt.timedelta(days=EVENT_STALE_DAYS)
    for s, event in saved.filter(
        Event.date >= today, Event.added_by_user_id.is_(None), Event.last_seen_at < stale_before
    ):
        if users[s.user_id].notify_saved_stale:
            add(s.user_id, "saved_stale", event.id)

    # Home PC alerts, to admins.
    admins = [u for u in users.values() if u.is_admin and u.notify_ops]
    if admins:
        for ops in db.query(OpsEvent).filter(
            OpsEvent.kind.in_(OPS_KINDS), OpsEvent.created_at >= now - dt.timedelta(days=1)
        ):
            for admin in admins:
                add(admin.id, "ops", ops.id)
    db.flush()
    return len(added)


def queue_import_ready(db: Session, user_id: int, import_id: int, now: dt.datetime | None = None) -> bool:
    """Owe the user a push for their finished import, if they have a device to
    get it. The caller commits."""
    if not configured() or db.query(PushSubscription.id).filter_by(user_id=user_id).first() is None:
        return False
    db.add(Notification(user_id=user_id, kind="import_ready", ref=import_id, created_at=now or now_utc_naive()))
    return True


# --- send ---


def send_pending(db: Session, now: dt.datetime | None = None) -> int:
    """Deliver the pending notifications; during quiet hours only the kinds that
    cannot wait. Returns how many pushes went out; the caller commits."""
    if not configured():
        return 0
    now = now or now_utc_naive()
    pending = db.query(Notification).filter(Notification.sent_at.is_(None))
    if in_quiet_hours(now):
        pending = pending.filter(Notification.kind.in_(ANYTIME_KINDS))
    pending = pending.order_by(Notification.id).all()
    events = {
        e.id: e
        for e in db.query(Event).filter(
            Event.id.in_({n.ref for n in pending if n.kind in EVENT_KINDS})
        )
    }
    groups: dict[tuple, list[Notification]] = defaultdict(list)
    for n in pending:
        if now - n.created_at > EXPIRE or n.attempts >= MAX_ATTEMPTS:
            n.sent_at = now  # closed without sending: too old, or undeliverable
            continue
        # Several new dates of one artist make one push.
        if n.kind == "new_in_zone" and n.ref in events:
            groups[(n.user_id, n.kind, events[n.ref].artist_id)].append(n)
        else:
            groups[(n.user_id, n.kind, n.id)].append(n)

    pushes = 0
    for (user_id, kind, _), rows in groups.items():
        payload = _payload(db, kind, rows, events)
        if payload is None:  # the event or alert is gone
            outcome = None
        else:
            outcome = deliver(db, user_id, payload, now)
        if outcome is False:
            for n in rows:
                n.attempts += 1
            continue
        for n in rows:
            n.sent_at = now
        pushes += 1 if outcome else 0
    db.flush()
    return pushes


def deliver(db: Session, user_id: int, payload: dict, now: dt.datetime | None = None) -> bool | None:
    """Push to every device of the user. True if at least one took it, False if
    all failed, None if the user has no device left."""
    now = now or now_utc_naive()
    subs = db.query(PushSubscription).filter_by(user_id=user_id).all()
    if not subs:
        return None
    delivered = False
    removed = 0
    for sub in subs:
        try:
            webpush(
                subscription_info={"endpoint": sub.endpoint, "keys": {"p256dh": sub.p256dh, "auth": sub.auth}},
                data=json.dumps(payload),
                vapid_private_key=VAPID_PRIVATE_KEY,
                # A fresh dict every time: webpush writes the endpoint's own
                # audience into it, which differs between Apple, Google, Mozilla.
                vapid_claims={"sub": _vapid_subject()},
                ttl=TTL_SECONDS,
                timeout=10,
            )
        except WebPushException as exc:
            status = exc.response.status_code if exc.response is not None else None
            if status in (404, 410):
                # Unsubscribed, or the app was removed from the Home Screen.
                db.delete(sub)
                removed += 1
            else:
                logger.warning(f"Push to user {user_id} failed: {status} {exc}")
            continue
        except Exception as exc:
            logger.warning(f"Push to user {user_id} failed: {type(exc).__name__}: {exc}")
            continue
        sub.last_success_at = now
        delivered = True
    if not delivered and removed == len(subs):
        return None
    return delivered


def _vapid_subject() -> str:
    # The push services want a contact URL or mailto; ours is the site.
    return WEBAPP_URL if WEBAPP_URL.startswith("https://") else "mailto:admin@poghiamo.quest"


def _day(d: dt.date, weekday: bool = False) -> str:
    text = f"{d.day} {_MONTHS[d.month - 1]}"
    return f"{_WEEKDAYS[d.weekday()]} {text}" if weekday else text


def _place(e: Event) -> str:
    city = f"{e.city} ({e.province})" if e.city and e.province else e.city or ""
    return ", ".join(p for p in (e.venue, city) if p)


def _payload(db: Session, kind: str, rows: list[Notification], events: dict) -> dict | None:
    if kind == "ops":
        ops = db.get(OpsEvent, rows[0].ref)
        if ops is None:
            return None
        return {
            "title": ops.subject,
            "body": ops.body.split("\n", 1)[0],
            "url": "/settings/admin/home",
            "tag": "home",
        }
    if kind == "import_ready":
        from poghiamo.database.models import ImportCandidate, SpotifyImport

        imp = db.get(SpotifyImport, rows[0].ref)
        if imp is None or imp.status != "ready":  # confirmed or discarded meanwhile
            return None
        found = (
            db.query(ImportCandidate)
            .filter(ImportCandidate.import_id == imp.id, ImportCandidate.section != "followed")
            .count()
        )
        return {
            "title": "Importazione da Spotify pronta",
            "body": f"Ho controllato i tuoi artisti: {found} da cui scegliere chi seguire.",
            "url": f"/artists/import/{imp.id}",
            "tag": "import",
        }
    evs = sorted((events[n.ref] for n in rows if n.ref in events), key=lambda e: e.date)
    if not evs:
        return None
    first = evs[0]
    artist = db.get(Artist, first.artist_id)
    name = artist.name if artist else "un artista che segui"
    if kind == "new_in_zone":
        if len(evs) == 1:
            title, body = f"Nuovo concerto di {name}", f"{_day(first.date)} · {_place(first)}"
        else:
            listed = " · ".join(f"{e.city or '?'} {_day(e.date)}" for e in evs[:3])
            title = f"{len(evs)} nuove date di {name}"
            body = listed + (" e altre" if len(evs) > 3 else "")
        return {"title": title, "body": body, "url": f"/artists/{first.artist_id}", "tag": f"new-{first.artist_id}"}
    if kind == "saved_reminder":
        return {
            "title": f"Tra una settimana: {name}",
            "body": f"{_day(first.date, weekday=True)} · {_place(first)}",
            "url": "/calendario",
            "tag": f"rem-{first.id}",
        }
    if kind == "saved_stale":
        return {
            "title": f"Controlla il concerto di {name}",
            "body": f"{_day(first.date)}, {first.city or 'luogo sconosciuto'}: le fonti non lo elencano più, "
            "potrebbe essere annullato o spostato.",
            "url": f"/artists/{first.artist_id}",
            "tag": f"stale-{first.id}",
        }
    return None


def test_payload() -> dict:
    return {
        "title": "Notifiche attive",
        "body": "Così ti arriveranno le notifiche di poghiamo.",
        "url": "/settings/notifications",
        "tag": "test",
    }


def device_label(user_agent: str) -> str:
    """A coarse label for the list of devices; the full User-Agent is not kept."""
    ua = user_agent or ""
    for needle, label in (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"),
                          ("Macintosh", "Mac"), ("Windows", "Windows"), ("Linux", "Linux")):
        if needle in ua:
            return label
    return "Dispositivo"
