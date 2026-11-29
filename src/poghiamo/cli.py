"""Admin command line, for what the web UI cannot do. Run it on the server:

    docker compose exec web poghiamo-admin reset-link <username>
"""

import argparse
import sys

from poghiamo.config import WEBAPP_URL
from poghiamo.database.engine import SessionLocal, init_db
from poghiamo.database.models import User
from poghiamo.services import password_reset


def reset_link(username: str) -> int:
    db = SessionLocal()
    try:
        user = db.query(User).filter(User.username == username).first()
        if user is None:
            print(f"No user named {username!r}.", file=sys.stderr)
            return 1
        token = password_reset.issue(db, user)
        db.commit()
        print(f"Reset link for {user.username}, valid 72 hours, single use:")
        print(password_reset.reset_url(WEBAPP_URL, token))
        return 0
    finally:
        db.close()


def vapid_keys() -> int:
    """Print a fresh VAPID key pair for push notifications, as .env lines."""
    import base64

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    private = key.private_numbers().private_value.to_bytes(32, "big")
    public = key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )

    def b64(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    print(f"VAPID_PUBLIC_KEY={b64(public)}")
    print(f"VAPID_PRIVATE_KEY={b64(private)}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="poghiamo-admin", description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    cmd = commands.add_parser(
        "reset-link",
        help="print a password reset link for a user (also the way back in for a locked-out admin)",
    )
    cmd.add_argument("username")
    commands.add_parser(
        "vapid-keys",
        help="print a new key pair for push notifications, to paste into .env (once: "
        "a new pair invalidates every device subscribed so far)",
    )
    args = parser.parse_args(argv)
    if args.command == "vapid-keys":
        return vapid_keys()  # no database needed

    # Same schema setup as the web app, so the command also works on a fresh image.
    init_db()
    if args.command == "reset-link":
        return reset_link(args.username)
    return 2


if __name__ == "__main__":
    sys.exit(main())
