"""Adapter interface, the ScrapedEvent boundary schema, and shared helpers."""

from __future__ import annotations

import datetime as dt
import random
import re
import threading
import time
import unicodedata
from dataclasses import dataclass

from pydantic import BaseModel, field_validator, model_validator

from poghiamo import geo
from poghiamo.config import SCRAPER_USER_AGENT

_UA = SCRAPER_USER_AGENT


@dataclass(frozen=True)
class ArtistRef:
    """The minimal artist identity an adapter needs, decoupled from the ORM."""

    id: int
    name: str
    name_normalized: str


class ScrapedEvent(BaseModel):
    """Validated output of an adapter: one Italian concert of one artist.

    Adapters keep only Italian events, so `country` is always IT here. The
    pipeline resolves region from province/city and dedups across sources.
    """

    source: str
    source_event_id: str | None = None
    date: dt.date
    time: dt.time | None = None
    venue: str | None = None
    city: str | None = None
    province: str | None = None  # sigla; may be filled by the pipeline from city
    province_raw: str | None = None  # raw area text the source used (for review if unresolved)
    postcode: str | None = None  # Italian CAP, when the source gives an address
    lat: float | None = None
    lon: float | None = None
    ticket_url: str | None = None
    title: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _known_sigla(cls, data):
        """Keep `province` a real ISTAT sigla. Anything else a source puts there
        moves to province_raw, so it stays visible for review instead of
        becoming a province no area filter can match."""
        if isinstance(data, dict) and data.get("province"):
            sigla = str(data["province"]).strip().upper()
            if sigla in geo.region_of_province():
                data = {**data, "province": sigla}
            else:
                data = {**data, "province": None, "province_raw": data.get("province_raw") or data["province"]}
        return data

    @field_validator("postcode")
    @classmethod
    def _five_digits(cls, v):
        v = (v or "").strip()
        return v if re.fullmatch(r"\d{5}", v) else None


@dataclass
class FetchResult:
    """Events plus the transport that served them, for an adapter with more than
    one way to reach its source. Single-transport adapters return the bare list."""

    events: list[ScrapedEvent]
    via: str | None = None


def normalize_city(name: str | None) -> str:
    if not name:
        return ""
    name = unicodedata.normalize("NFKD", name)
    name = "".join(c for c in name if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", name).strip().casefold()


def resolve_area(
    city: str | None, province: str | None, postcode: str | None = None
) -> tuple[str | None, str | None]:
    """Return (province_sigla, region). Trust an explicit province; then the
    postcode, which also places frazioni and colloquial city names; then the city
    looked up in the ISTAT table (only when unambiguous)."""
    region_of = geo.region_of_province()
    if province and province in region_of:
        return province, region_of[province]
    from_cap = geo.province_of_postcode(postcode)
    if from_cap:
        return from_cap, region_of.get(from_cap)
    if city:
        candidates = geo.provinces_of_comune(city)
        if len(candidates) == 1:
            return candidates[0], region_of.get(candidates[0])
    return None, None


class RateLimiter:
    """Process-wide minimum spacing between calls (adapters run in threads).
    With `jitter`, each spacing gets a random extra of up to that many seconds,
    so the requests do not arrive with a fixed, machine-like rhythm."""

    def __init__(self, min_interval: float, jitter: float = 0.0):
        self._min = min_interval
        self._jitter = jitter
        self._lock = threading.Lock()
        self._last = 0.0

    def wait(self):
        with self._lock:
            spacing = self._min + (random.uniform(0, self._jitter) if self._jitter else 0.0)
            gap = spacing - (time.monotonic() - self._last)
            if gap > 0:
                time.sleep(gap)
            self._last = time.monotonic()


class SourceAdapter:
    """Base adapter. Subclasses set `name` and implement `fetch`.

    `fetch` MUST be self-contained: honor the adapter's own rate limit, keep
    only Italian events, and raise on failure (the pipeline records it and
    moves on). It must never return foreign dates. An adapter with several
    transports may return a FetchResult, and tag its exceptions with a `via`
    attribute, so the scan log records which one was used.
    """

    name: str = "base"

    @property
    def enabled(self) -> bool:
        return True

    def should_run(self, db, artist) -> bool:
        """Called by the pipeline (with a DB session) before each scan, so a
        self-governing adapter can skip this run, e.g. a budget-limited source
        that has spent its monthly quota. Default: always run when enabled."""
        return True

    def fetch(self, artist: ArtistRef) -> list[ScrapedEvent] | FetchResult:
        raise NotImplementedError
