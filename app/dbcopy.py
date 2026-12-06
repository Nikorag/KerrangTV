"""Copy an existing SQLite database into PostgreSQL.

    docker exec -it kerrang-tv-00s python -m app.dbcopy            # reads /data/kerrang.db, writes to the configured PostgreSQL
    python -m app.dbcopy --from /path/to/kerrang.db

The target is the PostgreSQL database named by DATABASE_URL (or DB_HOST ...). It must be empty: the tool
refuses to run if it already holds library items. The source file is only read. Sessions and rate-limit
counters are not copied (everyone signs in again); everything else is: library, schedule, settings,
accounts, polls, messages, requests and the API key.
"""
from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from pathlib import Path

from .config import Config
from .db import Database, open_db
from .scheduler import create_timeline_table

SKIP = {"sessions", "rate_hits"}
# parents before children
ORDER = ["items", "channel_assets", "settings", "meta", "styles", "channels", "libraries", "library_items", "channel_libraries", "ai_jobs", "ai_candidates", "users", "polls",
         "poll_choices", "poll_votes", "messages", "blocks", "requests", "stills"]
SEEDED = ("settings", "meta", "styles", "channels", "libraries", "library_items", "channel_libraries")   # the new database has its own


def copy(src_path: Path, dst: Database) -> dict[str, int]:
    if not dst.pg:
        raise SystemExit("the target is SQLite: set DATABASE_URL (or DB_HOST) to a PostgreSQL server first")
    if dst.one("SELECT 1 FROM items LIMIT 1"):
        raise SystemExit("the PostgreSQL database already has library items; refusing to copy over them")
    src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    names = [r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    timelines = sorted(n for n in names if n == "timeline" or n.startswith("timeline_"))
    for t in timelines:
        if t != "timeline":
            if not re.fullmatch(r"timeline_[a-z0-9_]{1,24}", t):
                raise SystemExit(f"unexpected table name {t!r}")
            create_timeline_table(dst, t)
    counts: dict[str, int] = {}
    with dst.tx():
        for t in [*ORDER, *timelines]:
            if t == "styles" and "styles" not in names and "channels" in names:
                dst.x("DELETE FROM styles")         # the copied channels follow no style yet: the upgrade makes theirs
            if t not in names or t in SKIP:
                continue
            if t in SEEDED:
                dst.x(f"DELETE FROM {t}")                                             # the new database's own defaults
            cols = [c[0] for c in src.execute(f"SELECT * FROM {t} LIMIT 0").description]
            have = dst.columns(t)
            cols = [c for c in cols if c in have]
            rows = src.execute(f"SELECT {', '.join(cols)} FROM {t}").fetchall()
            sql = f"INSERT INTO {t}({', '.join(cols)}) VALUES({', '.join('?' * len(cols))})"
            for r in rows:
                dst.x(sql, tuple(r))
            counts[t] = len(rows)
        for t in [*ORDER, *timelines]:
            if "id" in dst.columns(t) and t in counts:
                dst.x(f"SELECT setval(pg_get_serial_sequence('{t}', 'id'), COALESCE((SELECT MAX(id) FROM {t}), 1), "
                      f"(SELECT COUNT(*) FROM {t}) > 0)")
    src.close()
    return counts


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--from", dest="src", help="SQLite file (default: kerrang.db in DATA_DIR)")
    args = ap.parse_args()
    cfg = Config.from_env()
    src = Path(args.src) if args.src else cfg.db_path
    if not src.is_file():
        sys.exit(f"no SQLite database at {src}")
    if not cfg.postgres_dsn():
        sys.exit("set DATABASE_URL (or DB_HOST, DB_NAME, DB_USER, DB_PASSWORD) to the PostgreSQL database to copy into")
    dst = open_db(cfg)
    try:
        counts = copy(src, dst)
    finally:
        dst.close()
    for t, n in counts.items():
        print(f"{t:24} {n:>7} rows")
    print(f"copied {src} -> {cfg.db_label()}. Start the application with the same variables to use it.")


if __name__ == "__main__":
    main()
