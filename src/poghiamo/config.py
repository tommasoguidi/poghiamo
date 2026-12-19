"""Centralized configuration — all environment variables in one place."""

import os

from dotenv import load_dotenv

load_dotenv()

# Database
DATABASE_URL: str = os.getenv("DATABASE_URL", "sqlite:///./poghiamo.db")

# Webapp
WEBAPP_URL: str = os.getenv("WEBAPP_URL", "http://localhost:8000")

# Auth
SECRET_KEY: str = os.getenv("SECRET_KEY", "CHANGE-ME-IN-PRODUCTION")
# Secure cookie: disable only for local development over plain http.
SESSION_HTTPS_ONLY: bool = os.getenv("SESSION_HTTPS_ONLY", "true").lower() == "true"

# Admin seeding (optional — set to bootstrap an admin account on startup)
ADMIN_USERNAME: str = os.getenv("ADMIN_USERNAME", "")
ADMIN_PASSWORD: str = os.getenv("ADMIN_PASSWORD", "")

# Backups
BACKUP_DIR: str = os.getenv("BACKUP_DIR", "./backups")
# Artist pictures fetched from Deezer and served from our address (services.images).
IMAGE_CACHE_DIR: str = os.getenv("IMAGE_CACHE_DIR", "./image-cache")
BACKUP_KEEP: int = int(os.getenv("BACKUP_KEEP", 14))

# Events pipeline
SCAN_INTERVAL_DAYS: int = int(os.getenv("SCAN_INTERVAL_DAYS", 7))
# Per-source global timeout (seconds) inside a single artist scan.
SOURCE_TIMEOUT_SECONDS: int = int(os.getenv("SOURCE_TIMEOUT_SECONDS", 25))
# Only the scheduler talks to the event sources, one artist at a time, in two
# lanes. New lane: an artist that was never scanned (just added) is picked up
# within this many seconds. Refresh lane: one artist whose SCAN_INTERVAL_DAYS
# ran out is rescanned every this many minutes, so artists added together do
# not come due, and hit the sources, together; once the lane is late it catches
# up at one a minute (scheduler.runner.run_refresh).
NEW_ARTIST_POLL_SECONDS: int = int(os.getenv("NEW_ARTIST_POLL_SECONDS", 10))
REFRESH_EVERY_MINUTES: int = int(os.getenv("REFRESH_EVERY_MINUTES", 5))
# Future events unseen for this many days get flagged "da ricontrollare".
EVENT_STALE_DAYS: int = int(os.getenv("EVENT_STALE_DAYS", 7))
# Ticketmaster Discovery API key; the adapter disables itself when empty.
TICKETMASTER_API_KEY: str = os.getenv("TICKETMASTER_API_KEY", "")
# Browser User-Agent sent to the scraped sites. Keep it a recent Chrome release:
# Cloudflare challenges stale versions (rockol answered 403 to Chrome 126 from
# the home line in November 2026 and 200 to Chrome 141), and a challenge shows
# up as "blocked" on the admin source-health card. Override it in .env.
SCRAPER_USER_AGENT: str = os.getenv(
    "SCRAPER_USER_AGENT",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/141.0.0.0 Safari/537.36",
)
# Forward proxy on the always-on home PC, reached over the WireGuard tunnel
# (e.g. http://10.77.0.2:8888). When set, rockol is fetched through it with a
# plain GET, so the request exits from the residential line, and ZenRows becomes
# the fallback. Empty = no home path.
ROCKOL_PROXY_URL: str = os.getenv("ROCKOL_PROXY_URL", "").strip()
# Minutes between two probes of the home PC (tunnel + proxy + home line), done
# by the scheduler whenever ROCKOL_PROXY_URL is set.
HOME_PROBE_MINUTES: int = int(os.getenv("HOME_PROBE_MINUTES", 5))
# Ops email to the owner (home PC offline/online, weekly report). Gmail works
# with an app password; both empty = no email, the admin page still shows all.
SMTP_HOST: str = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT: int = int(os.getenv("SMTP_PORT", 587))
SMTP_USER: str = os.getenv("SMTP_USER", "").strip()
SMTP_PASSWORD: str = os.getenv("SMTP_PASSWORD", "").replace(" ", "")
# Recipient; empty = SMTP_USER itself.
ALERT_EMAIL_TO: str = os.getenv("ALERT_EMAIL_TO", "").strip()
# Web Push (VAPID) key pair, base64url; `poghiamo-admin vapid-keys` makes one.
# Both empty = no push notifications (the settings page says so).
VAPID_PUBLIC_KEY: str = os.getenv("VAPID_PUBLIC_KEY", "").strip()
VAPID_PRIVATE_KEY: str = os.getenv("VAPID_PRIVATE_KEY", "").strip()
# Hours to keep the home line away from rockol after rockol blocks it.
ROCKOL_HOME_COOLDOWN_HOURS: float = float(os.getenv("ROCKOL_HOME_COOLDOWN_HOURS", 6))
# ZenRows key for the rockol fetch (rented residential proxy + JS render, which
# clears rockol's Cloudflare challenge). Used alone, or as the fallback when the
# home path is down or blocked. The rockol adapter is off when both this and
# ROCKOL_PROXY_URL are empty.
ZENROWS_API_KEY: str = os.getenv("ZENROWS_API_KEY", "")
# Hard monthly cap on ZenRows-served rockol fetches, to stay inside the free
# tier (5000 credits/month; js_render+premium_proxy = 25 credits each → 200/mo).
# Fetches served by the home path do not count.
ROCKOL_MONTHLY_BUDGET: int = int(os.getenv("ROCKOL_MONTHLY_BUDGET", 180))
