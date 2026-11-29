"""Placing events in a province and region: postcodes, the ScrapedEvent contract,
DICE addresses, and the admin list of events left without a zone."""

import datetime as dt

from conftest import login, make_user
from test_dice import _page

import poghiamo.sources.dice as dice
from poghiamo import geo
from poghiamo.database.models import Artist, Event, EventSource
from poghiamo.services import pipeline
from poghiamo.sources.base import ScrapedEvent, resolve_area

FUTURE = dt.date.today() + dt.timedelta(days=30)


# --- postcodes ---


def test_province_of_postcode():
    assert geo.province_of_postcode("50012") == "FI"  # Bagno a Ripoli, incl. Grassina
    assert geo.province_of_postcode("42121") == "RE"  # Reggio nell'Emilia
    assert geo.province_of_postcode("20900") == "MB"  # Monza, a post-2009 province
    assert geo.province_of_postcode("12071") is None  # shared by CN and SV: no guess
    assert geo.province_of_postcode("99999") is None
    assert geo.province_of_postcode(None) is None


def test_resolve_area_order():
    # An explicit province wins over the postcode, the postcode over the city.
    assert resolve_area("Grassina", "MI", "50012") == ("MI", "Lombardia")
    assert resolve_area("Grassina", None, "50012") == ("FI", "Toscana")
    assert resolve_area("Reggio Emilia", None, "42121") == ("RE", "Emilia-Romagna")
    assert resolve_area("Firenze", None, None) == ("FI", "Toscana")
    assert resolve_area("Grassina", None, None) == (None, None)


# --- the ScrapedEvent contract ---


def test_postcode_must_be_five_digits():
    def make(cap):
        return ScrapedEvent(source="dice", date=FUTURE, postcode=cap).postcode

    assert make("50012") == "50012"
    assert make(" 00176 ") == "00176"
    assert make("5001") is None
    assert make("ABCDE") is None


def test_province_must_be_a_real_sigla():
    assert ScrapedEvent(source="x", date=FUTURE, province="mi").province == "MI"
    odd = ScrapedEvent(source="x", date=FUTURE, province="Milano")
    # Not a sigla: kept as raw text for review, never stored as a province.
    assert odd.province is None and odd.province_raw == "Milano"
    kept = ScrapedEvent(source="x", date=FUTURE, province="ZZ", province_raw="Zeta")
    assert kept.province is None and kept.province_raw == "Zeta"


# --- DICE ---


def _dice_event(eid, city, address):
    return {
        "id": eid,
        "perm_name": f"show-{eid}",
        "name": "Show",
        "dates": {"event_start_date": f"{FUTURE.isoformat()}T21:00:00+01:00"},
        "venues": [
            {"name": "Casa Del Popolo Grassina", "address": address,
             "city": {"name": city, "country_code": "IT"}}
        ],
    }


def test_dice_reads_the_postcode_from_the_address():
    html = _page("L'Officina Della Camomilla", [{"events": [
        _dice_event("e1", "Grassina", "Piazza Umberto I 13, 50012 Grassina, Italia"),
        _dice_event("e2", "Roma", "Via Biordo Michelotti, 2, 00176 Roma RM, Italy"),
        # A five-digit street number before the CAP: the last group is the CAP.
        _dice_event("e3", "Brescia", "Via Lunga 12345, 25126 Brescia provincia di Brescia, Italia"),
        _dice_event("e4", "Milano", None),
    ]}])
    events = dice.parse_artist_page(html, "l'officina della camomilla")
    assert [e.postcode for e in events] == ["50012", "00176", "25126", None]


def test_pipeline_places_a_frazione_through_its_postcode(db, monkeypatch):
    artist = Artist(name="L'Officina Della Camomilla", name_normalized="l'officina della camomilla")
    db.add(artist)
    db.commit()
    ev = ScrapedEvent(source="dice", date=FUTURE, city="Grassina", venue="Casa Del Popolo Grassina", postcode="50012")
    monkeypatch.setattr(pipeline, "enabled_adapters", lambda: [_Fake("dice", [ev])])
    pipeline.scan_artist(db, artist)
    db.commit()
    e = db.query(Event).one()
    assert (e.city, e.province, e.region) == ("Grassina", "FI", "Toscana")


def test_rescan_places_an_event_stored_without_a_zone(db, monkeypatch):
    """Events stored before postcodes were read get their zone at the next scan."""
    artist = Artist(name="A", name_normalized="a")
    db.add(artist)
    db.flush()
    db.add(Event(artist_id=artist.id, date=FUTURE, city="Grassina", city_normalized="grassina"))
    db.commit()
    ev = ScrapedEvent(source="dice", date=FUTURE, city="Grassina", postcode="50012")
    monkeypatch.setattr(pipeline, "enabled_adapters", lambda: [_Fake("dice", [ev])])
    pipeline.scan_artist(db, artist)
    db.commit()
    assert db.query(Event).one().region == "Toscana"


class _Fake:
    def __init__(self, name, events):
        self.name, self._events = name, events

    @property
    def enabled(self):
        return True

    def fetch(self, ref):
        return self._events


# --- admin: events without a zone ---


def _unplaced(db, when=FUTURE):
    artist = Artist(name="Camomilla", name_normalized="camomilla")
    db.add(artist)
    db.flush()
    event = Event(artist_id=artist.id, date=when, city="Nowhere", city_normalized="nowhere", venue="Il Posto")
    db.add(event)
    db.flush()
    db.add(EventSource(event_id=event.id, source="dice"))
    db.commit()
    return event


def test_admin_sees_events_without_a_zone(client, db):
    make_user(db, username="admin", password="testpass123", is_admin=True)
    login(client, "admin", "testpass123")
    assert "tutto ok" in client.get("/settings").text
    assert "Nessuno: ogni concerto" in client.get("/settings/admin/sources").text

    _unplaced(db)
    assert "1 senza zona" in client.get("/settings").text
    page = client.get("/settings/admin/sources").text
    assert "Camomilla" in page and "Il Posto" in page and "dice" in page


def test_past_events_without_a_zone_are_not_listed(client, db):
    make_user(db, username="admin", password="testpass123", is_admin=True)
    login(client, "admin", "testpass123")
    _unplaced(db, when=dt.date.today() - dt.timedelta(days=3))
    assert "tutto ok" in client.get("/settings").text
