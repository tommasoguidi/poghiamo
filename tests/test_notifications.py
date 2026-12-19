"""Push notifications: what is owed to whom, quiet hours, delivery, the settings page."""

import base64
import datetime as dt
import json
import os
import re
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from conftest import login, make_user
from pywebpush import WebPushException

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
from poghiamo.services import notifications, pipeline
from poghiamo.sources.base import ScrapedEvent
from poghiamo.webapp.app import templates

NOON = dt.datetime(2026, 11, 20, 11, 0)  # 12:00 in Rome
NIGHT = dt.datetime(2026, 11, 20, 22, 30)  # 23:30 in Rome
TODAY = dt.date(2026, 11, 20)


@pytest.fixture
def push_on(monkeypatch):
    """VAPID configured and a fake webpush that records every call."""
    calls = []
    monkeypatch.setattr(notifications, "VAPID_PUBLIC_KEY", "pub")
    monkeypatch.setattr(notifications, "VAPID_PRIVATE_KEY", "priv")
    monkeypatch.setitem(templates.env.globals, "push_configured", True)

    def fake_webpush(subscription_info, data, vapid_private_key, vapid_claims, ttl, timeout):
        calls.append({"endpoint": subscription_info["endpoint"], "data": data, "claims": vapid_claims})

    monkeypatch.setattr(notifications, "webpush", fake_webpush)
    return calls


def _sub(db, user, endpoint="https://push.example/1"):
    db.add(PushSubscription(user_id=user.id, endpoint=endpoint, p256dh="k", auth="a", device="iPhone"))
    db.commit()


def _artist(db, name="Camomilla"):
    a = Artist(name=name, name_normalized=name.lower())
    db.add(a)
    db.commit()
    return a


def _follow(db, user, artist, when=NOON - dt.timedelta(days=30)):
    db.add(Follow(user_id=user.id, artist_id=artist.id, created_at=when))
    db.commit()


def _event(db, artist, *, days=30, seen=NOON - dt.timedelta(hours=1), last_seen=None,
           region="Toscana", province="FI", city="Firenze", quiet=False, added_by=None):
    e = Event(artist_id=artist.id, date=TODAY + dt.timedelta(days=days), city=city,
              city_normalized=city.lower(), province=province, region=region,
              first_seen_at=seen, last_seen_at=last_seen or seen, quiet=quiet, added_by_user_id=added_by)
    db.add(e)
    db.commit()
    return e


@pytest.fixture
def fan(db):
    """A subscribed user following an artist, zones set to Toscana."""
    user = make_user(db, username="giulia", password="testpass123")
    user.regions = ["Toscana"]
    db.commit()
    _sub(db, user)
    artist = _artist(db)
    _follow(db, user, artist)
    return user, artist


def _owed(db):
    return sorted((n.kind, n.ref) for n in db.query(Notification))


# --- what is owed ---


def test_new_concert_in_zone(db, fan):
    user, artist = fan
    e = _event(db, artist)
    assert notifications.collect(db, NOON) == 1
    assert _owed(db) == [("new_in_zone", e.id)]
    assert notifications.collect(db, NOON) == 0  # once only


def test_no_false_news(db, fan):
    user, artist = fan
    _event(db, artist, quiet=True)  # the artist's first scan
    _event(db, artist, days=31, seen=NOON - dt.timedelta(days=40))  # older than the follow
    _event(db, artist, days=32, region="Lombardia", province="MI", city="Milano")  # out of zone
    _event(db, artist, days=33, added_by=user.id)  # added by the user themselves
    assert notifications.collect(db, NOON) == 0


def test_no_zones_means_all_italy(db, fan):
    user, artist = fan
    user.regions = []
    db.commit()
    _event(db, artist, region="Lombardia", province="MI", city="Milano")
    assert notifications.collect(db, NOON) == 1


def test_hand_added_concert_reaches_co_followers(db, fan):
    user, artist = fan
    other = make_user(db, username="luca")
    _event(db, artist, added_by=other.id)
    assert notifications.collect(db, NOON) == 1


def test_kind_switched_off_or_no_device(db, fan):
    user, artist = fan
    user.notify_new_in_zone = False
    db.commit()
    _event(db, artist)
    assert notifications.collect(db, NOON) == 0
    nobody = make_user(db, username="nodevice")
    _follow(db, nobody, artist)
    assert notifications.collect(db, NOON) == 0


def test_reminder_one_week_before(db, fan):
    user, artist = fan
    week = _event(db, artist, days=7, quiet=True)
    later = _event(db, artist, days=8, quiet=True)
    for e in (week, later):
        db.add(SavedEvent(user_id=user.id, event_id=e.id))
    db.commit()
    notifications.collect(db, NOON)
    assert _owed(db) == [("saved_reminder", week.id)]


def test_saved_concert_dropped_by_the_sources(db, fan):
    user, artist = fan
    old = NOON - dt.timedelta(days=30)
    stale = _event(db, artist, days=20, seen=old, last_seen=old, quiet=True)
    custom = _event(db, artist, days=21, seen=old, last_seen=old, quiet=True, added_by=user.id)
    for e in (stale, custom):
        db.add(SavedEvent(user_id=user.id, event_id=e.id))
    db.commit()
    notifications.collect(db, NOON)
    assert _owed(db) == [("saved_stale", stale.id)]  # never for hand-added ones


def test_home_pc_alerts_go_to_admins(db, fan):
    user, artist = fan
    admin = make_user(db, username="admin", is_admin=True)
    _sub(db, admin, "https://push.example/admin")
    db.add(OpsEvent(kind="home_down", created_at=NOON - dt.timedelta(minutes=5),
                    episode_start=NOON, subject="PC di casa offline", body="Il PC…"))
    db.commit()
    notifications.collect(db, NOON)
    assert [(n.user_id, n.kind) for n in db.query(Notification)] == [(admin.id, "ops")]


# --- delivery ---


def test_quiet_hours(db, fan, push_on):
    user, artist = fan
    _event(db, artist)
    notifications.collect(db, NIGHT)
    assert notifications.send_pending(db, NIGHT) == 0 and push_on == []
    assert notifications.send_pending(db, NIGHT + dt.timedelta(hours=10)) == 1  # 9:30 next day


def test_several_dates_make_one_push(db, fan, push_on):
    user, artist = fan
    for d in (30, 31, 32, 33):
        _event(db, artist, days=d)
    notifications.collect(db, NOON)
    assert notifications.send_pending(db, NOON) == 1
    assert json.loads(push_on[0]["data"])["title"] == "4 nuove date di Camomilla"
    assert db.query(Notification).filter(Notification.sent_at.is_(None)).count() == 0


def test_fresh_claims_for_every_push(db, fan, push_on):
    user, artist = fan
    _sub(db, user, "https://push.example/2")
    _event(db, artist)
    notifications.collect(db, NOON)
    notifications.send_pending(db, NOON)
    assert len(push_on) == 2 and push_on[0]["claims"] is not push_on[1]["claims"]


def test_gone_device_is_forgotten(db, fan, push_on, monkeypatch):
    user, artist = fan
    _event(db, artist)
    notifications.collect(db, NOON)

    class Gone:
        status_code = 410

    def gone(**kwargs):
        raise WebPushException("gone", response=Gone())

    monkeypatch.setattr(notifications, "webpush", gone)
    notifications.send_pending(db, NOON)
    assert db.query(PushSubscription).count() == 0
    assert db.query(Notification).one().sent_at is not None  # nobody left to tell


def test_transient_failure_is_retried_then_dropped(db, fan, push_on, monkeypatch):
    user, artist = fan
    _event(db, artist)
    notifications.collect(db, NOON)

    def down(**kwargs):
        raise OSError("timeout")

    monkeypatch.setattr(notifications, "webpush", down)
    for i in range(notifications.MAX_ATTEMPTS):
        notifications.send_pending(db, NOON + dt.timedelta(minutes=2 * i))
    n = db.query(Notification).one()
    assert n.sent_at is None and n.attempts == notifications.MAX_ATTEMPTS
    notifications.send_pending(db, NOON + dt.timedelta(minutes=30))
    assert n.sent_at is not None
    assert db.query(PushSubscription).count() == 1  # a timeout does not drop the device


def test_old_news_is_dropped(db, fan, push_on):
    user, artist = fan
    _event(db, artist)
    notifications.collect(db, NOON)
    assert notifications.send_pending(db, NOON + dt.timedelta(days=4)) == 0
    assert push_on == []


def test_first_scan_dates_are_quiet(db, fan, monkeypatch):
    user, artist = fan

    class Fake:
        name = "dice"
        enabled = True

        def __init__(self, events):
            self.events = events

        def fetch(self, ref):
            return self.events

    first = ScrapedEvent(source="dice", date=dt.date.today() + dt.timedelta(days=40), city="Firenze", province="FI")
    monkeypatch.setattr(pipeline, "enabled_adapters", lambda: [Fake([first])])
    pipeline.scan_artist(db, artist)
    db.commit()
    later = ScrapedEvent(source="dice", date=dt.date.today() + dt.timedelta(days=50), city="Firenze", province="FI")
    monkeypatch.setattr(pipeline, "enabled_adapters", lambda: [Fake([first, later])])
    pipeline.scan_artist(db, artist)
    db.commit()
    assert [(e.date - dt.date.today()).days for e in db.query(Event).filter(~Event.quiet)] == [50]


def test_rescan_after_dice_match_is_quiet(db, fan, monkeypatch):
    """The night after a follow, the DICE crawl finds the artist's slug and asks
    for a rescan (REFRESH_FIRST). Dates only DICE knows are old news then, not
    new concerts; a date that appears on a later scan is news again."""
    from poghiamo.sources.dice import REFRESH_FIRST

    user, artist = fan

    class Fake:
        name = "dice"
        enabled = True

        def __init__(self, events):
            self.events = events

        def fetch(self, ref):
            return self.events

    def date(days):
        return ScrapedEvent(source="dice", date=dt.date.today() + dt.timedelta(days=days),
                            city="Firenze", province="FI")

    monkeypatch.setattr(pipeline, "enabled_adapters", lambda: [Fake([])])
    pipeline.scan_artist(db, artist)  # first scan, before DICE knew the artist
    db.commit()
    artist.last_scanned_at = REFRESH_FIRST  # what resolve_slugs does on a match
    db.commit()
    db.expire(artist)  # read it back from SQLite, naive, as the scheduler does
    monkeypatch.setattr(pipeline, "enabled_adapters", lambda: [Fake([date(40)])])
    pipeline.scan_artist(db, artist)
    db.commit()
    monkeypatch.setattr(pipeline, "enabled_adapters", lambda: [Fake([date(40), date(50)])])
    pipeline.scan_artist(db, artist)
    db.commit()

    assert [(e.date - dt.date.today()).days for e in db.query(Event).filter(~Event.quiet)] == [50]
    new = db.query(Event).filter(~Event.quiet).one()
    notifications.collect(db, dt.datetime.now(dt.timezone.utc).replace(tzinfo=None))
    assert _owed(db) == [("new_in_zone", new.id)]


# --- settings page and routes ---


def test_page_without_keys(client, db):
    make_user(db, username="alice", password="testpass123")
    login(client, "alice", "testpass123")
    assert "non sono ancora attive" in client.get("/settings/notifications").text
    assert "non disponibili" in client.get("/settings").text


def test_subscribe_prefs_and_unsubscribe(client, db, push_on):
    alice = make_user(db, username="alice", password="testpass123")
    login(client, "alice", "testpass123")
    page = client.get("/settings/notifications").text
    assert "Nuovi concerti in zona" in page and "Avvisi sul PC di casa" not in page  # ops: admins only
    assert "spente" in client.get("/settings").text

    sub = {"endpoint": "https://push.example/abc", "keys": {"p256dh": "p", "auth": "a"}, "expirationTime": None}
    resp = client.post("/notifications/subscribe", json=sub,
                       headers={"user-agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X)"})
    assert resp.status_code == 204
    row = db.query(PushSubscription).one()
    assert (row.user_id, row.device) == (alice.id, "iPhone")
    assert "1 dispositivo" in client.get("/settings").text

    client.post("/settings/notifications/prefs",
                data={"new_in_zone": "0", "saved_reminder": "1", "saved_stale": "1", "ops": "0"})
    db.refresh(alice)
    assert (alice.notify_new_in_zone, alice.notify_saved_reminder, alice.notify_ops) == (False, True, True)

    assert client.post("/notifications/test").json() == {"ok": True, "error": None}
    assert len(push_on) == 1

    client.post("/notifications/unsubscribe", json={"endpoint": "https://push.example/abc"})
    assert db.query(PushSubscription).count() == 0
    assert client.post("/notifications/test").json()["ok"] is False


def test_subscribe_rejects_non_https(client, db, push_on):
    make_user(db, username="alice", password="testpass123")
    login(client, "alice", "testpass123")
    resp = client.post("/notifications/subscribe", json={"endpoint": "http://evil", "keys": {"p256dh": "p", "auth": "a"}})
    assert resp.status_code == 422


def test_device_moves_to_the_last_account(client, db, push_on):
    a = make_user(db, username="alice", password="testpass123")
    make_user(db, username="bob", password="testpass123")
    _sub(db, a, "https://push.example/shared")
    login(client, "bob", "testpass123")
    client.post("/notifications/subscribe", json={"endpoint": "https://push.example/shared", "keys": {"p256dh": "p", "auth": "a"}})
    db.expire_all()
    assert db.query(PushSubscription).one().user_id == db.query(User).filter_by(username="bob").one().id


def test_banner_in_concerti(client, db, push_on):
    make_user(db, username="alice", password="testpass123")
    login(client, "alice", "testpass123")
    page = client.get("/").text
    # The banner starts hidden and only the script shows it. A display utility
    # on the same tag would override the hidden attribute (it did: the banner
    # showed on devices that already had notifications on).
    tag = re.search(r'<div id="push-banner"[^>]*>', page).group(0)
    assert " hidden" in tag
    assert not re.search(r'class="[^"]*\b(flex|block|grid|inline|inline-flex|inline-block)\b', tag)


def test_account_deletion_removes_devices(client, db, push_on):
    make_user(db, username="admin", is_admin=True)
    bob = make_user(db, username="bob", password="testpass123")
    _sub(db, bob)
    db.add(Notification(user_id=bob.id, kind="new_in_zone", ref=1, created_at=NOON))
    db.commit()
    login(client, "bob", "testpass123")
    client.post("/account/delete", data={"password": "testpass123"})
    assert db.query(PushSubscription).count() == 0 and db.query(Notification).count() == 0


def test_real_encryption_against_a_local_push_service(db, monkeypatch, capsys):
    """No fake webpush here: real VAPID keys from the CLI, a real device key pair,
    and a local HTTP server standing in for Apple's or Google's push service."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    from poghiamo import cli

    cli.vapid_keys()
    keys = dict(line.split("=", 1) for line in capsys.readouterr().out.split())
    monkeypatch.setattr(notifications, "VAPID_PUBLIC_KEY", keys["VAPID_PUBLIC_KEY"])
    monkeypatch.setattr(notifications, "VAPID_PRIVATE_KEY", keys["VAPID_PRIVATE_KEY"])

    received = {}

    class PushService(BaseHTTPRequestHandler):
        def do_POST(self):
            received["headers"] = {k.lower(): v for k, v in self.headers.items()}
            received["body"] = self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(201)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), PushService)
    threading.Thread(target=server.handle_request, daemon=True).start()

    def b64(raw):
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    device = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    user = make_user(db, username="alice")
    db.add(PushSubscription(user_id=user.id, endpoint=f"http://127.0.0.1:{server.server_port}/push/1",
                            p256dh=b64(device), auth=b64(os.urandom(16))))
    db.commit()
    assert notifications.deliver(db, user.id, notifications.test_payload()) is True
    server.server_close()
    assert received["headers"]["content-encoding"] == "aes128gcm"
    assert received["headers"]["authorization"].startswith("vapid t=")
    assert keys["VAPID_PUBLIC_KEY"] in received["headers"]["authorization"]
    assert b"Notifiche attive" not in received["body"]  # encrypted on the wire
