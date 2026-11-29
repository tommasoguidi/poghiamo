"""Home PC liveness: the probe, down/up episodes, ops email, weekly report, admin page."""

import datetime as dt
import socket
import threading
import time
from contextlib import contextmanager

import pytest
from conftest import login, make_user

from poghiamo.database.models import HomeProbe, OpsEvent
from poghiamo.scheduler import runner
from poghiamo.services import home_probe, notify, ops_report
from poghiamo.services.home_probe import ProbeResult

T0 = dt.datetime(2026, 11, 20, 10, 0)
OK = ProbeResult(True, None, 150, None)
FAIL = ProbeResult(False, "tunnel", None, "nessuna risposta entro 8 s")


@contextmanager
def fake_proxy(reply):
    """A one-shot proxy on localhost: answers `reply` to the CONNECT, or nothing."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def serve():
        conn, _ = srv.accept()
        conn.recv(1024)
        if reply is not None:
            conn.sendall(reply)
        else:
            time.sleep(1.5)
        conn.close()

    threading.Thread(target=serve, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        srv.close()


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(home_probe, "ROCKOL_PROXY_URL", "http://127.0.0.1:1")


@pytest.fixture
def mail(monkeypatch):
    """SMTP on, with a fake send that records what would go out."""
    sent = []
    monkeypatch.setattr(notify, "SMTP_USER", "owner@example.com")
    monkeypatch.setattr(notify, "SMTP_PASSWORD", "app-password")
    monkeypatch.setattr(notify, "send", lambda subject, body: sent.append(subject))
    return sent


def _run(db, results, start=T0, every=dt.timedelta(minutes=5)):
    for i, r in enumerate(results):
        home_probe.record(db, r, now=start + i * every)
    db.commit()


def _kinds(db):
    return [e.kind for e in db.query(OpsEvent).order_by(OpsEvent.id)]


# --- the probe itself ---


def test_probe_ok_through_the_proxy():
    with fake_proxy(b"HTTP/1.1 200 Connection established\r\nProxy-agent: tinyproxy\r\n\r\n") as url:
        r = home_probe.probe(url, timeout=2)
    assert r.ok and r.step is None and r.latency_ms is not None


def test_probe_proxy_cannot_reach_rockol():
    with fake_proxy(b"HTTP/1.1 502 Bad Gateway\r\n\r\n") as url:
        r = home_probe.probe(url, timeout=2)
    assert (r.ok, r.step, r.error) == (False, "uscita", "HTTP/1.1 502 Bad Gateway")


def test_probe_proxy_silent():
    with fake_proxy(None) as url:
        r = home_probe.probe(url, timeout=0.5)
    assert (r.ok, r.step) == (False, "uscita")
    assert "nessuna risposta" in r.error


def test_probe_nothing_listening():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    r = home_probe.probe(f"http://127.0.0.1:{port}", timeout=1)
    # Refused: something answered, so the PC is on and only the proxy is down.
    assert (r.ok, r.step, r.error) == (False, "proxy", "connessione rifiutata")


# --- episodes and alerts ---


def test_one_failure_is_a_blip(db):
    _run(db, [OK, FAIL, OK])
    assert _kinds(db) == []


def test_down_then_up(db):
    _run(db, [OK, FAIL, FAIL, FAIL, OK])
    assert _kinds(db) == ["home_down", "home_up"]
    down, up = db.query(OpsEvent).order_by(OpsEvent.id).all()
    assert down.episode_start == up.episode_start == T0 + dt.timedelta(minutes=5)
    assert "offline per 15 min" in up.subject


def test_reminder_every_24_hours_while_down(db):
    hour = dt.timedelta(hours=1)
    _run(db, [OK] + [FAIL] * 50, every=hour)  # about two days offline
    assert _kinds(db) == ["home_down", "home_still_down", "home_still_down"]


def test_manual_probes_never_alert(db):
    for i in range(3):
        home_probe.record(db, FAIL, manual=True, now=T0 + dt.timedelta(minutes=i))
    db.commit()
    assert _kinds(db) == []


def test_status_states(db, configured):
    now = T0 + dt.timedelta(minutes=30)
    assert home_probe.status(db, now)["state"] == "never"
    _run(db, [OK], start=now)
    assert home_probe.status(db, now)["state"] == "ok"
    _run(db, [FAIL], start=now + dt.timedelta(minutes=5))
    assert home_probe.status(db, now + dt.timedelta(minutes=5))["state"] == "failing"
    _run(db, [FAIL], start=now + dt.timedelta(minutes=10))
    down = home_probe.status(db, now + dt.timedelta(minutes=12))
    assert down["state"] == "down" and down["label"] == "offline da 7 min"
    assert home_probe.status(db, now + dt.timedelta(hours=2))["state"] == "stale"


def test_status_off_without_a_proxy(db):
    assert home_probe.status(db)["state"] == "off"


def test_uptime_strip_and_incidents(db):
    now = T0 + dt.timedelta(hours=3)
    _run(db, [OK, OK, FAIL, FAIL, OK, OK], start=T0, every=dt.timedelta(minutes=30))
    assert home_probe.uptime(db, T0) == pytest.approx(4 / 6)
    strip = home_probe.hourly_strip(db, now, hours=4)
    assert [c["state"] for c in strip] == ["ok", "down", "ok", "none"]
    (incident,) = home_probe.incidents(db)
    assert incident["start"] == T0 + dt.timedelta(hours=1) and incident["lasted"] == "1 h"


def test_duration_it():
    assert home_probe.duration_it(dt.timedelta(seconds=20)) == "meno di un minuto"
    assert home_probe.duration_it(dt.timedelta(minutes=75)) == "1 h 15 min"
    assert home_probe.duration_it(dt.timedelta(days=2, hours=3)) == "2 giorni 3 h"
    assert home_probe.duration_it(dt.timedelta(days=1)) == "1 giorno"


def test_prune_keeps_30_days(db):
    now = T0 + dt.timedelta(days=40)
    _run(db, [OK], start=T0)
    _run(db, [OK], start=now)
    assert home_probe.prune(db, now) == 1


# --- email ---


def test_send_pending_sends_once(db, mail):
    _run(db, [OK, FAIL, FAIL])
    assert notify.send_pending(db, now=T0 + dt.timedelta(minutes=10)) == 1
    assert notify.send_pending(db, now=T0 + dt.timedelta(minutes=15)) == 0
    assert mail == ["PC di casa offline"]


def test_failed_send_is_retried(db, mail, monkeypatch):
    _run(db, [OK, FAIL, FAIL])

    def broken(subject, body):
        raise OSError("connection reset")

    monkeypatch.setattr(notify, "send", broken)
    assert notify.send_pending(db, now=T0 + dt.timedelta(minutes=10)) == 0
    assert "connection reset" in db.query(OpsEvent).one().error
    monkeypatch.setattr(notify, "send", lambda subject, body: mail.append(subject))
    assert notify.send_pending(db, now=T0 + dt.timedelta(minutes=15)) == 1


def test_old_unsent_alerts_are_not_sent(db, mail):
    _run(db, [OK, FAIL, FAIL])
    assert notify.send_pending(db, now=T0 + dt.timedelta(days=3)) == 0


def test_no_smtp_no_email(db):
    _run(db, [OK, FAIL, FAIL])
    assert notify.send_pending(db) == 0
    assert db.query(OpsEvent).one().sent_at is None  # still listed on the admin page


def test_weekly_report(db, configured):
    now = T0 + dt.timedelta(days=1)
    _run(db, [OK, FAIL, FAIL, OK], start=T0)
    subject, body = ops_report.build(db, now)
    assert subject.startswith("resoconto settimanale")
    assert "Interruzioni:" in body and "SORGENTI" in body and "Utenti registrati: 0." in body
    assert "se un lunedì non arriva" in body
    ops_report.queue(db, now)
    db.commit()
    assert "weekly_report" in _kinds(db)


def test_scheduler_probe_records_and_mails(db, configured, mail, monkeypatch):
    monkeypatch.setattr(home_probe, "probe", lambda: FAIL)
    runner.run_home_probe()
    runner.run_home_probe()
    db.expire_all()
    assert db.query(HomeProbe).count() == 2
    assert mail == ["PC di casa offline"]


# --- admin page ---


def test_admin_home_page(client, db, configured, monkeypatch):
    make_user(db, username="admin", password="testpass123", is_admin=True)
    login(client, "admin", "testpass123")
    assert "PC di casa" in client.get("/settings").text
    page = client.get("/settings/admin/home").text
    assert "Mai controllata" in page and "Verifica ora" in page and "Non configurati" in page

    monkeypatch.setattr(home_probe, "probe", lambda: FAIL)
    resp = client.post("/admin/home/probe", follow_redirects=False)
    assert resp.headers["location"] == "/settings/admin/home"
    page = client.get("/settings/admin/home").text
    assert "Non risponde adesso" in page and "PC è spento" in page
    probe = db.query(HomeProbe).one()
    assert probe.manual


def test_admin_test_email(client, db, configured, mail):
    make_user(db, username="admin", password="testpass123", is_admin=True)
    login(client, "admin", "testpass123")
    assert "owner@example.com" in client.get("/settings/admin/home").text
    client.post("/admin/home/test-email", follow_redirects=False)
    assert "Email di prova inviata" in client.get("/settings/admin/home").text
    assert mail == ["email di prova"]


def test_admin_home_is_admin_only(client, db):
    make_user(db, username="bob", password="testpass123")
    login(client, "bob", "testpass123")
    assert client.get("/settings/admin/home").status_code == 403
    assert client.post("/admin/home/probe").status_code == 403
    assert client.post("/admin/home/test-email").status_code == 403
