# database/engine.py
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker, declarative_base
from sqlalchemy.pool import StaticPool

from poghiamo.config import DATABASE_URL

# SQLite needs check_same_thread=False when sessions cross threads (uvicorn workers,
# scheduler thread pool). A pure in-memory URL ("sqlite://", used by tests) additionally
# needs StaticPool so every session shares the single connection that holds the data.
connect_args = {}
engine_kwargs = {}
if "sqlite" in DATABASE_URL:
    connect_args["check_same_thread"] = False
    if DATABASE_URL in ("sqlite://", "sqlite:///:memory:"):
        engine_kwargs["poolclass"] = StaticPool

engine = create_engine(DATABASE_URL, connect_args=connect_args, echo=False, **engine_kwargs)

# WAL journal mode: needed because web and scheduler containers share one SQLite file.
if "sqlite" in DATABASE_URL:
    @event.listens_for(engine, "connect")
    def _set_sqlite_wal(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()


def init_db():
    """Create tables, apply migrations, seed the admin. Called at webapp import."""
    import poghiamo.database.models  # noqa: F401  (register models with Base.metadata)

    Base.metadata.create_all(bind=engine)
    _run_migrations()
    seed_admin()


def _run_migrations():
    """Hand-rolled idempotent migrations, lesgoski-style: inspect the schema and
    ALTER/CREATE what is missing. Add numbered blocks here as the schema evolves."""
    from sqlalchemy import inspect, text

    inspector = inspect(engine)

    # Migration 1 (phase 2): area preferences on users (regions + provinces).
    if "users" in inspector.get_table_names():
        columns = [c["name"] for c in inspector.get_columns("users")]
        if "regions" not in columns:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE users ADD COLUMN regions VARCHAR"))
        if "provinces" not in columns:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE users ADD COLUMN provinces VARCHAR"))

    # Migration 2 (phase 3): last_scanned_at on artists (events/event_sources/
    # scan_logs tables are created by create_all).
    if "artists" in inspector.get_table_names():
        columns = [c["name"] for c in inspector.get_columns("artists")]
        if "last_scanned_at" not in columns:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE artists ADD COLUMN last_scanned_at DATETIME"))

    # Migration 3 (phase 4.5): province_raw on events, to keep unmatched area text.
    if "events" in inspector.get_table_names():
        columns = [c["name"] for c in inspector.get_columns("events")]
        if "province_raw" not in columns:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE events ADD COLUMN province_raw VARCHAR"))
        # Migration 4 (phase 4.5): custom (user-added) events.
        if "added_by_user_id" not in columns:
            with engine.begin() as conn:
                conn.execute(
                    text("ALTER TABLE events ADD COLUMN added_by_user_id INTEGER REFERENCES users(id)")
                )

    # Migration 5 (home fetcher): transport on scan_logs. Every rockol fetch
    # logged before this column existed went through ZenRows, so backfill them:
    # the monthly budget counts rows by transport.
    if "scan_logs" in inspector.get_table_names():
        columns = [c["name"] for c in inspector.get_columns("scan_logs")]
        if "via" not in columns:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE scan_logs ADD COLUMN via VARCHAR"))
                conn.execute(
                    text(
                        "UPDATE scan_logs SET via = 'zenrows' WHERE source = 'rockol' "
                        "AND status IN ('ok', 'error', 'timeout')"
                    )
                )

    # Migration 6 (guided tour): remember who has seen it. Before this column the
    # tour started for accounts with no zones and no follows, so anyone already
    # set up counts as done and only untouched accounts still get it.
    if "users" in inspector.get_table_names():
        columns = [c["name"] for c in inspector.get_columns("users")]
        if "tour_done_at" not in columns:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE users ADD COLUMN tour_done_at DATETIME"))
                conn.execute(
                    text(
                        "UPDATE users SET tour_done_at = CURRENT_TIMESTAMP "
                        "WHERE regions IS NOT NULL OR provinces IS NOT NULL OR EXISTS ("
                        "SELECT 1 FROM follows WHERE follows.user_id = users.id "
                        "AND follows.state = 'active')"
                    )
                )

    # Migration 7 (password change and reset): session versioning. Existing rows
    # and existing cookies (which carry no version) both count as 0, so the
    # deploy logs nobody out. The reset-token table comes from create_all.
    if "users" in inspector.get_table_names():
        columns = [c["name"] for c in inspector.get_columns("users")]
        if "session_version" not in columns:
            with engine.begin() as conn:
                conn.execute(
                    text("ALTER TABLE users ADD COLUMN session_version INTEGER NOT NULL DEFAULT 0")
                )

    # Migration 8 (push notifications): per-user preferences, all on by default
    # (nothing is sent until a device subscribes), and the quiet flag on events.
    # Every event stored before this is quiet: none of them is news any more.
    if "users" in inspector.get_table_names():
        columns = [c["name"] for c in inspector.get_columns("users")]
        for column in ("notify_new_in_zone", "notify_saved_reminder", "notify_saved_stale", "notify_ops"):
            if column not in columns:
                with engine.begin() as conn:
                    conn.execute(text(f"ALTER TABLE users ADD COLUMN {column} BOOLEAN NOT NULL DEFAULT 1"))
    if "events" in inspector.get_table_names():
        columns = [c["name"] for c in inspector.get_columns("events")]
        if "quiet" not in columns:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE events ADD COLUMN quiet BOOLEAN NOT NULL DEFAULT 0"))
                conn.execute(text("UPDATE events SET quiet = 1"))

    # Migration 9 (Spotify panel in Artisti): the last confirmed import. Those
    # confirmed before this left only their follows, so the date comes from the
    # newest of them and the month of listening stays unknown.
    if "users" in inspector.get_table_names():
        columns = [c["name"] for c in inspector.get_columns("users")]
        if "spotify_imported_at" not in columns:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE users ADD COLUMN spotify_imported_at DATETIME"))
                conn.execute(text("ALTER TABLE users ADD COLUMN spotify_listened_to VARCHAR"))
                conn.execute(
                    text(
                        "UPDATE users SET spotify_imported_at = (SELECT MAX(created_at) FROM follows "
                        "WHERE follows.user_id = users.id AND follows.source = 'import')"
                    )
                )

    # Migration 10 (short tours of new features): none seen yet, except the
    # Spotify import by those who have already used it.
    if "users" in inspector.get_table_names():
        columns = [c["name"] for c in inspector.get_columns("users")]
        if "news_seen" not in columns:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE users ADD COLUMN news_seen INTEGER NOT NULL DEFAULT 0"))
                conn.execute(text("UPDATE users SET news_seen = 1 WHERE spotify_imported_at IS NOT NULL"))


def seed_admin():
    """Bootstrap the admin account from ADMIN_USERNAME / ADMIN_PASSWORD.

    Unlike lesgoski, the password is applied only at CREATION: re-applying it on
    every boot would silently revert in-app password changes. A forgotten admin
    password is recovered with `poghiamo-admin reset-link` on the server.
    """
    import logging

    from poghiamo.config import ADMIN_PASSWORD, ADMIN_USERNAME
    from poghiamo.database.models import User
    from poghiamo.webapp.auth import hash_password

    logger = logging.getLogger(__name__)
    if not ADMIN_USERNAME or not ADMIN_PASSWORD:
        return

    db = SessionLocal()
    try:
        admin = db.query(User).filter(User.username == ADMIN_USERNAME).first()
        if admin is None:
            admin = User(
                username=ADMIN_USERNAME,
                hashed_password=hash_password(ADMIN_PASSWORD),
                is_admin=True,
            )
            db.add(admin)
            logger.info(f"Admin user '{ADMIN_USERNAME}' created.")
        elif not admin.is_admin:
            admin.is_admin = True
            logger.info(f"User '{ADMIN_USERNAME}' promoted to admin.")
        db.commit()
    except Exception as e:
        db.rollback()
        logger.error(f"Admin seeding failed: {e}", exc_info=True)
    finally:
        db.close()


def get_db():
    """Yield a session and always close it (FastAPI dependency)."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
