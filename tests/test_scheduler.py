"""Scheduler lanes: only the scheduler scans, one artist per tick."""

import datetime as dt
import threading

import pytest
from conftest import make_user

from poghiamo.database.engine import SessionLocal
from poghiamo.database.models import FOLLOW_FROM_IMPORT, Artist, Follow, HomeProbe
from poghiamo.scheduler import runner
from poghiamo.services import home_probe, pipeline
from poghiamo.sources.dice import REFRESH_FIRST
from poghiamo.sources.rockol import RockolAdapter

NOW = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


@pytest.fixture
def scans(monkeypatch):
    """Record which artists get scanned; `results` maps an id to the value the
    fake scan returns (None = failure), default a summary dict."""
    calls, results = [], {}

    def fake_scan(artist_id):
        calls.append(artist_id)
        return results.get(artist_id, {"rockol": {"status": "ok"}})

    monkeypatch.setattr(pipeline, "scan_artist_by_id", fake_scan)
    monkeypatch.setattr(runner, "_new_artist_retry_at", {})
    monkeypatch.setattr(runner, "_last_refresh_at", None)
    monkeypatch.setattr(runner, "_imports_waiting", False)
    return calls, results


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(runner.time, "monotonic", lambda: now[0])
    return now


@pytest.fixture
def home(db, monkeypatch):
    """A configured home proxy; call it with True or False to record a probe."""
    monkeypatch.setattr(home_probe, "ROCKOL_PROXY_URL", "http://127.0.0.1:1")

    def probe(ok):
        db.add(HomeProbe(ran_at=NOW, ok=ok))
        db.commit()

    return probe


def _artist(db, user, name, *, created_days_ago, scanned_days_ago=None, followed=True, source="manual"):
    a = Artist(
        name=name,
        name_normalized=name.lower(),
        created_at=NOW - dt.timedelta(days=created_days_ago),
        last_scanned_at=None if scanned_days_ago is None else NOW - dt.timedelta(days=scanned_days_ago),
    )
    db.add(a)
    db.flush()
    if followed:
        db.add(Follow(user_id=user.id, artist_id=a.id, state="active", source=source))
    db.commit()
    return a


def _scanned(db, artist_id, when=NOW):
    db.get(Artist, artist_id).last_scanned_at = when
    db.commit()


def test_new_lane_scans_one_never_scanned_artist_per_tick(db, scans):
    calls, _ = scans
    user = make_user(db)
    older = _artist(db, user, "Older", created_days_ago=2)
    newer = _artist(db, user, "Newer", created_days_ago=1)
    _artist(db, user, "Scanned", created_days_ago=3, scanned_days_ago=1)
    _artist(db, user, "Unfollowed", created_days_ago=5, followed=False)

    runner.run_new_artist()
    assert calls == [older.id]  # one per tick, longest waiting first

    calls.clear()
    db.get(Artist, older.id).last_scanned_at = NOW
    db.commit()
    runner.run_new_artist()
    assert calls == [newer.id]


def test_new_lane_keeps_a_failing_artist_out_for_a_while(db, scans, monkeypatch):
    calls, results = scans
    user = make_user(db)
    broken = _artist(db, user, "Broken", created_days_ago=2)
    other = _artist(db, user, "Other", created_days_ago=1)
    results[broken.id] = None  # scan_artist_by_id swallowed an internal error

    clock = [1000.0]
    monkeypatch.setattr(runner.time, "monotonic", lambda: clock[0])
    runner.run_new_artist()
    runner.run_new_artist()
    assert calls == [broken.id, other.id]  # not retried in a tight loop

    clock[0] += runner.NEW_ARTIST_RETRY_SECONDS + 1
    calls.clear()
    runner.run_new_artist()
    assert calls == [broken.id]  # retried once the pause is over


def test_new_lane_takes_hand_adds_before_imports(db):
    user = make_user(db)
    friend = make_user(db, username="luca")
    # One import confirmed two days ago: same created_at, ids in score order.
    imported = [_artist(db, user, f"Imported {i}", created_days_ago=2, source=FOLLOW_FROM_IMPORT) for i in range(3)]
    # Imported by one user, added by hand by another: it is a hand add.
    shared = _artist(db, user, "Shared", created_days_ago=3, source=FOLLOW_FROM_IMPORT)
    db.add(Follow(user_id=friend.id, artist_id=shared.id, state="active", source="manual"))
    db.commit()
    added = _artist(db, user, "Added today", created_days_ago=0)

    order = [a.id for a in pipeline.new_artists_to_scan(db, limit=10)]
    assert order == [shared.id, added.id] + [a.id for a in imported]
    held = [a.id for a in pipeline.new_artists_to_scan(db, limit=10, imports=False)]
    assert held == [shared.id, added.id]
    assert pipeline.new_artists_to_scan(db, limit=10, skip_ids={shared.id})[0].id == added.id


def test_new_lane_holds_imports_while_rockol_cannot_use_the_home_pc(db, scans, home, monkeypatch):
    calls, _ = scans
    user = make_user(db)
    imported = _artist(db, user, "Imported", created_days_ago=2, source=FOLLOW_FROM_IMPORT)
    added = _artist(db, user, "Added", created_days_ago=1)

    home(False)  # one failed probe is enough: rockol would fall back to ZenRows
    runner.run_new_artist()
    assert calls == [added.id]  # a hand add keeps the ZenRows fallback
    _scanned(db, added.id)
    runner.run_new_artist()
    assert calls == [added.id]  # the import waits

    home(True)
    blocked = RockolAdapter()
    blocked._home_blocked_until = runner.time.monotonic() + 3600
    monkeypatch.setattr(pipeline, "enabled_adapters", lambda: [blocked])
    runner.run_new_artist()
    assert calls == [added.id]  # online, but rockol refuses the home line

    monkeypatch.setattr(pipeline, "enabled_adapters", lambda: [RockolAdapter()])
    runner.run_new_artist()
    assert calls == [added.id, imported.id]


def test_imports_do_not_wait_without_a_home_proxy(db, scans):
    calls, _ = scans
    user = make_user(db)
    imported = _artist(db, user, "Imported", created_days_ago=2, source=FOLLOW_FROM_IMPORT)
    assert not home_probe.configured()
    runner.run_new_artist()
    assert calls == [imported.id]


def test_new_lane_does_not_stall_behind_many_failing_artists(db, scans, clock):
    """It used to look at 20 candidates only: 20 artists in their retry pause
    left the lane idle although others were waiting."""
    calls, results = scans
    user = make_user(db)
    broken = [_artist(db, user, f"Broken {i}", created_days_ago=30 - i) for i in range(20)]
    fine = _artist(db, user, "Fine", created_days_ago=1)
    for a in broken:
        results[a.id] = None
    for _ in range(21):
        runner.run_new_artist()
    assert calls == [a.id for a in broken] + [fine.id]


def test_refresh_lane_rescans_one_due_artist_oldest_first(db, scans, monkeypatch):
    calls, _ = scans
    monkeypatch.setattr(runner, "SCAN_INTERVAL_DAYS", 7)
    user = make_user(db)
    _artist(db, user, "Fresh", created_days_ago=30, scanned_days_ago=2)
    oldest = _artist(db, user, "Oldest", created_days_ago=30, scanned_days_ago=20)
    _artist(db, user, "Older", created_days_ago=30, scanned_days_ago=9)

    runner.run_refresh()
    assert calls == [oldest.id]


def test_refresh_lane_leaves_never_scanned_artists_to_the_new_lane(db, scans):
    calls, _ = scans
    user = make_user(db)
    _artist(db, user, "New", created_days_ago=1)
    due = _artist(db, user, "Due", created_days_ago=30, scanned_days_ago=10)
    runner.run_refresh()
    assert calls == [due.id]


def test_refresh_lane_catches_up_only_when_late_and_home_is_online(db, scans, clock, home, monkeypatch):
    calls, _ = scans
    monkeypatch.setattr(runner, "SCAN_INTERVAL_DAYS", 7)
    monkeypatch.setattr(runner, "REFRESH_EVERY_MINUTES", 5)
    user = make_user(db)
    matched = _artist(db, user, "Matched on DICE", created_days_ago=30)
    _scanned(db, matched.id, REFRESH_FIRST)
    _artist(db, user, "Overdue", created_days_ago=30, scanned_days_ago=9)

    def ticks(n):
        start = len(calls)
        for _ in range(n):
            runner.run_refresh()
            clock[0] += runner.REFRESH_TICK_SECONDS
        return len(calls) - start

    home(False)
    assert ticks(10) == 2  # late, but catching up would spend ZenRows: the normal pace
    assert calls[0] == matched.id  # the rescan asked by DICE goes first
    home(True)
    assert ticks(10) == 10  # one a minute

    # Due but not late: the normal pace even with the home PC online.
    for a in db.query(Artist):
        _scanned(db, a.id, NOW - dt.timedelta(days=7, minutes=10))
    assert ticks(10) == 2


def test_import_drain_leaves_room_for_refreshes(db, clock, monkeypatch):
    """300 imported artists at once: the new lane drains them one per tick in
    score order, a later hand add jumps the queue, and the refresh lane keeps
    rescanning due artists meanwhile instead of being pulled into the drain."""
    monkeypatch.setattr(runner, "_new_artist_retry_at", {})
    monkeypatch.setattr(runner, "_last_refresh_at", None)
    monkeypatch.setattr(runner, "SCAN_INTERVAL_DAYS", 7)
    monkeypatch.setattr(runner, "REFRESH_EVERY_MINUTES", 5)
    scanned = []

    def fake_scan(artist_id):
        scanned.append(artist_id)
        session = SessionLocal()
        session.get(Artist, artist_id).last_scanned_at = NOW
        session.commit()
        session.close()
        return {"rockol": {"status": "ok"}}

    monkeypatch.setattr(pipeline, "scan_artist_by_id", fake_scan)
    user = make_user(db)
    friend = make_user(db, username="luca")
    due = [_artist(db, friend, f"Due {i}", created_days_ago=60, scanned_days_ago=8) for i in range(3)]
    imported = [_artist(db, user, f"Imported {i}", created_days_ago=1, source=FOLLOW_FROM_IMPORT) for i in range(300)]

    order, refreshed = [], []
    for tick in range(320):  # the new lane every 10 s, the refresh lane every minute
        if tick == 50:
            added = _artist(db, friend, "Added by hand", created_days_ago=0)
        before = len(scanned)
        runner.run_new_artist()
        order += scanned[before:]
        if tick % 6 == 0:
            before = len(scanned)
            runner.run_refresh()
            refreshed += [(tick, i) for i in scanned[before:]]
        clock[0] += 10

    assert order[50] == added.id
    assert [i for i in order if i != added.id] == [a.id for a in imported]
    # All three at the normal pace, five minutes apart, while the drain goes on.
    assert sorted(i for _, i in refreshed) == [a.id for a in due]
    assert [tick for tick, _ in refreshed] == [0, 30, 60]


def test_refresh_lane_idles_when_nothing_is_due(db, scans):
    calls, _ = scans
    user = make_user(db)
    _artist(db, user, "Fresh", created_days_ago=30, scanned_days_ago=1)
    runner.run_refresh()
    assert calls == []


def test_a_failing_job_does_not_stop_the_loop(caplog):
    def boom():
        raise RuntimeError("db is locked")

    runner._guarded(boom)  # must not raise
    assert "boom failed" in caplog.text


def test_enrichment_thread_survives_an_error(monkeypatch):
    stop, calls = threading.Event(), []

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("database is locked")
        stop.set()

    monkeypatch.setattr(runner, "run_enrichment", flaky)
    monkeypatch.setattr(runner, "ENRICH_POLL_SECONDS", 0.01)
    runner._enrichment_loop(stop)
    assert len(calls) == 2
