"""Importing followed artists from a Spotify data export.

The export is read in the browser (static/js/spotify_import.js); the server
receives only per-artist aggregates, stores them as an import with its
candidates, and the scheduler looks them up later. The models below are the
contract with the browser: any field not listed is refused, so timestamps, IP
addresses or track titles cannot be stored even by a modified client.

The lookup (process_next, called by the scheduler's import thread) finds each
candidate's Deezer page, picking among namesakes the one carrying the albums
the user listened to, and its latest release; then one Wikidata query flags
the bands that split up, the artists who died and those on a break. Every
candidate is sorted into a section with the reason shown to the user: nothing
is left out on our own judgement, the user picks.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Annotated, Literal

import requests
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm.exc import StaleDataError

from poghiamo.database.models import (
    FOLLOW_FROM_IMPORT,
    Artist,
    Follow,
    ImportCandidate,
    SpotifyImport,
)
from poghiamo.services import notifications
from poghiamo.services.artist_search import normalize_name
from poghiamo.services.feed import now_utc_naive
from poghiamo.services.follows import follow_artist

logger = logging.getLogger(__name__)

MAX_ARTISTS = 600
TEXT_MAX = 200
# Every status: confirmed and discarded imports are deleted at once.
OPEN = ("queued", "running", "ready", "failed")
# Sections of the review page, in page order.
SECTIONS = ("active", "check", "inactive", "not_found", "removed", "followed")
# The review page shows the artists holding this share of the listening; the
# rest of each section sits behind "Mostra altri".
SHOW_MASS = 0.8

Month = Annotated[str, Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")]
Text = Annotated[str, Field(max_length=TEXT_MAX)]


class ImportArtistIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Text
    score: float = Field(ge=0, le=1)
    label: Literal["ora", "storico"]
    hours: float = Field(ge=0, le=1_000_000)
    hours_12m: float = Field(ge=0, le=1_000_000)
    albums: list[Text] = Field(default_factory=list, max_length=5)
    ambient: bool = False
    last_year: int = Field(ge=2000, le=2100)

    @field_validator("name")
    @classmethod
    def _named(cls, value: str) -> str:
        value = value.strip()
        if not normalize_name(value):
            raise ValueError("empty name")
        return value


class ImportIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    format: Literal["extended", "account"]
    period_from: Month
    period_to: Month
    streams: int = Field(ge=1, le=100_000_000)
    artists_total: int = Field(ge=1, le=10_000_000)
    artists: list[ImportArtistIn] = Field(min_length=1, max_length=MAX_ARTISTS)


class ImportRunning(Exception):
    """The user's previous import is being looked up right now."""


def current_import(db, user) -> SpotifyImport | None:
    """The user's latest import (confirmed and discarded ones are gone)."""
    return (
        db.query(SpotifyImport)
        .filter(SpotifyImport.user_id == user.id, SpotifyImport.status.in_(OPEN))
        .order_by(SpotifyImport.id.desc())
        .first()
    )


def create_import(db, user, data: ImportIn) -> SpotifyImport:
    """Store an upload as a queued import, replacing the user's previous open
    one. Raises ImportRunning while that one is being looked up. Rows come in
    score order; a repeated name (by normalized form) keeps its first row. The
    caller commits."""
    previous = [
        i
        for (i,) in db.query(SpotifyImport.id).filter(
            SpotifyImport.user_id == user.id, SpotifyImport.status.in_(OPEN)
        )
    ]
    if previous:
        # The import thread may claim one of them between that read and these
        # deletes: they skip a running import, and finding one aborts the upload
        # (the caller does not commit, so nothing is deleted).
        deletable = select(SpotifyImport.id).where(
            SpotifyImport.id.in_(previous), SpotifyImport.status != "running"
        )
        db.query(ImportCandidate).filter(ImportCandidate.import_id.in_(deletable)).delete(
            synchronize_session=False
        )
        gone = (
            db.query(SpotifyImport)
            .filter(SpotifyImport.id.in_(previous), SpotifyImport.status != "running")
            .delete(synchronize_session=False)
        )
        if gone != len(previous):
            raise ImportRunning()

    imp = SpotifyImport(
        user_id=user.id,
        status="queued",
        format=data.format,
        period_from=data.period_from,
        period_to=data.period_to,
        streams=data.streams,
        artists_total=data.artists_total,
        created_at=now_utc_naive(),
    )
    seen = set()
    for row in data.artists:
        key = normalize_name(row.name)
        if key in seen:
            continue
        seen.add(key)
        candidate = ImportCandidate(
            position=len(seen) - 1,
            name=row.name,
            name_normalized=key,
            score=row.score,
            label=row.label,
            hours=row.hours,
            hours_12m=row.hours_12m,
            ambient=row.ambient,
            last_year=row.last_year,
        )
        candidate.albums = [a.strip() for a in row.albums if a.strip()]
        imp.candidates.append(candidate)
    db.add(imp)
    db.flush()
    return imp


def candidate_count(db, imp: SpotifyImport) -> int:
    return db.query(ImportCandidate).filter(ImportCandidate.import_id == imp.id).count()


def delete_user_imports(db, user_id: int) -> None:
    """Account deletion: the user's imports and their candidates. The caller
    commits. Bulk deletes, which run at once, like the rest of the purge: an
    ORM delete would be flushed after the user's row, against the foreign key."""
    ids = select(SpotifyImport.id).where(SpotifyImport.user_id == user_id)
    db.query(ImportCandidate).filter(ImportCandidate.import_id.in_(ids)).delete(synchronize_session=False)
    db.query(SpotifyImport).filter(SpotifyImport.user_id == user_id).delete(synchronize_session=False)


# Lookup.

DEEZER_API = "https://api.deezer.com"
WIKIDATA_SPARQL = "https://query.wikidata.org/sparql"
USER_AGENT = "poghiamo/0.1 (https://poghiamo.quest)"
# Deezer allows 50 calls every 5 s per IP; this leaves room for the web's
# autocomplete, which shares the address.
DEEZER_GAP = 0.2
DEEZER_TRIES = 4
# Exact-name pages compared for album overlap, most fans first. Deezer merges
# some namesakes on one page, and that cannot be split; separate pages can.
DEEZER_PAGES = 3
WIKIDATA_CHUNK = 300
# A release within this many days counts as recent.
RECENT_DAYS = 730
# A Wikidata work period that ended in this year or later reads as a break,
# earlier as a stop.
BREAK_FROM_YEAR = 2020
KEEP_DAYS = 7

_http = requests.Session()
_http.headers["User-Agent"] = USER_AGENT
_pause = time.sleep
_deezer_lock = threading.Lock()
_deezer_last = 0.0


class StepFailed(Exception):
    """A step of an import went wrong and nothing of it was written. The
    scheduler tries the same step again later, and fails the import if this
    goes on, so one bad import cannot hold up the others for ever."""

    def __init__(self, import_id: int, detail: str):
        super().__init__(detail)
        self.import_id = import_id


class LookupUnavailable(StepFailed):
    """Deezer did not answer."""


class _DeezerDown(Exception):
    pass


def _deezer_get(path: str, params: dict) -> dict:
    """GET on Deezer's open API, one call every DEEZER_GAP seconds in this
    process. Deezer reports its quota errors inside a 200 answer (code 4);
    those, 429, 5xx and network errors are retried with a growing pause."""
    global _deezer_last
    detail = ""
    for attempt in range(DEEZER_TRIES):
        if attempt:
            _pause(2 * attempt)
        with _deezer_lock:
            wait = DEEZER_GAP - (time.monotonic() - _deezer_last)
            if wait > 0:
                _pause(wait)
            _deezer_last = time.monotonic()
        try:
            resp = _http.get(f"{DEEZER_API}/{path}", params=params, timeout=10)
            if resp.status_code == 429 or resp.status_code >= 500:
                detail = f"HTTP {resp.status_code}"
                continue
            resp.raise_for_status()
            data = resp.json()
        except (requests.RequestException, ValueError) as e:
            detail = type(e).__name__
            continue
        if not isinstance(data, dict):
            raise _DeezerDown("unexpected answer")
        if (data.get("error") or {}).get("code") == 4:
            detail = "quota"
            continue
        return data
    raise _DeezerDown(detail)


def _title_key(title: str) -> str:
    """An album title reduced for matching: no bracketed edition, no " - ..."
    suffix, letters and digits only (any script)."""
    t = normalize_name(title)
    t = re.sub(r"[(\[].*?[)\]]", " ", t)
    t = re.sub(r"\s-\s.*$", " ", t)
    return re.sub(r"[\W_]+", "", t)


def _latest_release(releases: list[dict]) -> tuple[date, str] | None:
    """The most recent dated release that is not a compilation."""
    best = None
    for r in releases:
        if r.get("record_type") == "compile":
            continue
        try:
            day = date.fromisoformat(r.get("release_date") or "")
        except ValueError:  # "0000-00-00" and the like
            continue
        if best is None or day > best[0]:
            best = (day, (r.get("title") or "").strip()[:200])
    return best


def _name_key(name: str) -> str:
    """A name as compared with Deezer's: no punctuation nor spaces, so Spotify's
    "Barry Can't Swim" meets Deezer's "Barry Can’t Swim". A name made only of
    symbols ("!!!") keeps them."""
    normalized = normalize_name(name)
    return re.sub(r"[\W_]+", "", normalized) or normalized


@dataclass
class DeezerMatch:
    deezer_id: int
    name: str
    image_url: str | None
    fans: int
    overlap: int
    latest: tuple[date, str] | None


def lookup_deezer(name: str, albums: list[str]) -> DeezerMatch | None:
    """The Deezer page of an artist: among the pages with its name (_name_key),
    the one with most of the listened albums, then the one with most fans.
    None when no page has that name."""
    key = _name_key(name)
    found = _deezer_get("search/artist", {"q": name, "limit": 15}).get("data") or []
    pages = [
        a
        for a in found
        if isinstance(a, dict) and a.get("id") and _name_key(a.get("name") or "") == key
    ]
    pages.sort(key=lambda a: -(a.get("nb_fan") or 0))
    listened = {_title_key(a) for a in albums} - {""}
    best = None
    for page in pages[:DEEZER_PAGES]:
        releases = _deezer_get(f"artist/{page['id']}/albums", {"limit": 300}).get("data") or []
        titles = {_title_key(r.get("title") or "") for r in releases if isinstance(r, dict)}
        match = DeezerMatch(
            deezer_id=int(page["id"]),
            name=(page.get("name") or name)[:200],
            image_url=page.get("picture_medium") or page.get("picture") or None,
            fans=page.get("nb_fan") or 0,
            overlap=len(listened & titles),
            latest=_latest_release([r for r in releases if isinstance(r, dict)]),
        )
        if best is None or (match.overlap, match.fans) > (best.overlap, best.fans):
            best = match
        if listened and match.overlap == len(listened):
            break
    return best


def _year(value: str) -> int | None:
    # Wikidata dates come as "2019-01-01T00:00:00Z"; "unknown value" as a URI.
    m = re.match(r"^(\d{4})-", value)
    return int(m.group(1)) if m else None


def wikidata_flags(deezer_ids: list[int]) -> dict[int, dict]:
    """End of activity per Deezer artist id, from the Wikidata items carrying
    it (P2722): dissolved (P576), death (P570), and a work period end (P2032)
    unless a later work period start (P2031) says they came back. Years only.
    Any failure gives no flags: the import goes on without them."""
    flags: dict[int, dict] = {}
    ids = sorted(set(deezer_ids))
    for i in range(0, len(ids), WIKIDATA_CHUNK):
        values = " ".join(f'"{d}"' for d in ids[i : i + WIKIDATA_CHUNK])
        query = (
            "SELECT ?dz ?dissolved ?death ?end ?start WHERE { VALUES ?dz { %s } "
            "?item wdt:P2722 ?dz . "
            "OPTIONAL { ?item wdt:P576 ?dissolved } OPTIONAL { ?item wdt:P570 ?death } "
            "OPTIONAL { ?item wdt:P2032 ?end } OPTIONAL { ?item wdt:P2031 ?start } }" % values
        )
        try:
            resp = _http.post(
                WIKIDATA_SPARQL,
                data={"query": query},
                headers={"Accept": "application/sparql-results+json"},
                timeout=60,
            )
            resp.raise_for_status()
            rows = resp.json()["results"]["bindings"]
        except (requests.RequestException, ValueError, KeyError, TypeError) as e:
            logger.warning(f"Wikidata lookup failed ({type(e).__name__}): import goes on without it.")
            return {}
        for row in rows:
            try:
                dz = int(row["dz"]["value"])
            except (KeyError, ValueError, TypeError):
                continue
            entry = flags.setdefault(dz, {})
            for field in ("dissolved", "death", "end", "start"):
                year = _year((row.get(field) or {}).get("value", ""))
                if year is not None:
                    entry[field] = max(year, entry.get(field, year))
    out = {}
    for dz, e in flags.items():
        end = e.get("end")
        if end is not None and e.get("start", end) > end:
            end = None
        out[dz] = {"dissolved": e.get("dissolved"), "death": e.get("death"), "paused": end}
    return out


def classify(c: ImportCandidate, follow_state: str | None, today: date) -> tuple[str, str | None]:
    """Section and reason of a looked-up candidate; the first rule that applies
    wins. follow_state is the user's follow of the same artist, if any."""
    latest = c.latest_release_date
    if follow_state == "active":
        return "followed", None
    if follow_state == "removed":
        return "removed", None
    if c.deezer_id is None:
        return "not_found", None
    if c.wd_death:
        return "inactive", f"morte nel {c.wd_death}"
    if c.wd_dissolved:
        # A release after the split: a reunion, or just a reissue.
        if latest and latest.year > c.wd_dissolved:
            return "check", f"gruppo sciolto nel {c.wd_dissolved}, ma c'è un'uscita del {latest.year}"
        return "inactive", f"gruppo sciolto nel {c.wd_dissolved}"
    if c.wd_paused_since:
        if c.wd_paused_since >= BREAK_FROM_YEAR:
            return "check", f"in pausa dal {c.wd_paused_since}"
        return "inactive", f"attività ferma dal {c.wd_paused_since}"
    if c.ambient:
        return "check", "sembrano suoni per rilassarsi o dormire"
    if c.albums and not c.album_overlap:
        return "check", "forse un omonimo: su questa pagina non c'è nessuno dei tuoi album"
    if latest is None:
        return "check", "nessuna uscita su Deezer"
    if latest < today - timedelta(days=RECENT_DAYS):
        return "check", "niente di nuovo da più di due anni"
    return "active", None


def _user_follows(db, user_id: int) -> tuple[dict[str, Follow], dict[int, Follow]]:
    follows = db.query(Follow).join(Artist).filter(Follow.user_id == user_id).all()
    by_name = {f.artist.name_normalized: f for f in follows}
    by_deezer = {f.artist.deezer_id: f for f in follows if f.artist.deezer_id is not None}
    return by_name, by_deezer


def _look_up(db, imp: SpotifyImport, c: ImportCandidate) -> None:
    by_name, _ = _user_follows(db, imp.user_id)
    known = by_name.get(c.name_normalized)
    if known is not None:
        # Already followed or removed: no lookup, the artist's page is known.
        c.deezer_id = known.artist.deezer_id
        c.deezer_name = known.artist.name
        c.image_url = known.artist.image_url
    else:
        try:
            match = lookup_deezer(c.name, c.albums)
        except _DeezerDown as e:
            raise LookupUnavailable(imp.id, str(e)) from None
        if match is not None:
            c.deezer_id = match.deezer_id
            c.deezer_name = match.name
            c.image_url = match.image_url
            c.album_overlap = match.overlap
            if match.latest:
                c.latest_release_date, c.latest_release_title = match.latest
    c.resolved = True
    imp.progress = (imp.progress or 0) + 1


def _finish(db, imp: SpotifyImport, today: date) -> None:
    candidates = (
        db.query(ImportCandidate)
        .filter(ImportCandidate.import_id == imp.id)
        .order_by(ImportCandidate.position)
        .all()
    )
    flags = wikidata_flags([c.deezer_id for c in candidates if c.deezer_id is not None])
    by_name, by_deezer = _user_follows(db, imp.user_id)
    for c in candidates:
        f = flags.get(c.deezer_id) or {}
        c.wd_dissolved, c.wd_death, c.wd_paused_since = f.get("dissolved"), f.get("death"), f.get("paused")
        follow = by_name.get(c.name_normalized) or by_deezer.get(c.deezer_id)
        c.section, c.reason = classify(c, follow.state if follow else None, today)
    imp.status = "ready"
    imp.finished_at = now_utc_naive()
    imp.progress = len(candidates)
    notifications.queue_import_ready(db, imp.user_id, imp.id, imp.finished_at)
    sections: dict[str, int] = {}
    for c in candidates:
        sections[c.section] = sections.get(c.section, 0) + 1
    logger.info(
        f"Import id={imp.id} ready: {len(candidates)} artists, "
        + ", ".join(f"{k} {v}" for k, v in sorted(sections.items()))
        + f"; Wikidata knew {len(flags)}."
    )


def process_next(db, *, today: date | None = None) -> int | None:
    """One step on the oldest import in progress: claim it, look up one
    candidate, or finish it (Wikidata, sections, ready). Returns the id
    of the import it moved on, None when there is nothing to do. Every step
    commits, so a restart resumes where it stopped. Raises LookupUnavailable
    when Deezer does not answer, StepFailed on any other error.

    The web may delete the import meanwhile (account deletion, the nightly
    purge, a new upload while it was still queued): the step then finds
    nothing to update, gives up quietly and returns None, so the caller waits
    for its next poll instead of spinning on a row that is going away."""
    imp = (
        db.query(SpotifyImport)
        .filter(SpotifyImport.status.in_(("queued", "running")))
        .order_by(SpotifyImport.status == "queued", SpotifyImport.id)
        .first()
    )
    if imp is None:
        return None
    imp_id = imp.id
    try:
        if imp.status == "queued":
            claimed = (
                db.query(SpotifyImport)
                .filter(SpotifyImport.id == imp_id, SpotifyImport.status == "queued")
                .update({"status": "running", "started_at": now_utc_naive()}, synchronize_session=False)
            )
            if claimed:
                logger.info(f"Import id={imp_id}: lookup started.")
        else:
            c = (
                db.query(ImportCandidate)
                .filter(ImportCandidate.import_id == imp_id, ImportCandidate.resolved.is_(False))
                .order_by(ImportCandidate.position)
                .first()
            )
            if c is None:
                _finish(db, imp, today or now_utc_naive().date())
            else:
                _look_up(db, imp, c)
        db.commit()
    except StaleDataError:
        db.rollback()
        logger.info(f"Import id={imp_id} was deleted during its lookup.")
        return None
    except StepFailed:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        raise StepFailed(imp_id, repr(e)) from e
    return imp_id


def mark_failed(db, import_id: int, error: str) -> None:
    db.query(SpotifyImport).filter(
        SpotifyImport.id == import_id, SpotifyImport.status == "running"
    ).update({"status": "failed", "error": error, "finished_at": now_utc_naive()}, synchronize_session=False)
    db.commit()


def retry(imp: SpotifyImport) -> None:
    """Queue a failed import again; what was already looked up is kept."""
    imp.status = "queued"
    imp.error = None
    imp.finished_at = None


def purge_expired(db, *, now=None) -> int:
    """Nightly: any import uploaded more than KEEP_DAYS ago, whatever its state.
    The caller commits."""
    now = now or now_utc_naive()
    expired = SpotifyImport.created_at < now - timedelta(days=KEEP_DAYS)
    ids = select(SpotifyImport.id).where(expired)
    db.query(ImportCandidate).filter(ImportCandidate.import_id.in_(ids)).delete(synchronize_session=False)
    return db.query(SpotifyImport).filter(expired).delete(synchronize_session=False)


# The review page.


def review(db, imp: SpotifyImport) -> dict[str, list[tuple[ImportCandidate, bool]]]:
    """The candidates by section, best ranked first, each with whether it lies
    past the first SHOW_MASS of the listening (behind "Mostra altri")."""
    out: dict[str, list] = {s: [] for s in SECTIONS}
    mass = 0.0
    for c in (
        db.query(ImportCandidate)
        .filter(ImportCandidate.import_id == imp.id)
        .order_by(ImportCandidate.position)
    ):
        out[c.section if c.section in out else "check"].append((c, mass >= SHOW_MASS))
        mass += c.score
    return out


def delete_import(db, import_id: int) -> None:
    """The caller commits. A push still owed for it finds nothing and is dropped."""
    db.query(ImportCandidate).filter(ImportCandidate.import_id == import_id).delete(
        synchronize_session=False
    )
    db.query(SpotifyImport).filter(SpotifyImport.id == import_id).delete(synchronize_session=False)


def confirm(db, user, imp: SpotifyImport, candidate_ids: set[int]) -> int:
    """Follow the chosen candidates of a ready import, then delete it. Rows are
    followed best ranked first: the scan queue takes imported artists in id
    order, so the user's favourites get their dates first. A removed follow
    comes back only if its row was chosen, and ids from another import are
    ignored. The user keeps the date and the month of listening the file went
    up to. Returns how many artists the user follows now and did not before.
    The caller commits."""

    def active_follows() -> int:
        return db.query(Follow).filter(Follow.user_id == user.id, Follow.state == "active").count()

    before = active_follows()
    chosen = (
        db.query(ImportCandidate)
        .filter(
            ImportCandidate.import_id == imp.id,
            ImportCandidate.id.in_(candidate_ids),
            ImportCandidate.section != "followed",
        )
        .order_by(ImportCandidate.position)
        .all()
    )
    for c in chosen:
        follow_artist(
            db, user, c.name, deezer_id=c.deezer_id, image_url=c.image_url, source=FOLLOW_FROM_IMPORT
        )
    db.flush()
    added = active_follows() - before
    user.spotify_imported_at = now_utc_naive()
    user.spotify_listened_to = imp.period_to
    delete_import(db, imp.id)
    return added
