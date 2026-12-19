# services/images.py
"""Artist pictures served from our own address.

Pages never load images from Deezer: each request would tell Deezer's CDN
which artists the person looking follows. The server fetches a picture once,
by the hash in its Deezer URL, keeps it on disk and serves it at
/img/artist/<hash>.jpg. The upstream address is rebuilt from that hash alone,
so the route cannot be pointed anywhere else. Stored URLs of any other shape
are not shown at all: the pages fall back to the artist's initial.
"""

import logging
import os
import re
import tempfile
import time
from pathlib import Path

import requests

from poghiamo.config import IMAGE_CACHE_DIR

logger = logging.getLogger(__name__)

_DEEZER_PICTURE = re.compile(
    r"^https://(?:cdn-images|e-cdns-images)\.dzcdn\.net/images/artist/([0-9a-f]{32})/"
    r"\d{2,4}x\d{2,4}-[0-9a-z-]+\.jpg$"
)
_HASH = re.compile(r"^[0-9a-f]{32}$")
# 250 px covers the largest avatar (56 CSS px) on a 3x screen.
UPSTREAM = "https://cdn-images.dzcdn.net/images/artist/{}/250x250-000000-80-0-0.jpg"
MAX_BYTES = 512 * 1024
KEEP_DAYS = 30
# A picture Deezer would not give is not asked for again for this long.
MISS_SECONDS = 3600
# Deezer answers any well-formed hash with a placeholder, so a logged-in user
# could have us store one file per made-up hash. About 400 MB, far above what
# the pages show; past it new pictures wait for the nightly prune.
MAX_FILES = 20_000
RECOUNT_SECONDS = 600

_http = requests.Session()
_http.headers["User-Agent"] = "poghiamo/0.1 (https://poghiamo.quest)"
_misses: dict[str, float] = {}
# Files in the cache, recounted now and then: the prune runs in the scheduler.
_files = {"count": 0, "at": float("-inf")}


def _room(folder: Path, now: float) -> bool:
    if now - _files["at"] > RECOUNT_SECONDS:
        _files["count"] = sum(1 for _ in folder.glob("*.jpg")) if folder.is_dir() else 0
        _files["at"] = now
    return _files["count"] < MAX_FILES


def local_url(url: str | None) -> str | None:
    """Our address for a stored Deezer artist picture, None for anything else."""
    match = _DEEZER_PICTURE.match(url or "")
    return f"/img/artist/{match.group(1)}.jpg" if match else None


def _download(url: str) -> bytes | None:
    try:
        resp = _http.get(url, timeout=8, stream=True)
        try:
            if resp.status_code != 200:
                return None
            data = b""
            for chunk in resp.iter_content(64 * 1024):
                data += chunk
                if len(data) > MAX_BYTES:
                    return None
            return data
        finally:
            resp.close()
    except requests.RequestException:
        return None


def picture_file(picture: str) -> Path | None:
    """The cached JPEG for a picture hash, fetched on first use. None when the
    hash is malformed or Deezer does not give a JPEG."""
    if not _HASH.match(picture):
        return None
    path = Path(IMAGE_CACHE_DIR) / f"{picture}.jpg"
    if path.exists():
        return path
    now = time.monotonic()
    if now - _misses.get(picture, -MISS_SECONDS) < MISS_SECONDS:
        return None
    if not _room(path.parent, now):
        logger.warning(f"Picture cache full ({MAX_FILES} files): not fetching more until the prune.")
        return None
    data = _download(UPSTREAM.format(picture))
    if not data or not data.startswith(b"\xff\xd8\xff"):
        if len(_misses) > 10_000:
            _misses.clear()
        _misses[picture] = now
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    # Two requests for one new picture may race: each writes its own temp file
    # and the rename makes either copy appear whole.
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".part")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except OSError:
        Path(tmp).unlink(missing_ok=True)
        raise
    _files["count"] += 1
    return path


def prune(now: float | None = None) -> int:
    """Nightly: pictures fetched more than KEEP_DAYS ago (fetched again when next
    shown) and temp files left by a crash. Returns how many files went."""
    folder = Path(IMAGE_CACHE_DIR)
    if not folder.is_dir():
        return 0
    now = now if now is not None else time.time()
    removed = 0
    for path in folder.iterdir():
        age = now - path.stat().st_mtime
        if (path.suffix == ".jpg" and age > KEEP_DAYS * 86400) or (path.suffix == ".part" and age > 3600):
            path.unlink(missing_ok=True)
            removed += 1
    return removed
