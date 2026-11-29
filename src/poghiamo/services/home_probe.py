"""Liveness of the home PC that fetches rockol, seen from the VPS.

The probe opens a TCP connection to the home proxy over the WireGuard tunnel and
asks it to CONNECT to rockol on port 443. "200 Connection established" proves at
once that the PC is on, the tunnel is up, tinyproxy runs, the home line works and
rockol is reachable, without sending rockol a request: the connection is closed
before TLS starts. When the PC is off nothing answers on the tunnel and the
connect times out.

A down episode starts with DOWN_AFTER scheduled probes failed in a row (a single
failure is often a blip) and ends at the next success. Each transition becomes an
OpsEvent, which services.notify turns into an email.
"""

from __future__ import annotations

import datetime as dt
import socket
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

from sqlalchemy.orm import Session

from poghiamo.config import HOME_PROBE_MINUTES, ROCKOL_PROXY_URL
from poghiamo.database.models import HomeProbe, OpsEvent
from poghiamo.services.feed import now_utc_naive

CONNECT_TARGET = "www.rockol.it:443"
TIMEOUT_SECONDS = 8
DOWN_AFTER = 2
REMIND_EVERY = dt.timedelta(hours=24)
KEEP_DAYS = 30


@dataclass
class ProbeResult:
    ok: bool
    step: str | None = None  # the step that failed: "tunnel", "proxy" or "uscita"
    latency_ms: int | None = None
    error: str | None = None


def configured() -> bool:
    return bool(ROCKOL_PROXY_URL)


def _describe(exc: OSError) -> str:
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return f"nessuna risposta entro {TIMEOUT_SECONDS} s"
    if isinstance(exc, ConnectionRefusedError):
        return "connessione rifiutata"
    return str(exc) or type(exc).__name__


def probe(proxy_url: str | None = None, timeout: float = TIMEOUT_SECONDS) -> ProbeResult:
    parts = urlsplit(proxy_url or ROCKOL_PROXY_URL)
    start = time.monotonic()
    try:
        sock = socket.create_connection((parts.hostname, parts.port or 8888), timeout=timeout)
    except OSError as exc:
        # A refusal comes from the PC itself, so the PC is on and only the proxy is
        # down; anything else (a timeout above all) means the PC or the tunnel.
        step = "proxy" if isinstance(exc, ConnectionRefusedError) else "tunnel"
        return ProbeResult(False, step, None, _describe(exc))
    head = b""
    try:
        sock.settimeout(timeout)
        sock.sendall(f"CONNECT {CONNECT_TARGET} HTTP/1.1\r\nHost: {CONNECT_TARGET}\r\n\r\n".encode())
        while b"\r\n" not in head and len(head) < 1024:
            chunk = sock.recv(256)
            if not chunk:
                break
            head += chunk
    except OSError as exc:
        return ProbeResult(False, "uscita", None, _describe(exc))
    finally:
        sock.close()
    ms = round((time.monotonic() - start) * 1000)
    status = head.split(b"\r\n", 1)[0].decode("latin-1").strip()
    if status.split(" ")[1:2] == ["200"]:
        return ProbeResult(True, None, ms, None)
    # tinyproxy answers 5xx itself when it cannot reach rockol from home.
    return ProbeResult(False, "uscita", ms, status or "il proxy ha chiuso senza rispondere")


def record(db: Session, result: ProbeResult, *, manual: bool = False, now: dt.datetime | None = None) -> HomeProbe:
    """Store a probe and, for scheduled ones, open or close a down episode.
    The caller commits."""
    row = HomeProbe(
        ran_at=now or now_utc_naive(),
        ok=result.ok,
        step=result.step,
        latency_ms=result.latency_ms,
        error=result.error,
        manual=manual,
    )
    db.add(row)
    db.flush()
    if not manual:
        _evaluate(db, row)
    return row


def _failures_before(db: Session, row: HomeProbe) -> list[HomeProbe]:
    """Scheduled failures since the last scheduled success before `row`, oldest first."""
    scheduled = db.query(HomeProbe).filter(~HomeProbe.manual, HomeProbe.id < row.id)
    last_ok = scheduled.filter(HomeProbe.ok).order_by(HomeProbe.id.desc()).first()
    failures = scheduled.filter(~HomeProbe.ok)
    if last_ok is not None:
        failures = failures.filter(HomeProbe.id > last_ok.id)
    return failures.order_by(HomeProbe.id).all()


def _evaluate(db: Session, row: HomeProbe) -> None:
    before = _failures_before(db, row)
    if row.ok:
        if len(before) >= DOWN_AFTER:
            start = before[0].ran_at
            lasted = duration_it(row.ran_at - start)
            _event(
                db, "home_up", row.ran_at, start,
                f"PC di casa di nuovo online (offline per {lasted})",
                f"Il PC di casa risponde di nuovo dalle {local_time(row.ran_at)}.\n"
                f"Era offline dalle {local_time(start)}, per {lasted}.\n"
                "rockol torna a passare da casa.",
            )
        return
    streak = before + [row]
    start = streak[0].ran_at
    if len(streak) == DOWN_AFTER:
        _event(
            db, "home_down", row.ran_at, start,
            "PC di casa offline",
            f"Il PC di casa non risponde dalle {local_time(start)} "
            f"({DOWN_AFTER} sonde fallite di fila).\n"
            f"Passo fallito: {row.step}. {row.error or ''}\n\n"
            "Finché non torna, rockol passa da ZenRows e consuma il suo budget mensile.\n"
            "Se è andata via la corrente, il PC va riacceso a mano.",
        )
    elif len(streak) > DOWN_AFTER:
        last = (
            db.query(OpsEvent)
            .filter(OpsEvent.kind.in_(("home_down", "home_still_down")), OpsEvent.episode_start == start)
            .order_by(OpsEvent.created_at.desc())
            .first()
        )
        if last is not None and row.ran_at - last.created_at >= REMIND_EVERY:
            lasted = duration_it(row.ran_at - start)
            _event(
                db, "home_still_down", row.ran_at, start,
                f"PC di casa ancora offline (da {lasted})",
                f"Il PC di casa non risponde ancora: offline dalle {local_time(start)}, da {lasted}.\n"
                "rockol continua a passare da ZenRows.",
            )


def _event(db, kind, created_at, episode_start, subject, body) -> None:
    db.add(OpsEvent(kind=kind, created_at=created_at, episode_start=episode_start, subject=subject, body=body))


def prune(db: Session, now: dt.datetime | None = None) -> int:
    """Drop probes older than KEEP_DAYS; the caller commits. OpsEvents stay."""
    cutoff = (now or now_utc_naive()) - dt.timedelta(days=KEEP_DAYS)
    return db.query(HomeProbe).filter(HomeProbe.ran_at < cutoff).delete(synchronize_session=False)


# --- views for the admin page and the weekly report ---


def status(db: Session, now: dt.datetime | None = None) -> dict:
    """Current state: off (no proxy configured), never, stale (the scheduler has
    stopped probing), down, failing (one failed probe, not yet an episode), ok."""
    now = now or now_utc_naive()
    if not configured():
        return {"state": "off", "label": "non configurata"}
    last = db.query(HomeProbe).filter(~HomeProbe.manual).order_by(HomeProbe.id.desc()).first()
    if last is None:
        return {"state": "never", "label": "mai controllata"}
    if now - last.ran_at > dt.timedelta(minutes=HOME_PROBE_MINUTES * 4):
        return {"state": "stale", "label": f"nessuna sonda da {duration_it(now - last.ran_at)}", "last": last}
    if last.ok:
        return {"state": "ok", "label": "online", "last": last}
    streak = _failures_before(db, last) + [last]
    if len(streak) >= DOWN_AFTER:
        return {"state": "down", "label": f"offline da {duration_it(now - streak[0].ran_at)}", "last": last}
    return {"state": "failing", "label": "una sonda fallita", "last": last}


def uptime(db: Session, since: dt.datetime) -> float | None:
    rows = db.query(HomeProbe.ok).filter(~HomeProbe.manual, HomeProbe.ran_at >= since).all()
    if not rows:
        return None
    return sum(1 for (ok,) in rows if ok) / len(rows)


def hourly_strip(db: Session, now: dt.datetime | None = None, hours: int = 24) -> list[dict]:
    """One cell per hour, oldest first: ok (all probes fine), partial, down, none."""
    now = now or now_utc_naive()
    start = now.replace(minute=0, second=0, microsecond=0) - dt.timedelta(hours=hours - 1)
    rows = (
        db.query(HomeProbe.ran_at, HomeProbe.ok)
        .filter(~HomeProbe.manual, HomeProbe.ran_at >= start)
        .all()
    )
    buckets: dict[int, list[bool]] = {}
    for ran_at, ok in rows:
        buckets.setdefault(int((ran_at - start).total_seconds() // 3600), []).append(ok)
    cells = []
    for i in range(hours):
        oks = buckets.get(i, [])
        state = "none" if not oks else "ok" if all(oks) else "down" if not any(oks) else "partial"
        cells.append({"state": state, "hour": local_time(start + dt.timedelta(hours=i), "%H")})
    return cells


def incidents(db: Session, since: dt.datetime | None = None, limit: int = 10) -> list[dict]:
    """Down episodes, newest first: start, end (None if still offline), duration."""
    downs = db.query(OpsEvent).filter(OpsEvent.kind == "home_down")
    if since is not None:
        downs = downs.filter(OpsEvent.episode_start >= since)
    out = []
    for down in downs.order_by(OpsEvent.episode_start.desc()).limit(limit):
        up = (
            db.query(OpsEvent)
            .filter(OpsEvent.kind == "home_up", OpsEvent.episode_start == down.episode_start)
            .first()
        )
        end = up.created_at if up else None
        out.append({
            "start": down.episode_start,
            "end": end,
            "lasted": duration_it((end or now_utc_naive()) - down.episode_start),
        })
    return out


def duration_it(delta: dt.timedelta) -> str:
    minutes = int(delta.total_seconds() // 60)
    if minutes < 1:
        return "meno di un minuto"
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} h {minutes} min" if minutes else f"{hours} h"
    days, hours = divmod(hours, 24)
    unit = "giorno" if days == 1 else "giorni"
    return f"{days} {unit} {hours} h" if hours else f"{days} {unit}"


def local_time(naive_utc: dt.datetime, fmt: str = "%H:%M del %d/%m") -> str:
    """Naive-UTC timestamp shown in the server's local time (TZ=Europe/Rome)."""
    return naive_utc.replace(tzinfo=dt.timezone.utc).astimezone().strftime(fmt)
