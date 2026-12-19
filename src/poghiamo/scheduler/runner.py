# scheduler/runner.py
"""Long-running scheduler container.

Jobs:
  - nightly SQLite backup, then removal of expired password reset links and of
    home probes older than 30 days;
  - every HOME_PROBE_MINUTES, in its own thread so long jobs cannot delay it: a
    probe of the home PC, with an email to the owner when it goes offline or
    comes back (services.home_probe, services.notify);
  - on Monday at 09:00, the weekly ops report email;
  - every 2 minutes, push notifications: collect what is owed (new concerts in
    zone, saved-concert reminders and checks, home PC alerts) and deliver it
    outside quiet hours (services.notifications);
  - nightly DICE slug resolution from DICE's artist sitemap, when due;
  - every few seconds, in its own thread: the MusicBrainz identification
    (MBID, country) of newly followed artists, one at a time;
  - in its own thread too, the lookup of uploaded Spotify imports on Deezer
    and Wikidata (services.spotify_import), one import at a time;
  - the events scans, the only place where the app talks to the event sources,
    one artist at a time in two lanes: newly added artists within seconds, and
    a slow trickle of refreshes for artists whose SCAN_INTERVAL_DAYS ran out.
"""

import datetime as dt
import logging
import threading
import time

import schedule

from poghiamo.config import (
    HOME_PROBE_MINUTES,
    NEW_ARTIST_POLL_SECONDS,
    REFRESH_EVERY_MINUTES,
    SCAN_INTERVAL_DAYS,
)
from poghiamo.services.backup import backup_database, todays_backup_path

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
)
logger = logging.getLogger(__name__)


def run_backup():
    try:
        backup_database()
    except Exception as e:
        logger.error(f"Backup failed: {e}", exc_info=True)


def run_purge_reset_links():
    """The privacy notice promises reset links are gone after 72 hours, also the
    ones nobody used, and Spotify imports within a week. Old home probes go in
    the same nightly pass."""
    from poghiamo.database.engine import SessionLocal
    from poghiamo.services import home_probe, images, password_reset, spotify_import

    db = SessionLocal()
    try:
        removed = password_reset.purge_expired(db)
        probes = home_probe.prune(db)
        imports = spotify_import.purge_expired(db)
        db.commit()
        pictures = images.prune()
        if pictures:
            logger.info(f"Removed {pictures} cached artist picture(s).")
        if removed:
            logger.info(f"Removed {removed} expired password reset link(s).")
        if imports:
            logger.info(f"Removed {imports} Spotify import(s), confirmed or expired.")
        if probes:
            logger.info(f"Removed {probes} home probe(s) older than {home_probe.KEEP_DAYS} days.")
    except Exception as e:
        db.rollback()
        logger.error(f"Nightly cleanup failed: {e}", exc_info=True)
    finally:
        db.close()


def run_home_probe():
    """Probe the home PC once, record it, and email what changed."""
    from poghiamo.database.engine import SessionLocal
    from poghiamo.services import home_probe, notify

    result = home_probe.probe()
    db = SessionLocal()
    try:
        home_probe.record(db, result)
        db.commit()
        notify.send_pending(db)
        db.commit()
    except Exception as e:
        db.rollback()
        logger.error(f"Home probe failed: {e}", exc_info=True)
    finally:
        db.close()


def _home_probe_loop(stop: threading.Event):
    # The web container creates new tables at startup; at a deploy both start
    # together, so give it a minute before the first write.
    stop.wait(60)
    while not stop.is_set():
        try:
            run_home_probe()
        except Exception as e:  # never let the thread die
            logger.error(f"Home probe loop: {e}", exc_info=True)
        stop.wait(HOME_PROBE_MINUTES * 60)


def run_notifications():
    from poghiamo.database.engine import SessionLocal
    from poghiamo.services import notifications

    if not notifications.configured():
        return
    db = SessionLocal()
    try:
        notifications.collect(db)
        db.commit()
        notifications.send_pending(db)
        db.commit()
    except Exception as e:
        db.rollback()
        logger.error(f"Notifications failed: {e}", exc_info=True)
    finally:
        db.close()


def run_weekly_report():
    from poghiamo.database.engine import SessionLocal
    from poghiamo.services import notify, ops_report

    db = SessionLocal()
    try:
        ops_report.queue(db)
        db.commit()
        notify.send_pending(db)
        db.commit()
    except Exception as e:
        db.rollback()
        logger.error(f"Weekly report failed: {e}", exc_info=True)
    finally:
        db.close()


# A first scan can only fail on an internal error (a failing source is logged,
# not fatal), but the new lane polls every few seconds: keep a failed artist
# out of it for a while instead of retrying it in a tight loop.
NEW_ARTIST_RETRY_SECONDS = 600
_new_artist_retry_at: dict[int, float] = {}
_imports_waiting = False


def run_new_artist():
    """New lane: first scan of ONE never-scanned followed artist, if any, so a
    bulk add such as a Spotify import drains one artist per tick. Artists added
    by hand go first (pipeline.new_artists_to_scan).

    The artists followed only through imports wait while rockol cannot go
    through the home PC. Drained over ZenRows, one import would spend the
    month's budget within the hour, and its artists would count as scanned with
    no rockol dates until their next refresh. A single add keeps the fallback."""
    global _imports_waiting
    from poghiamo.database.engine import SessionLocal
    from poghiamo.services.pipeline import imports_must_wait, new_artists_to_scan, scan_artist_by_id

    now = time.monotonic()
    for paused, until in list(_new_artist_retry_at.items()):
        if until <= now:
            del _new_artist_retry_at[paused]
    db = SessionLocal()
    try:
        wait = imports_must_wait(db)
        nxt = new_artists_to_scan(db, limit=1, skip_ids=_new_artist_retry_at, imports=not wait)
        artist_id = nxt[0].id if nxt else None
    finally:
        db.close()
    if wait != _imports_waiting:
        _imports_waiting = wait
        logger.info(
            "New lane: imported artists wait, rockol cannot go through the home PC."
            if wait
            else "New lane: imported artists go again, rockol goes through the home PC."
        )
    if artist_id is None:
        return
    logger.info(f"New artist id={artist_id}: first scan.")
    if scan_artist_by_id(artist_id) is None:
        _new_artist_retry_at[artist_id] = now + NEW_ARTIST_RETRY_SECONDS


# The refresh lane ticks every minute and rescans at most one artist per tick.
# Normally it keeps REFRESH_EVERY_MINUTES between two rescans, so artists added
# together do not hit the sources together when they come due. Once it falls
# behind (the oldest due artist has waited REFRESH_LATE_AFTER past its interval,
# as after a downtime or a night when the DICE crawl matched many artists) it
# rescans one a minute, but only while rockol goes through the home PC: catching
# up must not spend the ZenRows budget faster than the normal pace does.
REFRESH_TICK_SECONDS = 60
REFRESH_LATE_AFTER = dt.timedelta(hours=1)
_last_refresh_at: float | None = None


def _refresh_is_late(last_scanned_at: dt.datetime) -> bool:
    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    due_since = last_scanned_at.replace(tzinfo=None) + dt.timedelta(days=SCAN_INTERVAL_DAYS)
    return now - due_since > REFRESH_LATE_AFTER


def run_refresh():
    """Refresh lane: rescan ONE artist whose interval ran out, oldest first,
    when the pace above allows it."""
    global _last_refresh_at
    from poghiamo.database.engine import SessionLocal
    from poghiamo.services.pipeline import artists_due_for_scan, home_line_ready, scan_artist_by_id

    now = time.monotonic()
    db = SessionLocal()
    try:
        due = artists_due_for_scan(db, SCAN_INTERVAL_DAYS, limit=1)
        if not due:
            return
        artist_id = due[0].id
        catching_up = _refresh_is_late(due[0].last_scanned_at) and home_line_ready(db)
    finally:
        db.close()
    gap = REFRESH_TICK_SECONDS if catching_up else REFRESH_EVERY_MINUTES * 60
    # A tick may come a moment early; a few seconds of slack keep the pace.
    if _last_refresh_at is not None and now - _last_refresh_at < gap - 5:
        return
    _last_refresh_at = now
    logger.info(f"Refresh: artist id={artist_id}" + (", catching up." if catching_up else "."))
    scan_artist_by_id(artist_id)


# MusicBrainz identification runs in its own thread: the search endpoint sheds
# load with 503s, and a lookup retrying for half a minute must not hold up the
# scan lanes. It is not an event source, so it keeps its own 1 req/s pace
# (artist_search._mb_throttle) apart from theirs.
ENRICH_POLL_SECONDS = 5
ENRICH_RETRY_SECONDS = 600
_enrich_retry_at: dict[int, float] = {}


def run_enrichment():
    """Identify ONE followed artist still 'pending', hand adds first. A failed
    lookup pauses that artist for a while, so it cannot hold up the others."""
    from poghiamo.database.engine import SessionLocal
    from poghiamo.services import artist_search

    now = time.monotonic()
    for paused, until in list(_enrich_retry_at.items()):
        if until <= now:
            del _enrich_retry_at[paused]
    db = SessionLocal()
    try:
        artist = artist_search.next_to_enrich(db, skip_ids=_enrich_retry_at)
        artist_id = artist.id if artist else None
    finally:
        db.close()
    if artist_id is None:
        return
    status = artist_search.enrich_artist(artist_id)
    if status is None:
        _enrich_retry_at[artist_id] = now + ENRICH_RETRY_SECONDS
        logger.info(f"Artist id={artist_id}: MusicBrainz lookup failed, retried later.")
    else:
        logger.info(f"Artist id={artist_id}: identified on MusicBrainz, {status}.")


def _enrichment_loop(stop: threading.Event):
    while not stop.wait(ENRICH_POLL_SECONDS):
        try:
            run_enrichment()
        except Exception as e:  # never let the thread die
            logger.error(f"Enrichment loop: {e}", exc_info=True)


# Spotify imports are looked up in their own thread as well: Deezer and
# Wikidata are not event sources, and the minutes a large import takes must not
# hold up the scan lanes. Imports go one at a time, oldest first.
IMPORT_POLL_SECONDS = 10
IMPORT_RETRY_SECONDS = 120
IMPORT_MAX_FAILURES = 6
_import_failures: dict[int, int] = {}


def run_imports() -> float:
    """Move the imports on until none is left or a step fails. Returns the
    seconds to wait before the next call. A step that keeps failing (Deezer
    down for a quarter of an hour, or a bug) fails its import, which the user
    can retry, and the queue moves on."""
    from poghiamo.database.engine import SessionLocal
    from poghiamo.services import spotify_import

    db = SessionLocal()
    try:
        while True:
            try:
                import_id = spotify_import.process_next(db)
            except spotify_import.StepFailed as e:
                down = isinstance(e, spotify_import.LookupUnavailable)
                failures = _import_failures.get(e.import_id, 0) + 1
                if not down:
                    logger.error(f"Import id={e.import_id}: step failed: {e}", exc_info=e.__cause__)
                if failures < IMPORT_MAX_FAILURES:
                    _import_failures[e.import_id] = failures
                    if down:
                        logger.info(
                            f"Import id={e.import_id}: Deezer unavailable ({e}), "
                            f"attempt {failures}, again in {IMPORT_RETRY_SECONDS} s."
                        )
                    return IMPORT_RETRY_SECONDS
                _import_failures.pop(e.import_id, None)
                spotify_import.mark_failed(db, e.import_id, "deezer" if down else "error")
                logger.warning(f"Import id={e.import_id} failed after {failures} attempts.")
                return IMPORT_RETRY_SECONDS
            if import_id is None:
                return IMPORT_POLL_SECONDS
            _import_failures.pop(import_id, None)
    finally:
        db.close()


def _import_loop(stop: threading.Event):
    delay = IMPORT_POLL_SECONDS
    while not stop.wait(delay):
        try:
            delay = run_imports()
        except Exception as e:  # never let the thread die
            logger.error(f"Import loop: {e}", exc_info=True)
            delay = IMPORT_RETRY_SECONDS


def run_dice_slugs():
    """Match followed artists to DICE through its sitemap, when a crawl is due
    (resolve_slugs decides). Blocks this loop for up to an hour, hence a night slot."""
    from poghiamo.database.engine import SessionLocal
    from poghiamo.sources.dice import resolve_slugs

    db = SessionLocal()
    try:
        result = resolve_slugs(db)
        if result:
            logger.info(f"DICE slugs: {result}")
    except Exception as e:
        db.rollback()
        logger.error(f"DICE slug resolution failed: {e}", exc_info=True)
    finally:
        db.close()


def main():
    logger.info("Scheduler starting.")

    schedule.every().day.at("04:15").do(run_backup)
    schedule.every().day.at("04:30").do(run_purge_reset_links)
    schedule.every().day.at("03:00").do(run_dice_slugs)
    # Jobs run one after the other in this loop, so scans never overlap: a
    # single process, one artist at a time. After a downtime the due artists
    # are trickled through the refresh lane (run_refresh paces it), not caught
    # up in one burst.
    schedule.every(NEW_ARTIST_POLL_SECONDS).seconds.do(_guarded, run_new_artist)
    schedule.every(REFRESH_TICK_SECONDS).seconds.do(_guarded, run_refresh)
    schedule.every().monday.at("09:00").do(run_weekly_report)
    schedule.every(2).minutes.do(_guarded, run_notifications)

    from poghiamo.services import home_probe, notify

    threading.Thread(
        target=_enrichment_loop, args=(threading.Event(),), name="enrichment", daemon=True
    ).start()
    threading.Thread(
        target=_import_loop, args=(threading.Event(),), name="imports", daemon=True
    ).start()
    if home_probe.configured():
        threading.Thread(
            target=_home_probe_loop, args=(threading.Event(),), name="home-probe", daemon=True
        ).start()
        logger.info(
            f"Home probe every {HOME_PROBE_MINUTES} min; ops email "
            + ("on." if notify.enabled() else "off (SMTP_USER/SMTP_PASSWORD empty).")
        )

    if not todays_backup_path().exists():
        logger.info("No backup for today yet: taking one now.")
        run_backup()

    while True:
        schedule.run_pending()
        time.sleep(1)


def _guarded(job):
    """Run a scan job so that an unexpected error is logged and the loop goes on."""
    try:
        job()
    except Exception as e:
        logger.error(f"{job.__name__} failed: {e}", exc_info=True)


if __name__ == "__main__":
    main()
