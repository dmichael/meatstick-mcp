"""Local cook history. Keep cloud identifiers and raw device metadata out of the database."""

import hashlib
import sqlite3
from contextlib import closing
from pathlib import Path


class Archive:
    def __init__(self, path: str):
        self.path = path
        if not Path(path).exists():
            Path(path).touch(mode=0o600)
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS cooks (
                    id INTEGER PRIMARY KEY, fingerprint BLOB UNIQUE NOT NULL,
                    name TEXT, started INTEGER, target REAL, last_reading INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS readings (
                    cook INTEGER NOT NULL, channel TEXT NOT NULL, measured INTEGER NOT NULL,
                    fahrenheit REAL NOT NULL, PRIMARY KEY (cook, channel, measured)
                ) WITHOUT ROWID;
            """)

    def save(self, cook_id, name, started, target, sensors, cooker):
        channels = {**sensors, "cooker": cooker}
        last = max((rows[-1][0] for rows in channels.values() if rows), default=None)
        if last is None:
            return
        fingerprint = hashlib.sha256(cook_id.encode()).digest()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                """
                INSERT INTO cooks (fingerprint, name, started, target, last_reading) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(fingerprint) DO UPDATE SET name=excluded.name, target=excluded.target,
                    started=coalesce(excluded.started, started), last_reading=max(last_reading, excluded.last_reading)
            """,
                (fingerprint, name, started, target, last),
            )
            key = db.execute("SELECT id FROM cooks WHERE fingerprint=?", (fingerprint,)).fetchone()[0]
            db.executemany(
                """
                INSERT INTO readings VALUES (?, ?, ?, ?)
                ON CONFLICT(cook, channel, measured) DO UPDATE SET fahrenheit=excluded.fahrenheit
                WHERE fahrenheit != excluded.fahrenheit
            """,
                ((key, channel, t, value) for channel, rows in channels.items() for t, value in rows),
            )

    def list_cooks(self, limit: int, before: int | None = None) -> list[dict]:
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(
                """
                SELECT id AS archive_id, name, started, target AS meat_target_f, last_reading
                FROM cooks WHERE (? IS NULL OR id < ?) ORDER BY id DESC LIMIT ?
            """,
                (before, before, limit),
            )
            return [dict(row) for row in rows]

    def read(self, key: int) -> tuple[dict, list]:
        channels = {}
        with closing(sqlite3.connect(self.path)) as db:
            for channel, when, value in db.execute(
                "SELECT channel, measured, fahrenheit FROM readings WHERE cook=? ORDER BY channel, measured", (key,)
            ):
                channels.setdefault(channel, []).append((when, value))
        cooker = channels.pop("cooker", [])
        return channels, cooker
