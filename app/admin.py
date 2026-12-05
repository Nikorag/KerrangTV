"""Command-line account management, for when you cannot (or would rather not) use the browser:

    docker exec -it kerrang-tv-00s python -m app.admin create-user alice
    docker exec -it kerrang-tv-00s python -m app.admin reset-password alice
    docker exec -it kerrang-tv-00s python -m app.admin list-users

Passwords are read from a prompt (or the ADMIN_NEW_PASSWORD variable), never from the command line.
"""
from __future__ import annotations

import getpass
import os
import sys

from .auth import AuthError, AuthService
from .config import Config
from .db import open_db
from .ratelimit import RateLimiter


def _password() -> str:
    pw = os.environ.get("ADMIN_NEW_PASSWORD")
    if pw:
        return pw
    a, b = getpass.getpass("New password: "), getpass.getpass("Repeat: ")
    if a != b:
        raise AuthError("passwords do not match")
    return a


def run(argv: list[str], cfg: Config | None = None) -> int:
    cfg = cfg or Config.from_env()
    cfg.ensure_dirs()
    db = open_db(cfg)
    auth = AuthService(db, cfg, RateLimiter(db))
    try:
        cmd = argv[0] if argv else ""
        if cmd == "create-user" and len(argv) == 2:
            auth.create_user(argv[1], _password())
            print(f"created {argv[1]}")
        elif cmd == "reset-password" and len(argv) == 2:
            row = db.one("SELECT id FROM users WHERE username=?", (argv[1],))
            if not row:
                raise AuthError(f"no such user: {argv[1]}")
            auth.set_password(row["id"], _password())
            print(f"password changed for {argv[1]}; all of their sessions were ended")
        elif cmd == "delete-user" and len(argv) == 2:
            auth.delete_user(argv[1])
            print(f"deleted {argv[1]}")
        elif cmd == "list-users":
            for u in auth.users():
                print(u["username"])
        else:
            print(__doc__)
            return 2
    except AuthError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
