"""The PostgreSQL backend: SQL translation, configuration, and copying a SQLite database across.
Tests that need a server run only when TEST_DATABASE_URL is set (see conftest)."""
import sqlite3

import pytest

from app.config import Config
from app.db import DB, PgDB, open_db, translate
from app.dbcopy import copy
from app.scheduler import Scheduler
from app.settings import ChannelSettings, Settings, CHANNELS

from .conftest import PG_URL, new_schema, populate

needs_pg = pytest.mark.skipif(not PG_URL, reason="set TEST_DATABASE_URL to run against PostgreSQL")


def test_placeholders_and_percent_signs_are_translated_outside_quoted_text():
    assert translate("SELECT * FROM t WHERE a=? AND b=?") == "SELECT * FROM t WHERE a=%s AND b=%s"
    assert translate("SELECT '100%' c, ? v") == "SELECT '100%%' c, %s v"
    assert translate("SELECT 'what?' q, ?") == "SELECT 'what?' q, %s"
    assert translate("a LIKE ? OR b LIKE 'x%'") == "a ILIKE %s OR b ILIKE 'x%%'"


def test_sqlite_column_types_and_ordering_become_postgres():
    ddl = translate("CREATE TABLE t (id INTEGER PRIMARY KEY AUTOINCREMENT, start REAL NOT NULL, u TEXT UNIQUE COLLATE NOCASE)")
    assert "BIGSERIAL PRIMARY KEY" in ddl and "DOUBLE PRECISION" in ddl and "COLLATE" not in ddl and "AUTOINCREMENT" not in ddl
    assert translate("ORDER BY artist COLLATE NOCASE, i.title COLLATE NOCASE") == "ORDER BY lower(artist), lower(i.title)"
    assert translate("SELECT 1 FROM realtime") == "SELECT 1 FROM realtime"           # whole words only


def test_postgres_settings_come_from_a_url_or_from_parts(monkeypatch):
    for k in ("DATABASE_URL", "DB_HOST", "DB_PASSWORD", "DB_PASSWORD_FILE"):
        monkeypatch.delenv(k, raising=False)
    assert Config.from_env().postgres_dsn() == ""                                   # default: SQLite
    assert "kerrang.db" in Config.from_env().db_label()
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:secret@db.example:5433/tv")
    c = Config.from_env()
    assert c.postgres_dsn() == "postgresql://u:secret@db.example:5433/tv"
    assert c.db_label() == "postgresql://u@db.example:5433/tv" and "secret" not in c.db_label()
    monkeypatch.delenv("DATABASE_URL")
    monkeypatch.setenv("DB_HOST", "pg.internal")
    monkeypatch.setenv("DB_NAME", "tv")
    monkeypatch.setenv("DB_USER", "kerrang")
    monkeypatch.setenv("DB_PASSWORD", "p w'd")
    monkeypatch.setenv("DB_SSLMODE", "require")
    c = Config.from_env()
    dsn = c.postgres_dsn()
    assert "host=pg.internal" in dsn and "dbname=tv" in dsn and "sslmode=require" in dsn and "port=5432" in dsn
    assert "p w'd" not in c.db_label()


def test_the_password_can_come_from_a_file(monkeypatch, tmp_path):
    f = tmp_path / "pw"
    f.write_text("from-a-secret-file\n")
    monkeypatch.setenv("DB_HOST", "pg")
    monkeypatch.setenv("DB_PASSWORD_FILE", str(f))
    assert Config.from_env().db_password == "from-a-secret-file"


@needs_pg
def test_open_db_uses_postgres_when_configured(tmp_path):
    cfg = Config(data_dir=tmp_path, database_url=PG_URL, db_schema=new_schema())
    d = open_db(cfg)
    try:
        assert isinstance(d, PgDB) and d.schema_version() >= 3
        assert not (tmp_path / "kerrang.db").exists()                               # no SQLite file is created
    finally:
        d.close()


@needs_pg
def test_postgres_behaves_like_sqlite_for_the_things_the_app_relies_on(db):
    assert db.pg
    i = db.insert_item(source="youtube", video_id="abcdefghijk", title="A", artist="a", duration=100, category="music_video")
    assert isinstance(i, int) and db.item(i)["title"] == "A"
    assert db.one("SELECT title FROM items WHERE title LIKE ?", ("a",))["title"] == "A"          # LIKE is case-insensitive
    assert db.one("SELECT COUNT(*) c FROM items")[0] == 1                                       # row[0] and row["c"]
    db.x("UPDATE items SET enabled=?", (False,))                                                 # bools are stored as 0/1
    assert db.item(i)["enabled"] == 0
    with pytest.raises(RuntimeError):                                                            # rollback on error
        with db.tx():
            db.x("DELETE FROM items")
            raise RuntimeError("boom")
    assert db.item(i)
    from app.db import IntegrityError
    with pytest.raises(IntegrityError):
        db.insert_item(source="youtube", video_id="abcdefghijk", title="dup")
    db.x("INSERT INTO users(username, pw_hash, created_at) VALUES(?,?,?)", ("Alice", "x", 1.0))
    assert db.one("SELECT 1 FROM users WHERE lower(username)=lower(?)", ("aLICE",))
    with pytest.raises(IntegrityError):
        db.x("INSERT INTO users(username, pw_hash, created_at) VALUES(?,?,?)", ("ALICE", "x", 1.0))   # names are unique ignoring case


@needs_pg
def test_copy_a_sqlite_database_into_postgres(tmp_path):
    src = tmp_path / "old.db"
    sdb = DB(src)
    populate(sdb, videos=60, artists=30)
    base = Settings(sdb)
    views = {c["slug"]: ChannelSettings(base, c) for c in CHANNELS}
    for slug, v in views.items():
        Scheduler(sdb, v, channel=slug).ensure()
    base.update({"stream": {"fps": 30}})
    sdb.meta_set("api_key", "keep-me")
    sdb.x("INSERT INTO users(username, pw_hash, created_at) VALUES(?,?,?)", ("admin", "hash", 1.0))
    n_items = sdb.one("SELECT COUNT(*) c FROM items")["c"]
    n_scuzz = sdb.one("SELECT COUNT(*) c FROM timeline_scuzz")["c"]
    sdb.close()
    dst = PgDB(PG_URL, new_schema())
    try:
        counts = copy(src, dst)
        assert counts["items"] == n_items and counts["timeline_scuzz"] == n_scuzz and counts["users"] == 1
        assert dst.one("SELECT COUNT(*) c FROM items")["c"] == n_items
        assert dst.meta_get("api_key") == "keep-me" and Settings(dst)["stream"]["fps"] == 30
        assert dst.one("SELECT username FROM users")["username"] == "admin"
        assert dst.insert_item(source="youtube", video_id="zzzzzzzzzzz", title="new") > n_items      # sequences carry on
        pv = {c["slug"]: ChannelSettings(Settings(dst), c) for c in CHANNELS}
        s = Scheduler(dst, pv["scuzz"], channel="scuzz")
        s.ensure()
        assert len(s.upcoming(5)) == 5                                                                # the copied timeline works
        with pytest.raises(SystemExit):
            copy(src, dst)                                                                            # refuses a non-empty target
    finally:
        dst.close()


def test_copy_refuses_a_sqlite_target(tmp_path):
    d = DB(tmp_path / "t.db")
    with pytest.raises(SystemExit):
        copy(tmp_path / "t.db", d)
    d.close()
    sqlite3.connect(tmp_path / "x.db").close()
