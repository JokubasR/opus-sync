"""Persistent Opus state. The original four cache tables remain usable in place."""

from __future__ import annotations

import fcntl
import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path

from .playlist import Entry, Snapshot

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tracks (key TEXT PRIMARY KEY, uri TEXT);
CREATE TABLE IF NOT EXISTS not_found (key TEXT PRIMARY KEY, last_search_date TEXT);
CREATE TABLE IF NOT EXISTS miss_reasons (key TEXT PRIMARY KEY, day TEXT, reason TEXT);
CREATE TABLE IF NOT EXISTS artist_genres (artist_id TEXT PRIMARY KEY, genres TEXT);
CREATE TABLE IF NOT EXISTS track_dnb_status (uri TEXT PRIMARY KEY, is_dnb INTEGER, track_data TEXT);
CREATE TABLE IF NOT EXISTS snapshots (playlist_id TEXT PRIMARY KEY, revision TEXT, entries TEXT);
CREATE TABLE IF NOT EXISTS runs (id INTEGER PRIMARY KEY, summary TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS unmatched (run_id INTEGER PRIMARY KEY, songs TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS cooldowns (name TEXT PRIMARY KEY, until_epoch INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS appends (
    playlist_id TEXT, uri TEXT, revision TEXT NOT NULL, PRIMARY KEY (playlist_id, uri)
);
"""


@contextmanager
def open_store(path: Path) -> Iterator[Store]:
    """The lock covers the full read/plan/write cycle across containers sharing a volume."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(path.suffix + ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("Another Opus sync holds the cache lock") from exc
        with closing(sqlite3.connect(path)) as db:
            db.executescript(_SCHEMA)
            yield Store(db)
            db.commit()


class Store:
    def __init__(self, db: sqlite3.Connection):
        self.db = db

    def _value(self, sql: str, key: str):
        row = self.db.execute(sql, (key,)).fetchone()
        return row[0] if row else None

    def lookup(self, key: str) -> str | None:
        return self._value("SELECT uri FROM tracks WHERE key=?", key)

    def missed(self, key: str, day: str) -> bool:
        return self._value("SELECT last_search_date FROM not_found WHERE key=?", key) == day

    def miss_reasons(self, day: str) -> dict[str, str]:
        return dict(self.db.execute("SELECT key, reason FROM miss_reasons WHERE day=?", (day,)))

    def remember(self, key: str, uri: str | None, day: str, *, reason: str | None = None) -> None:
        if uri:
            self.db.execute("INSERT OR REPLACE INTO tracks VALUES (?,?)", (key, uri))
            self.db.execute("DELETE FROM not_found WHERE key=?", (key,))
        else:
            self.db.execute("INSERT OR REPLACE INTO not_found VALUES (?,?)", (key, day))
        if not uri and reason:
            self.db.execute("INSERT OR REPLACE INTO miss_reasons VALUES (?,?,?)", (key, day, reason))
        else:
            self.db.execute("DELETE FROM miss_reasons WHERE key=?", (key,))

    def genres(self, artist_id: str) -> list[str] | None:
        data = self._value("SELECT genres FROM artist_genres WHERE artist_id=?", artist_id)
        return json.loads(data) if data else None

    def set_genres(self, artist_id: str, genres: list[str]) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO artist_genres VALUES (?,?)", (artist_id, json.dumps(genres))
        )

    def dnb(self, uri: str) -> bool | None:
        # Legacy track_data contains full Spotify responses. A single flag is enough.
        value = self._value("SELECT is_dnb FROM track_dnb_status WHERE uri=?", uri)
        return None if value is None else bool(value)

    def set_dnb(self, uri: str, value: bool) -> None:
        self.db.execute(
            "INSERT INTO track_dnb_status (uri, is_dnb) VALUES (?,?) "
            "ON CONFLICT(uri) DO UPDATE SET is_dnb=excluded.is_dnb",
            (uri, value),
        )

    def clear_dnb(self) -> None:
        self.db.execute("DELETE FROM track_dnb_status")
        self.db.execute("DELETE FROM cooldowns WHERE name LIKE 'spotify:track:%'")

    def snapshot(self, playlist_id: str) -> Snapshot | None:
        row = self.db.execute(
            "SELECT revision, entries FROM snapshots WHERE playlist_id=?", (playlist_id,)
        ).fetchone()
        if not row:
            return None
        entries = tuple(
            Entry(pos, datetime.fromisoformat(dt) if dt else None, uri)
            for pos, dt, uri in json.loads(row[1])
        )
        return Snapshot(playlist_id, row[0], entries)

    def save_snapshot(self, snapshot: Snapshot) -> None:
        entries = [
            [e.position, e.added_at.isoformat() if e.added_at else None, e.uri]
            for e in snapshot.entries
        ]
        self.db.execute(
            "INSERT OR REPLACE INTO snapshots VALUES (?,?,?)",
            (snapshot.playlist_id, snapshot.snapshot_id, json.dumps(entries)),
        )

    def pause(self, name: str, until: int) -> None:
        self.db.execute("INSERT OR REPLACE INTO cooldowns VALUES (?,?)", (name, until))

    def paused(self, name: str, now: int) -> bool:
        return (self._value("SELECT until_epoch FROM cooldowns WHERE name=?", name) or 0) > now

    def checkpoint(self) -> None:
        self.db.commit()

    def mark_append(self, playlist_id: str, revision: str, uris: tuple[str, ...]) -> None:
        # A connection loss after a POST can hide an accepted write. Persist intent first.
        self.db.executemany(
            "INSERT OR REPLACE INTO appends VALUES (?,?,?)",
            [(playlist_id, uri, revision) for uri in uris],
        )
        self.checkpoint()

    def has_pending_append(self, playlist_id: str) -> bool:
        return bool(self._value("SELECT 1 FROM appends WHERE playlist_id=? LIMIT 1", playlist_id))

    def unresolved(self, snapshot: Snapshot) -> set[str]:
        rows = self.db.execute(
            "SELECT uri FROM appends WHERE playlist_id=? AND revision<>?",
            (snapshot.playlist_id, snapshot.snapshot_id),
        )
        return {r[0] for r in rows} - {e.uri for e in snapshot.entries}

    def clear_appends(self, playlist_id: str) -> None:
        self.db.execute("DELETE FROM appends WHERE playlist_id=?", (playlist_id,))

    def record(self, summary: dict, *, unmatched: list[dict] | None = None) -> None:
        # Use the same clock as Catalog so replays don't expire their own cooldowns.
        self.db.execute(
            "DELETE FROM cooldowns WHERE until_epoch <= unixepoch(?)", (summary.get("started"),)
        )
        self.db.execute("DELETE FROM miss_reasons WHERE day < date(?)", (summary.get("started"),))
        run = self.db.execute("INSERT INTO runs (summary) VALUES (?)", (json.dumps(summary),))
        if unmatched is not None:
            # Keep one snapshot and publish it atomically with the corresponding run.
            self.db.execute("DELETE FROM unmatched")
            self.db.execute(
                "INSERT INTO unmatched VALUES (?,?)", (run.lastrowid, json.dumps(unmatched))
            )
        self.db.execute("DELETE FROM runs WHERE id <= (SELECT MAX(id)-100 FROM runs)")
        self.db.execute("DELETE FROM unmatched WHERE run_id NOT IN (SELECT id FROM runs)")
        self.db.commit()


def history(path: Path, limit: int = 10) -> list[dict]:
    """Inspect recent runs without taking the sync lock or opening a Spotify session."""
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='runs'").fetchone():
            return []
        rows = db.execute("SELECT summary FROM runs ORDER BY id DESC LIMIT ?", (limit,))
        return [json.loads(row[0]) for row in rows]
