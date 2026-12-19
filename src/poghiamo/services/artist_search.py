# services/artist_search.py
"""Deezer autocomplete + MusicBrainz enrichment.

The browser never talks to these APIs: the backend proxies (keeping the
privacy page's no-third-party promise) and caches. Deezer answers the
as-you-type suggestions (names + images); MusicBrainz resolves the canonical
identity (MBID, country) asynchronously after an artist is added.
"""

import logging
import re
import threading
import time
import unicodedata

import requests
from pydantic import BaseModel

logger = logging.getLogger(__name__)

DEEZER_SEARCH_URL = "https://api.deezer.com/search/artist"
MUSICBRAINZ_SEARCH_URL = "https://musicbrainz.org/ws/2/artist"
_MB_USER_AGENT = "poghiamo/0.1 (https://poghiamo.quest)"
# Below this Lucene score the top MusicBrainz hit is too fuzzy to trust.
_MB_MIN_SCORE = 85


class ArtistSuggestion(BaseModel):
    deezer_id: int | None = None
    name: str
    image_url: str | None = None


class MusicBrainzMatch(BaseModel):
    mbid: str
    name: str
    country: str | None = None
    score: int


def normalize_name(name: str) -> str:
    """Accent-stripped, casefolded, whitespace-collapsed form used for dedup."""
    name = unicodedata.normalize("NFKD", name)
    name = "".join(c for c in name if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", name).strip().casefold()


# Tiny TTL cache for suggestion queries (per-process; plenty at this scale).
_cache: dict[str, tuple[float, list[ArtistSuggestion]]] = {}
_CACHE_TTL = 300.0
_CACHE_MAX = 256


def search_deezer(query: str, limit: int = 8) -> list[ArtistSuggestion]:
    key = normalize_name(query)
    now = time.monotonic()
    hit = _cache.get(key)
    if hit and now - hit[0] < _CACHE_TTL:
        return hit[1]

    resp = requests.get(DEEZER_SEARCH_URL, params={"q": query, "limit": limit}, timeout=6)
    resp.raise_for_status()
    results = [
        ArtistSuggestion(
            deezer_id=item.get("id"),
            name=item["name"],
            image_url=item.get("picture_medium") or item.get("picture") or None,
        )
        for item in resp.json().get("data", [])
        if item.get("name")
    ]

    if len(_cache) >= _CACHE_MAX:
        _cache.clear()
    _cache[key] = (now, results)
    return results


# MusicBrainz asks for at most 1 request/second: process-wide throttle (the
# scheduler's enrichment thread is the only caller today, the lock keeps it safe).
_mb_lock = threading.Lock()
_mb_last_call = 0.0
_MB_RETRIES = 2  # extra attempts on a 503; MusicBrainz's search sheds load often


def _mb_throttle() -> None:
    global _mb_last_call
    with _mb_lock:
        wait = 1.1 - (time.monotonic() - _mb_last_call)
        if wait > 0:
            time.sleep(wait)
        _mb_last_call = time.monotonic()


def _mb_request(name: str) -> requests.Response:
    """Throttled MusicBrainz GET that retries a few times on 503. Its search
    endpoint returns 503 under load far more than it actually fails; a short
    backoff clears most of them, which is the difference between an artist
    resolving and getting stuck 'pending' (spinning in the UI)."""
    resp = None
    for attempt in range(_MB_RETRIES + 1):
        _mb_throttle()
        resp = requests.get(
            MUSICBRAINZ_SEARCH_URL,
            params={"query": f'artist:"{name}"', "fmt": "json", "limit": 3},
            headers={"User-Agent": _MB_USER_AGENT},
            timeout=8,
        )
        if resp.status_code != 503 or attempt == _MB_RETRIES:
            return resp
        time.sleep(1.5 * (attempt + 1))
    return resp


def search_musicbrainz(name: str) -> MusicBrainzMatch | None:
    resp = _mb_request(name)
    resp.raise_for_status()
    artists = resp.json().get("artists", [])
    if not artists:
        return None
    top = artists[0]
    score = int(top.get("score", 0))
    if score < _MB_MIN_SCORE:
        return None
    return MusicBrainzMatch(
        mbid=top["id"], name=top.get("name", name), country=top.get("country"), score=score
    )


def next_to_enrich(db, skip_ids=()):
    """The followed artist the enrichment lane should identify next: still
    'pending', hand adds before imports, longest waiting first."""
    from sqlalchemy import case, select

    from poghiamo.database.models import Artist
    from poghiamo.services.follows import added_by_hand, followed_artist_ids

    by_hand = added_by_hand()
    query = select(Artist).where(
        Artist.id.in_(followed_artist_ids()), Artist.resolution_status == "pending"
    )
    skip_ids = list(skip_ids)
    if skip_ids:
        query = query.where(Artist.id.not_in(skip_ids))
    query = query.order_by(case((by_hand, 0), else_=1), Artist.created_at.asc(), Artist.id.asc())
    return db.execute(query.limit(1)).scalars().first()


def enrich_artist(artist_id: int) -> str | None:
    """Resolve MBID/country for a pending artist (the scheduler's enrichment
    lane). Returns the new resolution_status, or None when the artist is still
    pending because the lookup failed, and the lane should retry it later.

    Opens its own session, so it is safe in any thread.
    """
    from poghiamo.database.engine import SessionLocal
    from poghiamo.database.models import Artist

    db = SessionLocal()
    try:
        artist = db.get(Artist, artist_id)
        if artist is None or artist.resolution_status != "pending":
            return artist.resolution_status if artist else None
        try:
            match = search_musicbrainz(artist.name)
        except requests.RequestException as e:
            logger.warning(f"MusicBrainz lookup failed for '{artist.name}': {e}")
            return None
        if match is None:
            artist.resolution_status = "unmatched"
        elif (
            db.query(Artist).filter(Artist.mbid == match.mbid, Artist.id != artist.id).first()
            is not None
        ):
            # Another row already owns this MBID: likely a duplicate to merge later.
            artist.resolution_status = "unmatched"
            logger.warning(f"MBID {match.mbid} already taken; '{artist.name}' left unmatched.")
        else:
            artist.mbid = match.mbid
            artist.country = match.country
            artist.resolution_status = "resolved"
        db.commit()
        return artist.resolution_status
    except Exception as e:
        db.rollback()
        logger.error(f"Artist enrichment failed for id={artist_id}: {e}", exc_info=True)
        return None
    finally:
        db.close()
