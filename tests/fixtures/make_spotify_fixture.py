"""Write synthetic Spotify exports for the browser module's tests (tests/js).

    python3 tests/fixtures/make_spotify_fixture.py OUT_DIR

extended.zip mirrors the real extended streaming history: deflated entries with
data descriptors (Spotify's zips have flag 8 set), one stored entry, a video
file, a PDF and a folder entry. account.zip is the account-data format, with
its podcast file and a non-stream JSON. Every value is made up: the IP address
comes from the 192.0.2.0/24 documentation range. Python's zipfile is the writer
on purpose, so the reader is not tested against a writer of our own.
"""

import datetime as dt
import json
import sys
import zipfile
from pathlib import Path

END = dt.datetime(2026, 6, 30, 20, 0, tzinfo=dt.timezone.utc)
STAMP = (2026, 6, 30, 20, 0, 0)
FOLDER = "Spotify Extended Streaming History"


def extended_row(artist, track, album, when, ms):
    return {
        "ts": when.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "platform": "android",
        "ms_played": ms,
        "conn_country": "IT",
        "ip_addr": "192.0.2.44",
        "master_metadata_track_name": track,
        "master_metadata_album_artist_name": artist,
        "master_metadata_album_album_name": album,
        "spotify_track_uri": "spotify:track:fixture" if artist else None,
        "episode_name": None if artist else "Puntata di prova",
        "episode_show_name": None if artist else "Podcast di prova",
        "spotify_episode_uri": None,
        "audiobook_title": None,
        "audiobook_uri": None,
        "audiobook_chapter_uri": None,
        "audiobook_chapter_title": None,
        "reason_start": "trackdone",
        "reason_end": "trackdone",
        "shuffle": False,
        "skipped": False,
        "offline": False,
        "offline_timestamp": None,
        "incognito_mode": False,
    }


def plays(artist, album, tracks, *, times, ms, days_ago, step_hours=7):
    """`times` plays of each track, one every step_hours, ending days_ago
    before the end of the export."""
    rows = []
    for i, track in enumerate(tracks):
        for k in range(times):
            hours = days_ago * 24 + (i * times + k) * step_hours
            rows.append(extended_row(artist, track, album, END - dt.timedelta(hours=hours), ms))
    return rows


def extended_history():
    older, recent = [], []
    # Five years ago, a lot; nothing since: an old love, labelled "storico".
    older += plays("Vecchio Amore", "Gli anni d'oro", [f"Brano {i}" for i in range(8)],
                   times=20, ms=240_000, days_ago=5 * 365)
    # Heard now, across many tracks: the top of the ranking.
    recent += plays("Marco Castello", "Contenta tu", [f"Canzone {i}" for i in range(6)],
                    times=12, ms=200_000, days_ago=0)
    # Two spellings of one band, merged under the most listened one.
    recent += plays("I Cani", "Glamour", ["Velleità", "Non c'è niente di twee", "Wes Anderson"],
                    times=6, ms=180_000, days_ago=20)
    recent += plays("i cani", "Aurora", ["Questo nostro grande amore"], times=3, ms=180_000, days_ago=30)
    # Sleep sounds: four matching titles, all of its time.
    recent += plays("Zen Sounds", "Sleep Well", ["Rain Sounds", "Ocean Waves", "White Noise", "Brown Noise 432 Hz"],
                    times=10, ms=600_000, days_ago=10)
    # One matching title among others must not flag the artist.
    recent += plays("Diodato", "Che vita meravigliosa", ["Fai rumore", "Che vita meravigliosa", "Adesso",
                                                         "Ciao, ci vediamo", "Alfonsina e il mare"],
                    times=4, ms=210_000, days_ago=40)
    # Heard through one song only: the depth factor halves it.
    recent += plays("One Hit", "Estate", ["Tormentone"], times=40, ms=180_000, days_ago=15)
    # Rows that are not music, or not a play.
    recent.append(extended_row(None, None, None, END - dt.timedelta(days=3), 1_200_000))
    recent.append(extended_row("Marco Castello", "Canzone 0", "Contenta tu", END - dt.timedelta(days=2), 0))
    return older, recent


class _Unseekable:
    """A write-only stream: zipfile then writes data descriptors, as Spotify's zips have."""

    def __init__(self, f):
        self._f = f

    def write(self, data):
        return self._f.write(data)

    def flush(self):
        self._f.flush()


def _entry(zf, name, data, method=zipfile.ZIP_DEFLATED):
    info = zipfile.ZipInfo(name, date_time=STAMP)
    info.compress_type = method
    zf.writestr(info, data)


def write_extended(path: Path):
    older, recent = extended_history()
    video = [
        extended_row("Margherita Vicario", "Abaué", "Showtime", END - dt.timedelta(days=5), 200_000),
        extended_row(None, None, None, END - dt.timedelta(days=6), 900_000),
    ]
    with path.open("wb") as raw, zipfile.ZipFile(_Unseekable(raw), "w") as zf:
        _entry(zf, f"{FOLDER}/", b"")
        _entry(zf, f"{FOLDER}/Streaming_History_Audio_2021.json", json.dumps(older))
        _entry(zf, f"{FOLDER}/Streaming_History_Audio_2026.json", json.dumps(recent), zipfile.ZIP_STORED)
        _entry(zf, f"{FOLDER}/Streaming_History_Video_2026.json", json.dumps(video))
        _entry(zf, f"{FOLDER}/ReadMeFirst_ExtendedStreamingHistory.pdf", b"%PDF-1.4 not really")


def write_account(path: Path):
    def row(artist, track, days_ago, ms):
        when = END - dt.timedelta(days=days_ago)
        return {"endTime": when.strftime("%Y-%m-%d %H:%M"), "artistName": artist, "trackName": track, "msPlayed": ms}

    music = [row("Marco Castello", f"Canzone {i % 5}", i, 200_000) for i in range(40)]
    music += [row("Tamango", "Saudade", 100 + i, 180_000) for i in range(10)]
    podcasts = [{"endTime": "2026-06-01 10:00", "podcastName": "Podcast di prova",
                 "episodeName": "Puntata 1", "msPlayed": 1_800_000}]
    with zipfile.ZipFile(path, "w") as zf:
        _entry(zf, "Spotify Account Data/StreamingHistory_music_0.json", json.dumps(music))
        _entry(zf, "Spotify Account Data/StreamingHistory_podcast_0.json", json.dumps(podcasts))
        _entry(zf, "Spotify Account Data/Userdata.json", json.dumps({"username": "fixture", "country": "IT"}))


def main(out: str):
    folder = Path(out)
    folder.mkdir(parents=True, exist_ok=True)
    write_extended(folder / "extended.zip")
    write_account(folder / "account.zip")


if __name__ == "__main__":
    main(sys.argv[1])
