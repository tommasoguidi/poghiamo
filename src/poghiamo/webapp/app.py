# webapp/app.py
import hashlib
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated

import requests
from fastapi import Depends, FastAPI, Form, Request
from pydantic import BaseModel, Field
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session, joinedload, object_session
from starlette.middleware.sessions import SessionMiddleware

from poghiamo.config import (
    HOME_PROBE_MINUTES,
    NEW_ARTIST_POLL_SECONDS,
    SCAN_INTERVAL_DAYS,
    SECRET_KEY,
    SESSION_HTTPS_ONLY,
    WEBAPP_URL,
)
from poghiamo.database.engine import get_db, init_db
from poghiamo.database.models import (
    Artist,
    Event,
    Follow,
    InviteToken,
    Notification,
    PushSubscription,
    PasswordResetToken,
    SavedEvent,
    SpotifyImport,
    User,
)
from poghiamo import geo
from poghiamo.services import (
    admin_picks,
    artist_search,
    feed,
    home_probe,
    images,
    notifications,
    notify,
    password_reset,
    pipeline,
    spotify_import,
)
from poghiamo.services.follows import follow_artist
from poghiamo.services.source_health import ago_it, source_health
from poghiamo.webapp.auth import (
    PASSWORD_ERRORS,
    RedirectToLogin,
    generate_invite_token,
    get_current_user,
    hash_password,
    password_problem,
    require_admin,
    require_user,
    start_session,
    verify_password,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
)
logger = logging.getLogger(__name__)


class _RedactResetToken(logging.Filter):
    """Keep reset links out of the uvicorn access log: only their hash is in
    the database, and the log should not undo that."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            if args[2].startswith("/reset?"):
                record.args = args[:2] + ("/reset?[redacted]",) + args[3:]
        return True


logging.getLogger("uvicorn.access").addFilter(_RedactResetToken())

_WEBAPP_DIR = Path(__file__).parent

# Fixed hash used to equalize login timing when the username does not exist.
_DUMMY_HASH = hash_password("timing-equalizer-not-a-real-password")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # DB setup at startup, not at import: importing this module has no side effects.
    init_db()
    yield


app = FastAPI(lifespan=lifespan)
app.add_middleware(
    SessionMiddleware,
    secret_key=SECRET_KEY,
    max_age=30 * 24 * 3600,
    https_only=SESSION_HTTPS_ONLY,  # Traefik terminates TLS; False only for local http dev
    same_site="lax",
)
app.mount("/static", StaticFiles(directory=str(_WEBAPP_DIR / "static")), name="static")

templates = Jinja2Templates(directory=str(_WEBAPP_DIR / "templates"))
# Use CDN in dev (no built tailwind.css), pre-built CSS in production (Docker)
_tailwind_css = _WEBAPP_DIR / "static" / "tailwind.css"


def asset_version(*paths: Path) -> str:
    """Short content hash for cache-busting a static file's URL. The CSS is
    served without Cache-Control, so browsers may reuse a stale copy for hours
    after a deploy that adds new classes; a new ?v= makes them fetch it. Files
    that load each other get one hash over all of them."""
    if not all(p.exists() for p in paths):
        return "dev"
    digest = hashlib.sha256()
    for p in paths:
        digest.update(p.read_bytes())
    return digest.hexdigest()[:12]


# The import worker loads the module with its own ?v=, so both share one hash.
_IMPORT_JS = [
    _WEBAPP_DIR / "static" / "js" / "spotify_import_worker.js",
    _WEBAPP_DIR / "static" / "js" / "spotify_import.js",
]

templates.env.globals.update(
    tailwind_dev=not _tailwind_css.exists(),
    css_version=asset_version(_tailwind_css),
    import_js_version=asset_version(*_IMPORT_JS),
    webapp_url=WEBAPP_URL,
)

_IT_MONTHS = [
    "gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno",
    "luglio", "agosto", "settembre", "ottobre", "novembre", "dicembre",
]


def _it_date(d):
    return f"{d.day} {_IT_MONTHS[d.month - 1]} {d.year}" if d else ""


def _it_month(d):
    return f"{_IT_MONTHS[d.month - 1].capitalize()} {d.year}" if d else ""


def _it_local_date(naive_utc):
    """A stored UTC timestamp as its day where the server runs (TZ=Europe/Rome)."""
    return _it_date(naive_utc.replace(tzinfo=timezone.utc).astimezone()) if naive_utc else ""


templates.env.filters["it_date"] = _it_date
templates.env.filters["img"] = images.local_url
templates.env.filters["it_month"] = _it_month
templates.env.filters["it_local_date"] = _it_local_date
templates.env.filters["it_ago"] = ago_it
templates.env.filters["local_time"] = home_probe.local_time
templates.env.globals["push_configured"] = notifications.configured()


@app.exception_handler(RedirectToLogin)
async def handle_redirect_to_login(request: Request, exc: RedirectToLogin):
    return RedirectResponse("/login", status_code=303)


# Features added after the guided tour was written, oldest first. The full tour
# shows them all; whoever took it before a feature came gets a short tour of
# what is new to them, once (NEWS in _tour.html).
NEWS = ("spotify", "picks")


def _tour_state(user) -> dict:
    """What _tour.html needs: the admin whose artists this user can pick from
    (None leaves that step out), and the features a short tour is due for. Until
    the full tour is done there are none, because that one comes first."""
    admin = admin_picks.trusted_admin(object_session(user), user)
    pending = NEWS[user.news_seen:] if user.tour_done_at is not None else ()
    return {
        "admin": admin.username if admin else None,
        "news": [n for n in pending if n != "picks" or admin],
    }


templates.env.globals["tour_state"] = _tour_state


def _landing_url(user) -> str:
    """Where a just-logged-in user lands: the guided tour until they have
    finished or skipped it once, otherwise the Calendario home."""
    return "/settings?tour=1" if user.tour_done_at is None else "/calendario"


# --- AUTH ROUTES ---


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, user: User = Depends(get_current_user)):
    if user:
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(request=request, name="login.html")


@app.post("/login")
def login(
    request: Request,
    db: Session = Depends(get_db),
    username: str = Form(...),
    password: str = Form(...),
):
    user = db.query(User).filter(User.username == username.strip()).first()
    if user:
        password_ok = verify_password(password, user.hashed_password)
    else:
        # Burn the same bcrypt cost for unknown usernames: no timing oracle.
        verify_password(password, _DUMMY_HASH)
        password_ok = False
    if not password_ok:
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={"error": "Nome utente o password non validi"},
        )
    start_session(request, user)
    return RedirectResponse(_landing_url(user), status_code=303)


@app.get("/signup", response_class=HTMLResponse)
def signup_page(request: Request, user: User = Depends(get_current_user), invite: str = None):
    if user:
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(
        request=request, name="signup.html", context={"invite": invite}
    )


@app.post("/signup")
def signup(
    request: Request,
    db: Session = Depends(get_db),
    username: str = Form(...),
    password: str = Form(...),
    confirm_password: str = Form(...),
    invite_code: str = Form(...),
):
    ctx = {"invite": invite_code}
    username = username.strip()

    # Validate invite token (single-use, 7-day lifetime, revocable)
    token_obj = (
        db.query(InviteToken)
        .filter(
            InviteToken.token == invite_code.strip(),
            InviteToken.used_by.is_(None),
            ~InviteToken.revoked,
            InviteToken.created_at >= datetime.now(timezone.utc) - timedelta(days=7),
        )
        .first()
    )
    if not token_obj:
        ctx["error"] = "Codice di invito non valido o già usato"
        return templates.TemplateResponse(request=request, name="signup.html", context=ctx)
    problem = password_problem(password, confirm_password)
    if problem:
        ctx["error"] = PASSWORD_ERRORS[problem]
        return templates.TemplateResponse(request=request, name="signup.html", context=ctx)
    if len(username) < 3:
        ctx["error"] = "Il nome utente deve avere almeno 3 caratteri"
        return templates.TemplateResponse(request=request, name="signup.html", context=ctx)
    if len(username) > 32:
        ctx["error"] = "Il nome utente può avere al massimo 32 caratteri"
        return templates.TemplateResponse(request=request, name="signup.html", context=ctx)
    if db.query(User).filter(User.username == username).first():
        ctx["error"] = "Nome utente già in uso"
        return templates.TemplateResponse(request=request, name="signup.html", context=ctx)

    # Create the user and consume the token in ONE transaction, with a guarded
    # UPDATE re-checking used_by IS NULL: two concurrent signups on the same
    # token cannot both succeed (the loser's update matches 0 rows).
    user = User(username=username, hashed_password=hash_password(password))
    db.add(user)
    db.flush()
    consumed = (
        db.query(InviteToken)
        .filter(InviteToken.id == token_obj.id, InviteToken.used_by.is_(None))
        .update({"used_by": user.id, "used_at": datetime.now(timezone.utc)})
    )
    if consumed != 1:
        db.rollback()
        ctx["error"] = "Codice di invito non valido o già usato"
        return templates.TemplateResponse(request=request, name="signup.html", context=ctx)
    db.commit()

    start_session(request, user)
    # Brand-new account: start the guided tour (zones, artists, concerti, calendario).
    return RedirectResponse(_landing_url(user), status_code=303)


@app.post("/tour/done")
def tour_done(db: Session = Depends(get_db), user: User = Depends(require_user)):
    """The tour was finished or skipped: stop starting it at login. Replaying it
    from Impostazioni keeps the first date. The tour covers every new feature."""
    if user.tour_done_at is None:
        user.tour_done_at = feed.now_utc_naive()
    user.news_seen = len(NEWS)
    db.commit()
    return Response(status_code=204)


@app.post("/news/done")
def news_done(db: Session = Depends(get_db), user: User = Depends(require_user)):
    """The short tour of the new features was finished or skipped."""
    user.news_seen = len(NEWS)
    db.commit()
    return Response(status_code=204)


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@app.post("/logout/all")
def logout_everywhere(
    request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)
):
    """Invalidate every session of this account, this one included."""
    user.session_version += 1
    db.commit()
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


# --- PASSWORD CHANGE AND RESET ---


@app.post("/account/password")
def change_password(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
    current_password: str = Form(...),
    new_password: str = Form(...),
    confirm_password: str = Form(...),
):
    # The current password is required so that a stolen session cannot lock
    # the owner out.
    if not verify_password(current_password, user.hashed_password):
        return RedirectResponse("/settings/password?pw=wrong", status_code=303)
    problem = password_problem(new_password, confirm_password)
    if problem:
        return RedirectResponse(f"/settings/password?pw={problem}", status_code=303)
    user.hashed_password = hash_password(new_password)
    user.session_version += 1
    db.commit()
    # Every other device is logged out; this one moves to the new version.
    start_session(request, user)
    logger.info(f"User '{user.username}' changed their password.")
    return RedirectResponse("/settings/password?pw=ok", status_code=303)


@app.get("/reset", response_class=HTMLResponse)
def reset_page(request: Request, db: Session = Depends(get_db), token: str = ""):
    reset = password_reset.find(db, token)
    return templates.TemplateResponse(
        request=request,
        name="reset.html",
        context={"token": token, "username": reset.user.username if reset else None},
    )


@app.post("/reset")
def reset_password(
    request: Request,
    db: Session = Depends(get_db),
    token: str = Form(...),
    new_password: str = Form(...),
    confirm_password: str = Form(...),
):
    reset = password_reset.find(db, token)
    if reset is None:
        return templates.TemplateResponse(
            request=request, name="reset.html", context={"token": token, "username": None}
        )
    user = reset.user
    problem = password_problem(new_password, confirm_password)
    if problem:
        return templates.TemplateResponse(
            request=request,
            name="reset.html",
            context={"token": token, "username": user.username, "error": PASSWORD_ERRORS[problem]},
        )
    # Consume first, with a guarded DELETE: of two concurrent submits of the
    # same link only one deletes the row, the other rolls back.
    consumed = db.query(PasswordResetToken).filter(PasswordResetToken.id == reset.id).delete()
    if consumed != 1:
        db.rollback()
        return templates.TemplateResponse(
            request=request, name="reset.html", context={"token": token, "username": None}
        )
    user.hashed_password = hash_password(new_password)
    user.session_version += 1
    db.commit()
    start_session(request, user)
    logger.info(f"Password of '{user.username}' reset through a reset link.")
    return RedirectResponse(_landing_url(user), status_code=303)


# --- PAGES ---


@app.get("/", response_class=HTMLResponse)
def index(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    in_zona, altre = feed.feed_split(db, user)
    saved_ids = feed.saved_event_ids(db, user)
    feed.annotate(in_zona, last_seen=user.last_seen_events_at, saved_ids=saved_ids, user=user)
    feed.annotate(altre, last_seen=user.last_seen_events_at, saved_ids=saved_ids, user=user)
    # Mark this visit AFTER computing "new since last visit".
    user.last_seen_events_at = feed.now_utc_naive()
    db.commit()
    return templates.TemplateResponse(
        request=request,
        name="feed.html",
        context={
            "user": user,
            "in_zona": in_zona,
            "altre": altre,
            "has_areas": bool(user.regions or user.provinces),
        },
    )


@app.get("/api/comuni/search")
def api_comuni_search(q: str = "", user: User = Depends(require_user)):
    return JSONResponse({"results": geo.search_comuni(q)})


@app.get("/calendario", response_class=HTMLResponse)
def calendario(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
    error: str = None,
):
    groups = feed.calendar_month_groups(db, user)
    saved_ids = feed.saved_event_ids(db, user)
    for g in groups:
        feed.annotate(g["events"], last_seen=user.last_seen_events_at, saved_ids=saved_ids, user=user)
    return templates.TemplateResponse(
        request=request,
        name="calendario.html",
        context={"user": user, "error": error, "groups": groups},
    )


@app.post("/events/create")
def add_custom_event(
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
    artist_name: str = Form(...),
    date: str = Form(...),
    city: str = Form(...),
    venue: str = Form(None),
    deezer_id: int = Form(None),
    image_url: str = Form(None),
):
    from datetime import date as _date

    artist_name = artist_name.strip()
    city = city.strip()
    try:
        when = _date.fromisoformat(date)
    except ValueError:
        return RedirectResponse("/calendario?error=Data+non+valida", status_code=303)
    if not artist_name or not city:
        return RedirectResponse("/calendario?error=Artista,+data+e+città+sono+obbligatori", status_code=303)

    # Follow the artist as an add from search does. A new one gets its first
    # scan from the scheduler's new lane, so the sources can add other dates.
    artist = follow_artist(db, user, artist_name, deezer_id=deezer_id, image_url=image_url)

    # Reuse an existing event for that (artist, date), else create a custom one.
    event = (
        db.query(Event).filter(Event.artist_id == artist.id, Event.date == when).first()
    )
    if event is None:
        from poghiamo.sources.base import normalize_city, resolve_area

        province, region = resolve_area((city or "").strip() or None, None)
        event = Event(
            artist_id=artist.id,
            date=when,
            city=(city or "").strip() or None,
            city_normalized=normalize_city(city),
            province=province,
            region=region,
            venue=(venue or "").strip() or None,
            title=f"{artist.name} live",
            added_by_user_id=user.id,
        )
        db.add(event)
        db.flush()

    # Save it for the creator (co-followers see the shared event on their own feed).
    if (
        db.query(SavedEvent)
        .filter(SavedEvent.user_id == user.id, SavedEvent.event_id == event.id)
        .first()
        is None
    ):
        db.add(SavedEvent(user_id=user.id, event_id=event.id))
    db.commit()
    return RedirectResponse("/calendario", status_code=303)


@app.post("/events/{event_id}/custom-delete")
def delete_custom_event(
    event_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    event = db.get(Event, event_id)
    # Only a custom event, and only its creator or an admin, may be deleted.
    if event and event.added_by_user_id is not None and (
        user.is_admin or event.added_by_user_id == user.id
    ):
        db.query(SavedEvent).filter(SavedEvent.event_id == event_id).delete()
        db.delete(event)
        db.commit()
    return RedirectResponse("/calendario", status_code=303)


@app.post("/events/{event_id}/save")
def save_event(
    event_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    event = db.get(Event, event_id)
    if event is not None:
        exists = (
            db.query(SavedEvent)
            .filter(SavedEvent.user_id == user.id, SavedEvent.event_id == event_id)
            .first()
        )
        if exists is None:
            db.add(SavedEvent(user_id=user.id, event_id=event_id))
            db.commit()
    return RedirectResponse(request.headers.get("referer") or "/", status_code=303)


@app.post("/events/{event_id}/unsave")
def unsave_event(
    event_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    db.query(SavedEvent).filter(
        SavedEvent.user_id == user.id, SavedEvent.event_id == event_id
    ).delete()
    db.commit()
    return RedirectResponse(request.headers.get("referer") or "/", status_code=303)


@app.get("/privacy", response_class=HTMLResponse)
def privacy(request: Request, user: User = Depends(get_current_user)):
    # Public page: reachable without login, as a privacy notice must be.
    return templates.TemplateResponse(
        request=request, name="privacy.html", context={"user": user}
    )


# --- INSTALLABLE APP (PWA) ---
# Public routes: the login page links them too.

_MANIFEST = {
    "id": "/",
    "name": "poghiamo",
    "short_name": "poghiamo",
    "description": "I concerti dei tuoi artisti, vicino a te.",
    "lang": "it",
    "start_url": "/",
    "scope": "/",
    "display": "standalone",
    "background_color": "#0e0e11",
    "theme_color": "#0e0e11",
    "icons": [
        {"src": "/static/icons/icon-192.png", "sizes": "192x192", "type": "image/png"},
        {"src": "/static/icons/icon-512.png", "sizes": "512x512", "type": "image/png"},
        {
            "src": "/static/icons/icon-maskable-512.png",
            "sizes": "512x512",
            "type": "image/png",
            "purpose": "maskable",
        },
    ],
}


@app.get("/manifest.webmanifest")
def web_manifest():
    return JSONResponse(_MANIFEST, media_type="application/manifest+json")


@app.get("/sw.js")
def service_worker():
    # Served from the root, not /static/, because a service worker only
    # controls the paths under its own URL. no-cache makes the browser check for
    # a new version on every visit, so an updated worker is picked up at once.
    return FileResponse(
        _WEBAPP_DIR / "static" / "sw.js",
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/offline", response_class=HTMLResponse)
def offline_page(request: Request):
    # Saved by the service worker and shown when a page is not available offline.
    return templates.TemplateResponse(request=request, name="offline.html", context={"user": None})


# --- ARTISTS ---


def _trust_offer(db, user) -> dict:
    """What the pages about Spotify need to offer the admin's artists instead."""
    admin = admin_picks.trusted_admin(db, user)
    if admin is None:
        return {}
    return {"trusted_admin": admin, "spotify_pitch": admin_picks.pitch(admin, spotify=True)}


@app.get("/artists", response_class=HTMLResponse)
def artists_page(
    request: Request,
    imported: int | None = None,
    picked: int | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    follows = (
        db.query(Follow)
        .options(joinedload(Follow.artist))
        .join(Artist, Follow.artist_id == Artist.id)
        .filter(Follow.user_id == user.id, Follow.state == "active")
        .order_by(Artist.name_normalized)
        .all()
    )
    # Artists with dates first, then the others, each part in name order.
    upcoming = feed.upcoming_date_counts(db, [f.artist_id for f in follows])
    groups = [
        ("Con date in arrivo", [f for f in follows if f.artist_id in upcoming]),
        ("Senza date in arrivo", [f for f in follows if f.artist_id not in upcoming]),
    ]
    # Identity of already-followed artists, so the add-search can flag them.
    followed = {
        "deezer": [f.artist.deezer_id for f in follows if f.artist.deezer_id is not None],
        "names": [f.artist.name_normalized for f in follows],
    }
    context = {
        "user": user,
        "follows": follows,
        "groups": groups,
        "upcoming": upcoming,
        "followed": followed,
        "spotify_import": spotify_import.current_import(db, user),
        **_trust_offer(db, user),
    }
    # Back from confirming an import: how many were added, and when their dates come.
    if imported is not None:
        context["imported"] = max(imported, 0)
        context["imported_eta"] = _first_scans_eta(db) if imported > 0 else None
    # Back from picking among the admin's artists.
    if picked is not None:
        context["picked"] = max(picked, 0)
    return templates.TemplateResponse(request=request, name="artists.html", context=context)


@app.get("/api/artists/search")
def api_artists_search(
    q: str = "",
    user: User = Depends(require_user),
):
    q = q.strip()
    if len(q) < 2:
        return JSONResponse({"results": []})
    try:
        suggestions = artist_search.search_deezer(q)
    except requests.RequestException as e:
        logger.warning(f"Deezer search failed for '{q}': {e}")
        return JSONResponse({"results": [], "degraded": True})
    # image_url is what the add form stores, image what the page shows.
    results = [{**s.model_dump(), "label": s.name, "image": images.local_url(s.image_url)} for s in suggestions]
    return JSONResponse({"results": results})


@app.get("/api/artists/status")
def api_artists_status(
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    """Statuses of the user's followed artists, polled by the artists page while
    the scheduler's enrichment lane identifies the pending ones."""
    active = (
        db.query(Follow)
        .options(joinedload(Follow.artist))
        .filter(Follow.user_id == user.id, Follow.state == "active")
        .all()
    )
    return JSONResponse(
        {
            "artists": [
                {
                    "id": f.artist.id,
                    "status": f.artist.resolution_status,
                    "country": f.artist.country,
                }
                for f in active
            ]
        }
    )


@app.post("/artists/add")
def add_artist(
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
    name: str = Form(...),
    deezer_id: int = Form(None),
    image_url: str = Form(None),
):
    name = name.strip()
    if not name:
        return RedirectResponse("/artists", status_code=303)
    # Instant add. The web neither scans nor asks MusicBrainz: the scheduler's
    # lanes pick up the new artist within seconds, so all outside traffic
    # leaves one process at its own pace. Following a known artist inherits the
    # shared events already stored.
    artist = follow_artist(db, user, name, deezer_id=deezer_id, image_url=image_url)
    db.commit()
    # The page points at the artist just added (the search box is empty again).
    return RedirectResponse(f"/artists?added={artist.id}", status_code=303)


@app.post("/artists/{artist_id}/unfollow")
def unfollow_artist(
    artist_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    follow = (
        db.query(Follow)
        .filter(Follow.user_id == user.id, Follow.artist_id == artist_id)
        .first()
    )
    if follow and follow.state == "active":
        # Persistent removal: future Spotify syncs must not resurrect this.
        follow.state = "removed"
        follow.removed_at = datetime.now(timezone.utc)
        db.commit()
    return RedirectResponse("/artists", status_code=303)


# --- Import from a Spotify data export (services.spotify_import) ---
# Declared before /artists/{artist_id}, which would otherwise take "import".


def _period_it(month: str) -> str:
    year, number = month.split("-")
    return f"{_IT_MONTHS[int(number) - 1]} {year}"


def _hours_it(hours: float) -> str:
    if hours < 1:
        return "meno di un'ora"
    if hours < 10 and round(hours, 1) != int(hours):
        return f"{hours:.1f}".replace(".", ",") + " ore"
    return "1 ora" if int(hours) == 1 else f"{int(hours)} ore"


templates.env.filters["period_it"] = _period_it
templates.env.filters["hours_it"] = _hours_it

# A first scan, from one new-artist tick to the next: the poll interval plus
# the scan itself (rockol's pacing dominates).
_FIRST_SCAN_SECONDS = NEW_ARTIST_POLL_SECONDS + 5


def _first_scans_eta(db) -> str:
    """When the artists just added will have their dates, as the end of a sentence."""
    queue = pipeline.scan_queue(db, SCAN_INTERVAL_DAYS)
    if queue["imports_wait"]:
        return "arriveranno, ma ora la ricerca va più piano del solito"
    minutes = queue["new"] * _FIRST_SCAN_SECONDS / 60
    if minutes <= 3:
        return "arrivano tra pochi minuti"
    if minutes < 50:
        return f"arrivano entro circa {5 * round(minutes / 5)} minuti"
    if minutes < 90:
        return "arrivano entro circa un'ora"
    return f"arrivano entro circa {round(minutes / 60)} ore"


def _own_import(db, user, import_id: int) -> SpotifyImport | None:
    imp = db.get(SpotifyImport, import_id)
    if imp is None or imp.user_id != user.id:
        return None
    return imp


@app.get("/artists/import", response_class=HTMLResponse)
def import_upload_page(
    request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)
):
    return templates.TemplateResponse(
        request=request,
        name="import_upload.html",
        context={
            "user": user,
            "current": spotify_import.current_import(db, user),
            **_trust_offer(db, user),
        },
    )


@app.post("/api/import")
def api_import_create(
    body: spotify_import.ImportIn, db: Session = Depends(get_db), user: User = Depends(require_user)
):
    try:
        imp = spotify_import.create_import(db, user, body)
    except spotify_import.ImportRunning:
        return JSONResponse({"error": "running"}, status_code=409)
    db.commit()
    return JSONResponse({"id": imp.id, "url": f"/artists/import/{imp.id}"})


@app.get("/api/import/{import_id}/status")
def api_import_status(
    import_id: int, db: Session = Depends(get_db), user: User = Depends(require_user)
):
    imp = _own_import(db, user, import_id)
    if imp is None:
        return JSONResponse({"error": "not_found"}, status_code=404)
    return JSONResponse(
        {"status": imp.status, "progress": imp.progress, "total": spotify_import.candidate_count(db, imp)}
    )


@app.get("/artists/import/{import_id}", response_class=HTMLResponse)
def import_page(
    import_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    imp = _own_import(db, user, import_id)
    if imp is None:
        return RedirectResponse("/artists/import", status_code=303)
    context = {"user": user, "imp": imp, "total": spotify_import.candidate_count(db, imp)}
    if imp.status == "ready":
        context["sections"] = spotify_import.review(db, imp)
    else:
        context["push"] = notifications.configured() and (
            db.query(PushSubscription.id).filter_by(user_id=user.id).first() is not None
        )
    return templates.TemplateResponse(request=request, name="import_review.html", context=context)


@app.post("/artists/import/{import_id}/confirm")
def import_confirm(
    import_id: int,
    c: Annotated[list[int], Form()] = [],
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    imp = _own_import(db, user, import_id)
    if imp is None or imp.status != "ready":
        return RedirectResponse("/artists", status_code=303)
    added = spotify_import.confirm(db, user, imp, set(c))
    db.commit()
    return RedirectResponse(f"/artists?imported={added}", status_code=303)


@app.post("/artists/import/{import_id}/discard")
def import_discard(import_id: int, db: Session = Depends(get_db), user: User = Depends(require_user)):
    # Allowed while the lookup runs too: the import thread drops a deleted import.
    if _own_import(db, user, import_id) is not None:
        spotify_import.delete_import(db, import_id)
        db.commit()
    return RedirectResponse("/artists", status_code=303)


@app.post("/artists/import/{import_id}/retry")
def import_retry(import_id: int, db: Session = Depends(get_db), user: User = Depends(require_user)):
    imp = _own_import(db, user, import_id)
    if imp is not None and imp.status == "failed":
        spotify_import.retry(imp)
        db.commit()
    return RedirectResponse(f"/artists/import/{import_id}", status_code=303)


# --- The admin's artists ("Fidati di <admin>", services.admin_picks) ---
# Also before /artists/{artist_id}.


@app.get("/artists/picks", response_class=HTMLResponse)
def picks_page(
    request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)
):
    admin = admin_picks.trusted_admin(db, user)
    if admin is None:
        return RedirectResponse("/artists", status_code=303)
    # Whoever gets here on their own needs no tour of it.
    if user.tour_done_at is not None and NEWS[user.news_seen:] == ("picks",):
        user.news_seen = len(NEWS)
        db.commit()
    return templates.TemplateResponse(
        request=request,
        name="admin_picks.html",
        context={
            "user": user,
            "admin_name": admin.username,
            "pitch": admin_picks.pitch(admin),
            "sections": admin_picks.review(db, user, admin),
        },
    )


@app.post("/artists/picks")
def picks_confirm(
    a: Annotated[list[int], Form()] = [],
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    admin = admin_picks.trusted_admin(db, user)
    if admin is None:
        return RedirectResponse("/artists", status_code=303)
    added = admin_picks.confirm(db, user, admin, set(a))
    db.commit()
    return RedirectResponse(f"/artists?picked={added}", status_code=303)


@app.get("/img/artist/{picture}.jpg")
def artist_picture(picture: str, user: User = Depends(require_user)):
    path = images.picture_file(picture)
    if path is None:
        return Response(status_code=404, headers={"Cache-Control": "no-store"})
    # The hash names one picture for good, so browsers may keep it.
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=2592000, immutable"})


@app.get("/artists/{artist_id}", response_class=HTMLResponse)
def artist_detail(
    artist_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    artist = db.get(Artist, artist_id)
    if artist is None:
        return RedirectResponse("/artists", status_code=303)
    events = feed.artist_events(db, artist_id)
    feed.annotate(events, last_seen=user.last_seen_events_at, saved_ids=feed.saved_event_ids(db, user), user=user)
    # Concerts in the user's areas go first, in their own highlighted section.
    # With no area set there is nothing to single out.
    in_zona = []
    if user.regions or user.provinces:
        in_zona = [
            e for e in events if geo.area_matches(user.regions, user.provinces, e.region, e.province)
        ]
        events = [e for e in events if e not in in_zona]
    following = (
        db.query(Follow)
        .filter(Follow.user_id == user.id, Follow.artist_id == artist_id, Follow.state == "active")
        .first()
        is not None
    )
    return templates.TemplateResponse(
        request=request,
        name="artist_detail.html",
        context={
            "user": user,
            "artist": artist,
            "in_zona": in_zona,
            "events": events,
            "following": following,
        },
    )


# --- SETTINGS ---


# --- SETTINGS: a short index (/settings) and one page per topic ---

# Error codes carried by redirects into the settings pages, so that no free text
# from the URL is ever shown.
_SETTINGS_ERRORS = {
    "password": "Password errata",
    "last_admin": "Sei l'ultimo admin: promuovi prima qualcun altro",
    "last_admin_other": "Non puoi eliminare l'ultimo admin",
}


def _sources_summary(sources: list[dict], unplaced: int = 0) -> dict:
    """One line for the Stato delle sorgenti row: the worst state wins. Events
    without a zone count as a warning, since nobody with zones set sees them."""
    broken = sum(1 for s in sources if s["state"] == "broken")
    failing = sum(1 for s in sources if s["state"] == "failing")
    if broken:
        return {"state": "broken", "label": f"{broken} guast{'a' if broken == 1 else 'e'}"}
    if failing:
        return {"state": "failing", "label": f"{failing} con errori"}
    if unplaced:
        return {"state": "failing", "label": f"{unplaced} senza zona"}
    return {"state": "ok", "label": "tutto ok"}




def _active_invites_query(db):
    cutoff = datetime.now(timezone.utc) - timedelta(days=7)
    return db.query(InviteToken).filter(~InviteToken.revoked, InviteToken.created_at >= cutoff)


@app.get("/settings", response_class=HTMLResponse)
def settings_page(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
    saved: str = None,
    hint: str = None,
    welcome: str = None,
):
    admin = None
    if user.is_admin:
        admin = {
            "invites": _active_invites_query(db).filter(InviteToken.used_by.is_(None)).count(),
            "users": db.query(User).count(),
            "sources": _sources_summary(source_health(db), len(feed.unplaced_events(db))),
            "home": home_probe.status(db),
        }
    return templates.TemplateResponse(
        request=request,
        name="settings.html",
        context={
            "user": user,
            "admin": admin,
            "devices": db.query(PushSubscription).filter_by(user_id=user.id).count(),
            "saved": saved,
            "hint": hint,
            "welcome": welcome,
            # Flat searchable list for the area picker: regions first, then provinces.
            "areas": (
                [{"type": "region", "value": r, "label": r, "region": r} for r in geo.regions()]
                + [
                    {"type": "province", "value": sigla, "label": f"{name} ({sigla})", "region": region}
                    for region, provs in geo.provinces_by_region().items()
                    for sigla, name in provs
                ]
            ),
        },
    )


# --- PUSH NOTIFICATIONS ---

# The kinds a user can switch on and off, in the order of the settings page.
_NOTIFY_KINDS = {
    "new_in_zone": ("notify_new_in_zone", "Nuovi concerti in zona",
                    "Quando un artista che segui annuncia una data nelle tue zone."),
    "saved_reminder": ("notify_saved_reminder", "Promemoria",
                       "Una settimana prima di un concerto che hai salvato."),
    "saved_stale": ("notify_saved_stale", "Concerto salvato da ricontrollare",
                    "Quando le fonti smettono di elencare un concerto che hai salvato: "
                    "spesso vuol dire annullato o spostato."),
    "ops": ("notify_ops", "Avvisi sul PC di casa",
            "Quando il PC che fa da uscita per rockol va offline o torna."),
}


@app.get("/settings/notifications", response_class=HTMLResponse)
def settings_notifications_page(
    request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)
):
    kinds = [
        {"key": key, "field": field, "label": label, "help": help_text, "on": getattr(user, field)}
        for key, (field, label, help_text) in _NOTIFY_KINDS.items()
        if key != "ops" or user.is_admin
    ]
    devices = (
        db.query(PushSubscription)
        .filter_by(user_id=user.id)
        .order_by(PushSubscription.created_at)
        .all()
    )
    return templates.TemplateResponse(
        request=request,
        name="settings_notifications.html",
        context={
            "user": user,
            "configured": notifications.configured(),
            "vapid_public_key": notifications.VAPID_PUBLIC_KEY,
            "kinds": kinds,
            "devices": devices,
        },
    )


class _PushKeys(BaseModel):
    p256dh: str = Field(max_length=200)
    auth: str = Field(max_length=100)


class _PushSubscriptionIn(BaseModel):
    endpoint: str = Field(max_length=1000, pattern=r"^https://")
    keys: _PushKeys


class _PushEndpointIn(BaseModel):
    endpoint: str = Field(max_length=1000)


@app.post("/notifications/subscribe")
def push_subscribe(
    body: _PushSubscriptionIn,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    sub = db.query(PushSubscription).filter_by(endpoint=body.endpoint).first()
    if sub is None:
        sub = PushSubscription(endpoint=body.endpoint)
        db.add(sub)
    # A device shared by two accounts belongs to whoever subscribed it last.
    sub.user_id = user.id
    sub.p256dh = body.keys.p256dh
    sub.auth = body.keys.auth
    sub.device = notifications.device_label(request.headers.get("user-agent", ""))
    db.commit()
    return Response(status_code=204)


@app.post("/notifications/unsubscribe")
def push_unsubscribe(
    body: _PushEndpointIn, db: Session = Depends(get_db), user: User = Depends(require_user)
):
    db.query(PushSubscription).filter_by(endpoint=body.endpoint, user_id=user.id).delete()
    db.commit()
    return Response(status_code=204)


@app.post("/settings/notifications/prefs")
async def push_prefs(request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    """The toggles: every kind the page shows comes as "1" or "0"."""
    form = await request.form()
    for key, (field, _, _) in _NOTIFY_KINDS.items():
        if key == "ops" and not user.is_admin:
            continue
        if key in form:
            setattr(user, field, form[key] == "1")
    db.commit()
    return Response(status_code=204)


@app.post("/notifications/test")
def push_test(db: Session = Depends(get_db), user: User = Depends(require_user)):
    """Send a test push to every device of the user now, quiet hours or not."""
    if not notifications.configured():
        return JSONResponse({"ok": False, "error": "notifiche non configurate sul server"})
    outcome = notifications.deliver(db, user.id, notifications.test_payload())
    db.commit()
    if outcome is None:
        return JSONResponse({"ok": False, "error": "nessun dispositivo attivo"})
    return JSONResponse({"ok": bool(outcome), "error": None if outcome else "invio non riuscito"})


@app.get("/settings/password", response_class=HTMLResponse)
def settings_password_page(request: Request, user: User = Depends(require_user), pw: str = None):
    return templates.TemplateResponse(
        request=request,
        name="settings_password.html",
        context={
            "user": user,
            "pw_ok": pw == "ok",
            "pw_error": {**PASSWORD_ERRORS, "wrong": "Password attuale errata"}.get(pw),
        },
    )


@app.get("/settings/delete", response_class=HTMLResponse)
def settings_delete_page(request: Request, user: User = Depends(require_user), e: str = None):
    return templates.TemplateResponse(
        request=request,
        name="settings_delete.html",
        context={"user": user, "error": _SETTINGS_ERRORS.get(e)},
    )


@app.get("/settings/admin/invites", response_class=HTMLResponse)
def admin_invites_page(
    request: Request, db: Session = Depends(get_db), user: User = Depends(require_admin)
):
    tokens = _active_invites_query(db).order_by(InviteToken.created_at.desc()).all()
    return templates.TemplateResponse(
        request=request, name="admin_invites.html", context={"user": user, "invite_tokens": tokens}
    )


@app.get("/settings/admin/users", response_class=HTMLResponse)
def admin_users_page(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
    e: str = None,
):
    # A reset link just generated: shown once, then gone.
    reset_link = request.session.pop("reset_link", None)
    # Everyone but the admin themselves (they manage their own account elsewhere).
    others = db.query(User).filter(User.id != user.id).order_by(User.username).all()
    return templates.TemplateResponse(
        request=request,
        name="admin_users.html",
        context={
            "user": user,
            "all_users": others,
            "reset_link": reset_link,
            "error": _SETTINGS_ERRORS.get(e),
        },
    )


@app.get("/settings/admin/sources", response_class=HTMLResponse)
def admin_sources_page(
    request: Request, db: Session = Depends(get_db), user: User = Depends(require_admin)
):
    return templates.TemplateResponse(
        request=request,
        name="admin_sources.html",
        context={
            "user": user,
            "sources": source_health(db),
            "queue": pipeline.scan_queue(db, SCAN_INTERVAL_DAYS),
            "unplaced": feed.unplaced_events(db),
        },
    )


@app.get("/settings/admin/home", response_class=HTMLResponse)
def admin_home_page(
    request: Request, db: Session = Depends(get_db), user: User = Depends(require_admin)
):
    now = feed.now_utc_naive()
    rockol = next((s for s in source_health(db) if s["name"] == "rockol"), None)
    return templates.TemplateResponse(
        request=request,
        name="admin_home.html",
        context={
            "user": user,
            "configured": home_probe.configured(),
            "status": home_probe.status(db, now),
            # Results of "Verifica ora" and "Email di prova", shown once.
            "check": request.session.pop("home_check", None),
            "mail_check": request.session.pop("mail_check", None),
            "uptime_day": home_probe.uptime(db, now - timedelta(days=1)),
            "uptime_week": home_probe.uptime(db, now - timedelta(days=7)),
            "strip": home_probe.hourly_strip(db, now),
            "incidents": home_probe.incidents(db),
            "rockol_notes": rockol["notes"] if rockol else [],
            "mail_enabled": notify.enabled(),
            "mail_to": notify.recipient(),
            "probe_minutes": HOME_PROBE_MINUTES,
            "down_after": home_probe.DOWN_AFTER,
        },
    )


@app.post("/admin/home/probe")
def admin_home_probe(
    request: Request, db: Session = Depends(get_db), user: User = Depends(require_admin)
):
    """Probe the home PC right now. Stored as manual: shown, never alerted on."""
    if home_probe.configured():
        result = home_probe.probe()
        home_probe.record(db, result, manual=True)
        db.commit()
        request.session["home_check"] = {
            "ok": result.ok,
            "step": result.step,
            "latency_ms": result.latency_ms,
            "error": result.error,
        }
    return RedirectResponse("/settings/admin/home", status_code=303)


@app.post("/admin/home/test-email")
def admin_test_email(request: Request, user: User = Depends(require_admin)):
    if not notify.enabled():
        request.session["mail_check"] = {"ok": False, "error": "SMTP non configurato nel .env"}
    else:
        try:
            notify.send(
                "email di prova",
                "Se leggi questa email, gli avvisi sul PC di casa e il resoconto del lunedì arriveranno qui.",
            )
            request.session["mail_check"] = {"ok": True}
        except Exception as exc:
            request.session["mail_check"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300]}
    return RedirectResponse("/settings/admin/home", status_code=303)


@app.post("/settings/regions")
def save_regions(
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
    regions: list[str] = Form(default=[]),
    provinces: list[str] = Form(default=[]),
):
    # Keep only real names/sigle; empty selection means "all of Italy".
    known_provinces = geo.region_of_province()
    user.regions = [r for r in regions if r in geo.regions()]
    user.provinces = [p for p in provinces if p in known_provinces]
    db.commit()
    return RedirectResponse("/settings?saved=1", status_code=303)


# --- ADMIN: INVITE TOKENS ---


@app.post("/admin/tokens/generate")
def generate_token(
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
):
    token = InviteToken(token=generate_invite_token(), created_by=user.id)
    db.add(token)
    db.commit()
    return RedirectResponse("/settings/admin/invites", status_code=303)


@app.post("/admin/tokens/{token_id}/revoke")
def revoke_token(
    token_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
):
    token = db.get(InviteToken, token_id)
    if token and not token.used_by:
        token.revoked = True
        db.commit()
    return RedirectResponse("/settings/admin/invites", status_code=303)


# --- ACCOUNT DELETION (GDPR Art. 17, self-serve) ---


@app.post("/account/delete")
def delete_account(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
    password: str = Form(...),
):
    if not verify_password(password, user.hashed_password):
        return RedirectResponse("/settings/delete?e=password", status_code=303)

    # An invite-only app with zero admins can never mint invites again:
    # refuse to delete the last admin.
    if user.is_admin:
        admin_count = db.query(User).filter(User.is_admin).count()
        if admin_count <= 1:
            return RedirectResponse("/settings/delete?e=last_admin", status_code=303)

    _purge_user(db, user)
    db.commit()

    request.session.clear()
    logger.info(f"Account '{user.username}' deleted at the user's request.")
    return RedirectResponse("/login", status_code=303)


def _purge_user(db, target: User) -> None:
    """Remove a user and everything attached to them, keeping shared data intact:
    their bookmarks and follows go; the custom events they created stay (shared
    with co-followers) but are detached; invite tokens keep their audit trail."""
    db.query(SavedEvent).filter(SavedEvent.user_id == target.id).delete()
    db.query(PushSubscription).filter(PushSubscription.user_id == target.id).delete()
    db.query(Notification).filter(Notification.user_id == target.id).delete()
    db.query(PasswordResetToken).filter(PasswordResetToken.user_id == target.id).delete()
    db.query(PasswordResetToken).filter(PasswordResetToken.created_by == target.id).update(
        {"created_by": None}
    )
    db.query(Follow).filter(Follow.user_id == target.id).delete()
    spotify_import.delete_user_imports(db, target.id)
    # Custom events they created remain visible to co-followers, just orphaned.
    db.query(Event).filter(Event.added_by_user_id == target.id).update(
        {"added_by_user_id": None}
    )
    db.query(InviteToken).filter(
        InviteToken.created_by == target.id, InviteToken.used_by.is_(None)
    ).delete()
    db.query(InviteToken).filter(InviteToken.created_by == target.id).update(
        {"created_by": None}
    )
    db.query(InviteToken).filter(InviteToken.used_by == target.id).update(
        {"used_by": None, "revoked": True}
    )
    db.delete(target)


@app.post("/admin/users/{user_id}/delete")
def admin_delete_user(
    user_id: int,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
    password: str = Form(...),
):
    # Deleting someone else's account is destructive: confirm the admin's password.
    if not verify_password(password, admin.hashed_password):
        return RedirectResponse("/settings/admin/users?e=password", status_code=303)
    target = db.get(User, user_id)
    if target is None or target.id == admin.id:
        # Admins remove their own account from Elimina account, not here.
        return RedirectResponse("/settings/admin/users", status_code=303)
    if target.is_admin and db.query(User).filter(User.is_admin).count() <= 1:
        return RedirectResponse("/settings/admin/users?e=last_admin_other", status_code=303)
    username = target.username
    _purge_user(db, target)
    db.commit()
    logger.info(f"Admin '{admin.username}' deleted account '{username}'.")
    return RedirectResponse("/settings/admin/users", status_code=303)


@app.post("/admin/users/{user_id}/reset-link")
def admin_reset_link(
    request: Request,
    user_id: int,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
    password: str = Form(...),
):
    # A reset link hands over the account: confirm with the admin's password,
    # like deleting a user.
    if not verify_password(password, admin.hashed_password):
        return RedirectResponse("/settings/admin/users?e=password", status_code=303)
    target = db.get(User, user_id)
    if target is None or target.id == admin.id:
        # The admin changes their own password from Password e dispositivi.
        return RedirectResponse("/settings/admin/users", status_code=303)
    token = password_reset.issue(db, target, created_by=admin)
    db.commit()
    # Flashed through the session to survive the redirect. The cookie is signed,
    # not encrypted, but it only travels between the admin's browser and us,
    # and the users page drops it on the next load.
    request.session["reset_link"] = {
        "username": target.username,
        "url": password_reset.reset_url(WEBAPP_URL, token),
    }
    logger.info(f"Admin '{admin.username}' issued a reset link for '{target.username}'.")
    return RedirectResponse("/settings/admin/users", status_code=303)


def main():
    """Entry point for the web application."""
    import os

    import uvicorn

    uvicorn.run(
        "poghiamo.webapp.app:app",
        host=os.getenv("UVICORN_HOST", "127.0.0.1"),
        port=int(os.getenv("UVICORN_PORT", "8000")),
        reload=os.getenv("UVICORN_RELOAD", "true").lower() == "true",
    )


if __name__ == "__main__":
    main()
