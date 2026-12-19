"""Events pipeline: scan one artist across all enabled sources in parallel,
normalize and dedup the results, and upsert them into Event/EventSource.

The unit of work is the ARTIST (shared across every user's active follows), so
one scan serves everyone who follows that artist. Each adapter runs in its own
thread with a hard timeout; a source that errors or times out is logged and
skipped, never breaking the scan.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed

from sqlalchemy import select

from poghiamo.config import SOURCE_TIMEOUT_SECONDS
from poghiamo.database.models import Artist, Event, EventSource, Follow, ScanLog
from poghiamo.sources import enabled_adapters
from poghiamo.sources.base import ArtistRef, FetchResult, normalize_city, resolve_area
from poghiamo.sources.dice import REFRESH_FIRST
from poghiamo.sources.ticketmaster import TicketmasterAdapter

logger = logging.getLogger(__name__)


# requests puts the full request URL in its error text, query string included,
# so an API key passed as a parameter (Ticketmaster's apikey) would land in the
# scan log, the container logs and the admin page.
_SECRET_PARAM = re.compile(r"(?i)\b((?:api_?key|key|token|secret)=)[^&\s'\"]+")


def _redact(message: str) -> str:
    return _SECRET_PARAM.sub(r"\1***", message)


def _run_adapter(adapter, ref: ArtistRef, tm_attraction_id):
    # Ticketmaster reuses a cached attractionId when we have one.
    if isinstance(adapter, TicketmasterAdapter):
        return adapter.fetch(ref, attraction_id=tm_attraction_id)
    return adapter.fetch(ref)


def scan_artist(db, artist: Artist) -> dict:
    """Scan one artist across all enabled sources, persist results, return a
    per-source summary. Caller owns the transaction commit."""
    ref = ArtistRef(id=artist.id, name=artist.name, name_normalized=artist.name_normalized)
    summary: dict[str, dict] = {}
    all_events = []

    # A self-governing adapter may opt out of this run (e.g. a budget-limited
    # source that has spent its monthly quota); record it and don't call it.
    adapters = []
    for a in enabled_adapters():
        try:
            run = a.should_run(db, artist)
        except Exception:
            run = True
        if run:
            adapters.append(a)
        else:
            summary[a.name] = {"status": "skipped", "found": 0}

    with ThreadPoolExecutor(max_workers=max(1, len(adapters or [1]))) as pool:
        futures = {
            pool.submit(_run_adapter, a, ref, artist.tm_attraction_id): a for a in adapters
        }
        for fut in as_completed(futures, timeout=None):
            adapter = futures[fut]
            try:
                result = fut.result(timeout=SOURCE_TIMEOUT_SECONDS)
                via = None
                if isinstance(result, FetchResult):
                    result, via = result.events, result.via
                summary[adapter.name] = {"status": "ok", "found": len(result), "via": via}
                all_events.extend(result)
            except TimeoutError:
                summary[adapter.name] = {"status": "timeout", "found": 0}
                logger.warning(f"{adapter.name}: timeout scanning '{artist.name}'")
            except Exception as e:
                message = _redact(str(e))
                summary[adapter.name] = {
                    "status": "error",
                    "found": 0,
                    "message": message[:200],
                    "via": getattr(e, "via", None),
                }
                logger.warning(f"{adapter.name}: error scanning '{artist.name}': {message}")

    # Cache Ticketmaster's attractionId once resolved (best-effort, non-fatal).
    _maybe_cache_tm_id(db, artist, adapters)

    _upsert_events(db, artist, all_events)

    for source, info in summary.items():
        db.add(
            ScanLog(
                artist_id=artist.id,
                source=source,
                status=info["status"],
                found=info.get("found", 0),
                message=info.get("message"),
                via=info.get("via"),
            )
        )
    artist.last_scanned_at = dt.datetime.now(dt.timezone.utc)
    return summary


def scan_artist_by_id(artist_id: int) -> dict | None:
    """Scan one artist in a fresh DB session, committing on success.

    Called only by the scheduler (both its lanes), so a single process talks to
    the sources and the per-adapter rate limits hold globally. It owns its
    session and never lets a failure escape; on error it rolls back, so
    last_scanned_at stays untouched and the artist is picked up again later.
    Returns the per-source summary, or None if the artist is gone or the scan
    failed."""
    from poghiamo.database.engine import SessionLocal

    db = SessionLocal()
    try:
        artist = db.get(Artist, artist_id)
        if artist is None:
            return None
        summary = scan_artist(db, artist)
        db.commit()
        logger.info(f"Scanned '{artist.name}': {summary}")
        return summary
    except Exception:
        db.rollback()
        logger.exception(f"Scan failed for artist id={artist_id}")
        return None
    finally:
        db.close()


def _maybe_cache_tm_id(db, artist, adapters):
    if artist.tm_attraction_id:
        return
    tm = next((a for a in adapters if isinstance(a, TicketmasterAdapter)), None)
    if tm is None:
        return
    try:
        ref = ArtistRef(id=artist.id, name=artist.name, name_normalized=artist.name_normalized)
        aid = tm.resolve_attraction_id(ref)
        if aid:
            artist.tm_attraction_id = aid
    except Exception:
        pass  # non-fatal; retried next scan


def _announces_nothing(artist: Artist) -> bool:
    """Whether the dates this scan finds for the first time are old news.

    True for the artist's first scan: those dates were announced before we knew
    the artist. Also true for the rescan that follows a DICE match, which
    resolve_slugs marks with REFRESH_FIRST: it reads a source never asked before,
    so its DICE-only dates can be months old and must not be pushed as new."""
    last = artist.last_scanned_at
    if last is None:
        return True
    # SQLite hands back naive datetimes, a fresh assignment may be aware.
    return last.replace(tzinfo=None) <= REFRESH_FIRST


def _upsert_events(db, artist: Artist, scraped: list) -> None:
    """Collapse scraped events onto canonical Events and record one EventSource
    per source. Dedup key is (artist, date): the same artist almost never plays
    two different cities on one day, so this merges the same gig reported by
    several sources even when the city spelling differs. On merge we prefer a
    source that actually resolves a region over one that doesn't. Only future
    events are stored; past dates are ignored at ingestion."""
    today = dt.date.today()
    now = dt.datetime.now(dt.timezone.utc)
    quiet = _announces_nothing(artist)
    # EventSource rows touched in THIS call, keyed by (event_id, source). The
    # session has autoflush off, so a plain SELECT would not see a sibling
    # EventSource added earlier in this same loop. Without this, a source that
    # returns two events on one (artist, date) inserts a duplicate and trips the
    # UNIQUE(event_id, source) constraint, failing (and rolling back) the whole
    # scan for that artist. Seen live: DICE sells one festival as two ticket
    # products, so it returns two same-date events for the artist.
    touched: dict[tuple[int, str], EventSource] = {}

    for ev in scraped:
        if ev.date < today:
            continue
        city_norm = normalize_city(ev.city)
        province, region = resolve_area(ev.city, ev.province, ev.postcode)

        event = (
            db.execute(select(Event).where(Event.artist_id == artist.id, Event.date == ev.date))
            .scalars()
            .first()
        )

        if event is None:
            event = Event(
                artist_id=artist.id,
                date=ev.date,
                time=ev.time,
                venue=ev.venue,
                city=ev.city,
                city_normalized=city_norm,
                province=province,
                region=region,
                province_raw=ev.province_raw,
                lat=ev.lat,
                lon=ev.lon,
                title=ev.title,
                first_seen_at=now,
                last_seen_at=now,
                quiet=quiet,
            )
            db.add(event)
            db.flush()
        else:
            event.last_seen_at = now
            if event.region is None and region is not None:
                # This source places the event better: adopt its location.
                event.city = ev.city or event.city
                event.city_normalized = city_norm or event.city_normalized
                event.province = province
                event.region = region
            else:
                event.province = event.province or province
                event.region = event.region or region
            # Backfill the rest from whichever source has it.
            event.venue = event.venue or ev.venue
            event.lat = event.lat if event.lat is not None else ev.lat
            event.lon = event.lon if event.lon is not None else ev.lon
            event.time = event.time or ev.time
            event.province_raw = event.province_raw or ev.province_raw

        key = (event.id, ev.source)
        src = touched.get(key)
        if src is None:
            src = db.execute(
                select(EventSource).where(
                    EventSource.event_id == event.id, EventSource.source == ev.source
                )
            ).scalar_one_or_none()
        if src is None:
            src = EventSource(
                event_id=event.id,
                source=ev.source,
                source_event_id=ev.source_event_id,
                ticket_url=ev.ticket_url,
                first_seen_at=now,
                last_seen_at=now,
            )
            db.add(src)
        else:
            src.last_seen_at = now
            src.ticket_url = ev.ticket_url or src.ticket_url
        touched[key] = src


def new_artists_to_scan(db, limit: int) -> list[Artist]:
    """Followed artists never scanned yet (just added), longest waiting first."""
    followed_ids = select(Follow.artist_id).where(Follow.state == "active").distinct()
    rows = db.execute(
        select(Artist)
        .where(Artist.id.in_(followed_ids), Artist.last_scanned_at.is_(None))
        .order_by(Artist.created_at.asc(), Artist.id.asc())
        .limit(limit)
    ).scalars().all()
    return list(rows)


def artists_due_for_scan(db, interval_days: int, limit: int) -> list[Artist]:
    """Followed artists (by at least one active follow) never scanned or scanned
    longer ago than the interval, oldest first."""
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=interval_days)
    followed_ids = select(Follow.artist_id).where(Follow.state == "active").distinct()
    rows = db.execute(
        select(Artist)
        .where(
            Artist.id.in_(followed_ids),
            (Artist.last_scanned_at.is_(None)) | (Artist.last_scanned_at < cutoff),
        )
        .order_by(Artist.last_scanned_at.is_(None).desc(), Artist.last_scanned_at.asc())
        .limit(limit)
    ).scalars().all()
    return list(rows)
