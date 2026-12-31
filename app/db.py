"""SQLite storage. One file, short transactions, no ORM."""
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions (token_hash TEXT PRIMARY KEY, created_at INTEGER NOT NULL);

-- One row per finished play. status:
--   pending  waiting for you
--   approved yours, waiting to go in a CSV
--   sent     you said you imported it
--   synced   seen in your Letterboxd diary
--   skipped  not you
CREATE TABLE IF NOT EXISTS watches (
  id INTEGER PRIMARY KEY,
  source_key TEXT UNIQUE NOT NULL,
  title TEXT NOT NULL, year INTEGER, tmdb_id TEXT, imdb_id TEXT,
  plex_guid TEXT, rating_key TEXT, thumb TEXT,
  watched_at INTEGER NOT NULL, watched_date TEXT NOT NULL,
  player TEXT, percent INTEGER,
  rating10 INTEGER, rewatch INTEGER,          -- NULL rewatch = work it out
  status TEXT NOT NULL DEFAULT 'pending',
  batch_id INTEGER, sent_at INTEGER, approved_at INTEGER,
  excluded INTEGER NOT NULL DEFAULT 0          -- pending, but you chose to leave it out
);
CREATE INDEX IF NOT EXISTS watches_status ON watches(status, watched_at);
CREATE TABLE IF NOT EXISTS batches (id INTEGER PRIMARY KEY, created_at INTEGER NOT NULL);

-- What Letterboxd says you logged (from RSS, or from an account export).
CREATE TABLE IF NOT EXISTS entries (
  entry_key TEXT PRIMARY KEY, origin TEXT NOT NULL,
  title TEXT NOT NULL, year INTEGER, tmdb_id TEXT,
  watched_date TEXT, rating10 INTEGER, review TEXT, spoilers INTEGER DEFAULT 0,
  published INTEGER DEFAULT 0, url TEXT,
  baseline INTEGER NOT NULL DEFAULT 0         -- 1 = existed before setup, do not push
);

-- What was written back to Plex, per film and kind (rating, review, watched).
CREATE TABLE IF NOT EXISTS pushes (
  film_key TEXT NOT NULL, kind TEXT NOT NULL,
  title TEXT NOT NULL, value_hash TEXT NOT NULL, label TEXT,
  status TEXT NOT NULL, detail TEXT, remote_id TEXT,
  attempts INTEGER NOT NULL DEFAULT 0, updated_at INTEGER NOT NULL,
  PRIMARY KEY (film_key, kind)
);
"""


def path() -> Path:
    return DATA_DIR / "projector.db"


@contextmanager
def connect():
    con = sqlite3.connect(path(), timeout=15)
    con.row_factory = sqlite3.Row
    try:
        with con:
            yield con
    finally:
        con.close()


def init():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    old = DATA_DIR / "reelay.db"  # the name before 1.0.0 was released
    if old.exists() and not path().exists():
        old.rename(path())
    with connect() as con:
        con.executescript(SCHEMA)
        have = [c["name"] for c in con.execute("PRAGMA table_info(watches)")]
        for name, kind in (("approved_at", "INTEGER"), ("excluded", "INTEGER NOT NULL DEFAULT 0")):
            if name not in have:  # installs from before this column
                con.execute(f"ALTER TABLE watches ADD COLUMN {name} {kind}")
    os.chmod(path(), 0o600)  # it holds your Plex token and Tautulli key


DEFAULTS = {
    "tautulli_url": "", "tautulli_key": "", "tautulli_user": "",
    "plex_url": "", "plex_token": "", "letterboxd_user": "",
    "timezone": os.environ.get("TZ", "America/New_York"),
    "threshold": "85", "start_date": "",
    "push_ratings": "1", "push_reviews": "1", "push_watched": "0",
    "notify_url": "", "pushover_user": "", "pushover_token": "", "auto_upload": "1", "public_url": "", "remind_days": "14", "my_players": "",
}
SECRETS = {"tautulli_key", "plex_token", "pushover_user", "pushover_token"}


def get(key, default=""):
    with connect() as con:
        row = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else DEFAULTS.get(key, default)


def all_settings():
    with connect() as con:
        return DEFAULTS | {r["key"]: r["value"] for r in con.execute("SELECT * FROM settings")}


def put(**values):
    with connect() as con:
        con.executemany("INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        [(k, str(v)) for k, v in values.items()])
