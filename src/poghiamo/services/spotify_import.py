"""Importing followed artists from a Spotify data export.

The export is read in the browser (static/js/spotify_import.js); the server
receives only per-artist aggregates, stores them as an import with its
candidates, and the scheduler looks them up later. The models below are the
contract with the browser: any field not listed is refused, so timestamps, IP
addresses or track titles cannot be stored even by a modified client.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select

from poghiamo.database.models import ImportCandidate, SpotifyImport
from poghiamo.services.artist_search import normalize_name
from poghiamo.services.feed import now_utc_naive

MAX_ARTISTS = 600
TEXT_MAX = 200
# Statuses of an import that is still the user's current one.
OPEN = ("queued", "running", "ready", "failed")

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
    """The user's latest import still open (not confirmed nor discarded)."""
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
    previous = (
        db.query(SpotifyImport)
        .filter(SpotifyImport.user_id == user.id, SpotifyImport.status.in_(OPEN))
        .all()
    )
    if any(p.status == "running" for p in previous):
        raise ImportRunning()
    for p in previous:
        db.delete(p)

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
