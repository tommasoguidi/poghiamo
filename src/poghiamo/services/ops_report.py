"""The weekly ops report emailed to the owner on Monday morning.

It also works as a heartbeat: the scheduler writes it, so a Monday without it
means the scheduler (or the server) is down.
"""

from __future__ import annotations

import datetime as dt

from sqlalchemy.orm import Session

from poghiamo.database.models import Event, OpsEvent, User
from poghiamo.services import feed, home_probe
from poghiamo.services.feed import now_utc_naive
from poghiamo.services.source_health import ago_it, source_health

_STATE = {
    "ok": "funziona",
    "failing": "errori recenti",
    "broken": "guasta",
    "off": "disattivata",
    "never": "mai eseguita",
}
_MONTHS = ["gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno", "luglio",
           "agosto", "settembre", "ottobre", "novembre", "dicembre"]


def _day(naive_utc: dt.datetime) -> str:
    local = naive_utc.replace(tzinfo=dt.timezone.utc).astimezone()
    return f"{local.day} {_MONTHS[local.month - 1]}"


def build(db: Session, now: dt.datetime | None = None) -> tuple[str, str]:
    """Subject and plain-text body of the report for the 7 days before `now`."""
    now = now or now_utc_naive()
    since = now - dt.timedelta(days=7)
    lines: list[str] = []

    lines.append("PC DI CASA (rockol)")
    if home_probe.configured():
        state = home_probe.status(db, now)
        up = home_probe.uptime(db, since)
        uptime = f"{up * 100:.1f}%".replace(".", ",") if up is not None else "nessuna sonda"
        lines.append(f"Adesso: {state['label']}. Raggiungibile nella settimana: {uptime}.")
        episodes = home_probe.incidents(db, since=since, limit=20)
        if episodes:
            lines.append("Interruzioni:")
            for ep in episodes:
                end = home_probe.local_time(ep["end"]) if ep["end"] else "ancora offline"
                lines.append(f"  - dalle {home_probe.local_time(ep['start'])} a {end} ({ep['lasted']})")
        else:
            lines.append("Nessuna interruzione.")
    else:
        lines.append("Percorso di casa non configurato (ROCKOL_PROXY_URL vuoto).")

    lines += ["", "SORGENTI"]
    for s in source_health(db):
        lines.append(f"  - {s['label']}: {_STATE.get(s['state'], s['state'])}, ultimo esito positivo {ago_it(s['last_ok'], now)}")
        for note in s["notes"]:
            lines.append(f"      {note}")

    new_events = db.query(Event).filter(Event.first_seen_at >= since).count()
    unplaced = len(feed.unplaced_events(db))
    lines += [
        "",
        "CONCERTI",
        f"Nuovi trovati nella settimana: {new_events}.",
        f"In arrivo senza provincia né regione: {unplaced}"
        + (" (lista nella pagina admin Stato delle sorgenti)." if unplaced else "."),
        "",
        f"Utenti registrati: {db.query(User).count()}.",
        "",
        "Questa email parte dallo scheduler ogni lunedì mattina: se un lunedì non arriva,",
        "lo scheduler o il server sono fermi.",
    ]
    subject = f"resoconto settimanale, {_day(since)} - {_day(now)}"
    return subject, "\n".join(lines)


def queue(db: Session, now: dt.datetime | None = None) -> OpsEvent:
    """Build the report and store it for notify.send_pending; the caller commits."""
    now = now or now_utc_naive()
    subject, body = build(db, now)
    event = OpsEvent(kind="weekly_report", created_at=now, subject=subject, body=body)
    db.add(event)
    return event
