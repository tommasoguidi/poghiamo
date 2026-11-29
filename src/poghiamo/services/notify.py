"""Ops email to the owner: alerts about the home PC and the weekly report.

Not an app feature: users never receive email and none of their data goes into
these messages. Every message is an OpsEvent first; send_pending() sends what is
still unsent, so a failed send is retried at the next probe.
"""

from __future__ import annotations

import datetime as dt
import logging
import smtplib
import ssl
from email.message import EmailMessage

from sqlalchemy.orm import Session

from poghiamo.config import ALERT_EMAIL_TO, SMTP_HOST, SMTP_PASSWORD, SMTP_PORT, SMTP_USER
from poghiamo.database.models import OpsEvent
from poghiamo.services.feed import now_utc_naive

logger = logging.getLogger(__name__)

# Unsent messages older than this are left alone (e.g. SMTP configured only
# later): an "offline" alert from last week would only confuse.
SEND_WITHIN = dt.timedelta(hours=24)


def enabled() -> bool:
    return bool(SMTP_USER and SMTP_PASSWORD)


def recipient() -> str:
    return ALERT_EMAIL_TO or SMTP_USER


def send(subject: str, body: str) -> None:
    """Send one email to the owner; raises on failure."""
    msg = EmailMessage()
    msg["From"] = f"poghiamo <{SMTP_USER}>"
    msg["To"] = recipient()
    msg["Subject"] = f"poghiamo · {subject}"
    msg.set_content(body)
    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20) as smtp:
        smtp.starttls(context=ssl.create_default_context())
        smtp.login(SMTP_USER, SMTP_PASSWORD)
        smtp.send_message(msg)


def send_pending(db: Session, now: dt.datetime | None = None) -> int:
    """Send the unsent OpsEvents of the last SEND_WITHIN, oldest first. Returns
    how many went out; the caller commits."""
    if not enabled():
        return 0
    now = now or now_utc_naive()
    pending = (
        db.query(OpsEvent)
        .filter(OpsEvent.sent_at.is_(None), OpsEvent.created_at >= now - SEND_WITHIN)
        .order_by(OpsEvent.created_at)
        .all()
    )
    sent = 0
    for event in pending:
        try:
            send(event.subject, event.body)
        except Exception as exc:  # retried at the next call
            event.error = f"{type(exc).__name__}: {exc}"[:300]
            logger.warning(f"Ops email '{event.subject}' not sent: {event.error}")
            break
        event.sent_at = now
        event.error = None
        sent += 1
    # The session does not autoflush: write the marks now, so a second call
    # before the caller's commit does not send the same email again.
    db.flush()
    return sent
