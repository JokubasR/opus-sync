"""A separate review queue shared by the worker, dashboard and read-only sync."""

import re
import secrets
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

_SCHEMA = """
PRAGMA journal_mode=DELETE;
CREATE TABLE IF NOT EXISTS candidates (
    key TEXT PRIMARY KEY NOT NULL,
    id TEXT NOT NULL UNIQUE,
    artist TEXT NOT NULL,
    title TEXT NOT NULL,
    proposed_artist TEXT NOT NULL,
    proposed_title TEXT NOT NULL,
    method TEXT NOT NULL,
    track_id TEXT NOT NULL,
    track_artist TEXT NOT NULL,
    track_title TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    decision TEXT NOT NULL DEFAULT 'pending' CHECK (decision IN ('pending','approved','rejected'))
);
CREATE TABLE IF NOT EXISTS review_status (
    id INTEGER PRIMARY KEY CHECK (id=1), updated TEXT, state TEXT NOT NULL, ai TEXT NOT NULL
);
INSERT OR IGNORE INTO review_status VALUES (1, NULL, 'waiting', 'waiting');
"""
_TEXT = ("artist", "title", "proposed_artist", "proposed_title", "track_artist", "track_title")
_STATES = ("ready", "waiting", "error", "limited")
_DECISIONS = ("pending", "approved", "rejected")


def initialize(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db:
        db.executescript(_SCHEMA)


def _connect(path: Path, *, writable: bool = False) -> sqlite3.Connection:
    mode = "rw" if writable else "ro"
    return sqlite3.connect(path.resolve().as_uri() + "?mode=" + mode, uri=True, timeout=2)


def _key(candidate: dict) -> str:
    # Validate both incoming worker data and the fields read from disk.
    for field in _TEXT:
        value = candidate.get(field)
        if (
            not isinstance(value, str)
            or not value.strip()
            or len(value) > 512
            or not value.isprintable()
        ):
            raise ValueError("Invalid review credit")
    track = candidate.get("track_id")
    if not isinstance(track, str) or not re.fullmatch(r"[a-zA-Z0-9]{22}", track):
        raise ValueError("Invalid review track")
    if candidate.get("method") not in ("history", "local", "openai", "search"):
        raise ValueError("Invalid review method")
    return f"{candidate['artist'].lower()} - {candidate['title'].lower()}"


def _validate_decision(candidate_id: str, version: int, decision: str) -> None:
    if (
        not isinstance(candidate_id, str)
        or not re.fullmatch(r"[a-f0-9]{32}", candidate_id)
        or type(version) is not int
        or not 1 <= version < 2**63 - 1
        or decision not in _DECISIONS
    ):
        raise ValueError("Invalid review decision")


def _validate_status(state: str, ai: str) -> None:
    if state not in _STATES or ai not in (*_STATES, "off"):
        raise ValueError("Invalid review status")


def _touch(db: sqlite3.Connection) -> None:
    db.execute("UPDATE review_status SET updated=? WHERE id=1", (datetime.now(UTC).isoformat(),))


def add_candidate(path: Path, candidate: dict) -> bool:
    """Keep the original suggestion intact on a retry, even after rejection or undo."""
    if not isinstance(candidate, dict) or set(candidate) != {*_TEXT, "method", "track_id"}:
        raise ValueError("Invalid review candidate")
    values = {**candidate, "key": _key(candidate), "id": secrets.token_hex(16)}
    with closing(_connect(path, writable=True)) as db, db:
        inserted = db.execute(
            """INSERT INTO candidates
               (key,id,artist,title,proposed_artist,proposed_title,method,track_id,track_artist,track_title)
               VALUES (:key,:id,:artist,:title,:proposed_artist,:proposed_title,:method,
                       :track_id,:track_artist,:track_title)
               ON CONFLICT(key) DO NOTHING""",
            values,
        )
        if not inserted.rowcount:
            return False
        _touch(db)
        return True


def decision(path: Path, candidate_id: str, version: int, decision: str) -> bool:
    """Only update the specific suggestion the reviewer saw, once per version."""
    _validate_decision(candidate_id, version, decision)
    with closing(_connect(path, writable=True)) as db, db:
        changed = db.execute(
            """UPDATE candidates SET decision=?, version=version+1
               WHERE id=? AND version=? AND decision<>?""",
            (decision, candidate_id, version, decision),
        )
        if not changed.rowcount:
            return False
        _touch(db)
        return True


def update_status(path: Path, *, state: str, ai: str) -> None:
    _validate_status(state, ai)
    with closing(_connect(path, writable=True)) as db, db:
        db.execute(
            "UPDATE review_status SET updated=?, state=?, ai=? WHERE id=1",
            (datetime.now(UTC).isoformat(), state, ai),
        )


def _snapshot(path: Path) -> dict:
    with closing(_connect(path)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        status = db.execute("SELECT updated, state, ai FROM review_status WHERE id=1").fetchone()
        rows = db.execute(
            """SELECT key,id,artist,title,proposed_artist,proposed_title,method,track_id,
                      track_artist,track_title,version,decision FROM candidates ORDER BY rowid DESC"""
        ).fetchall()
    if not status:
        raise ValueError("Missing review status")
    updated, state, ai = status
    _validate_status(state, ai)
    if updated is not None:
        if not isinstance(updated, str) or datetime.fromisoformat(updated).tzinfo is None:
            raise ValueError("Invalid review timestamp")
        updated = datetime.fromisoformat(updated).astimezone(UTC).isoformat()
    candidates = []
    for row in rows:
        item = dict(row)
        if item.pop("key") != _key(item):
            raise ValueError("Inconsistent review credit")
        _validate_decision(item["id"], item["version"], item["decision"])
        candidates.append(item)
    return {"updated": updated, "state": state, "ai": ai, "candidates": candidates}


def dashboard(path: Path) -> dict:
    """An unavailable queue must leave the sync health page usable."""
    try:
        if path.is_file():
            return _snapshot(path)
        state = "waiting"
    except (sqlite3.Error, ValueError, OverflowError, OSError):
        state = "error"
    return {"updated": None, "state": state, "ai": "waiting", "candidates": []}


def approved(path: Path) -> dict[str, str]:
    """For the sync, fail closed if the configured queue is missing or damaged."""
    return {
        _key(item): "spotify:track:" + item["track_id"]
        for item in _snapshot(path)["candidates"]
        if item["decision"] == "approved"
    }
