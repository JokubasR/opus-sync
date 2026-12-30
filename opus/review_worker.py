"""Generate review suggestions after sync. No playlist methods or sync DB writes."""

import fcntl
import json
import logging
import os
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import spotipy
from spotipy.exceptions import SpotifyException

from . import review_ai, reviews
from .dashboard_data import load_data
from .feed import Play
from .matching import queries
from .review_matching import History, fallback_query, near_candidate, plausible, verify

DAY = 86400
MAX_REQUESTS = 10  # Maximum OpenAI batches per UTC day, including failures.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS checks (
    key TEXT PRIMARY KEY, next_check INTEGER DEFAULT 0, ai_until INTEGER DEFAULT 0,
    artist TEXT, title TEXT
);
CREATE TABLE IF NOT EXISTS limits (name TEXT PRIMARY KEY, value INTEGER NOT NULL);
"""
Search = Callable[[str], list[dict]]


class Paused(Exception):
    """Stop the worker until the next eligible run."""


def _limit(db: sqlite3.Connection, name: str) -> int:
    row = db.execute("SELECT value FROM limits WHERE name=?", (name,)).fetchone()
    return row[0] if row else 0


def _set_limit(db: sqlite3.Connection, name: str, value: int) -> None:
    with db:
        db.execute("INSERT OR REPLACE INTO limits VALUES (?,?)", (name, value))


def _ai(
    db: sqlite3.Connection, batch: list[Play], api_key: str, now: int
) -> tuple[dict[str, Play], str]:
    """Cache even empty answers. Reserve budget before a potentially billable request."""
    suggestions: dict[str, Play] = {}
    pending = []
    for p in batch:
        row = db.execute("SELECT ai_until,artist,title FROM checks WHERE key=?", (p.key,)).fetchone()
        if row and row[0] > now:
            if row[1] and row[2]:
                suggestions[p.key] = replace(p, artist=row[1], title=row[2])
        else:
            pending.append(p)
    if not pending:
        return suggestions, "ready"
    if _limit(db, "retry_ai") > now:
        return suggestions, "error"
    budget = f"openai:{now // DAY}"
    used = _limit(db, budget)
    if used >= MAX_REQUESTS:
        return suggestions, "limited"
    _set_limit(db, budget, used + 1)
    try:
        corrections = review_ai.suggest(pending, api_key, os.getenv("OPENAI_MODEL") or review_ai.MODEL)
    except Exception:
        # Never log inputs, model output, request headers, or response bodies.
        _set_limit(db, "retry_ai", now + 3600)
        return suggestions, "error"
    with db:
        for p in pending:
            q = corrections.get(p.key)
            db.execute(
                """INSERT INTO checks(key,ai_until,artist,title) VALUES (?,?,?,?)
                   ON CONFLICT(key) DO UPDATE SET ai_until=excluded.ai_until,
                       next_check=CASE WHEN excluded.artist IS NULL THEN next_check ELSE 0 END,
                       artist=excluded.artist, title=excluded.title""",
                (p.key, now + 30 * DAY, q.artist if q else None, q.title if q else None),
            )
    return suggestions | corrections, "ready"


def _save(path: Path, play: Play, proposal: Play, track: dict, method: str) -> bool:
    artist = ", ".join(a["name"] for a in track["artists"])
    if not all(
        s.isprintable() and len(s) <= 512
        for s in (artist, track["name"], proposal.artist, proposal.title)
    ):
        return False
    return reviews.add_candidate(
        path,
        {
            "artist": play.artist,
            "title": play.title,
            "proposed_artist": proposal.artist,
            "proposed_title": proposal.title,
            "method": method,
            "track_id": track["uri"].split(":")[-1],
            "track_artist": artist,
            "track_title": track["name"],
        },
    )


def _corrected(path: Path, play: Play, proposed: Play, search: Search, method: str) -> bool:
    if not plausible(play, proposed):
        return False
    options = queries(proposed)
    for query in dict.fromkeys((options[0], options[-1])):
        if item := verify(play, proposed, search(query)):
            return _save(path, play, proposed, item, method)
    return False


def _local(path: Path, p: Play, archive: History, search: Search) -> bool:
    for proposal in archive.suggestions(p):
        if _corrected(path, p, proposal, search, "history"):
            return True
    items: list[dict] = []
    for query in dict.fromkeys([queries(p)[-1], fallback_query(p)]):
        if query:
            items.extend(search(query))
    if item := verify(p, p, items):
        return _save(path, p, p, item, "search")
    if candidate := near_candidate(p, items):
        return _save(path, p, *candidate, "local")
    return False


def process(
    path: Path,
    db: sqlite3.Connection,
    plays: list[Play],
    archive: History,
    search: Search,
    *,
    api_key: str,
    now: int,
    limit: int = 20,
) -> tuple[str, str]:
    db.executescript(_SCHEMA)
    ai = "ready" if api_key else "off"
    if _limit(db, "spotify") > now:
        return "limited", ai
    seen = {key for (key,) in db.execute("SELECT key FROM candidates")}
    checks = {k: (n, a) for k, n, a in db.execute("SELECT key,next_check,ai_until FROM checks")}
    due = [
        p
        for p in plays
        if p.key not in seen
        and (checks.get(p.key, (0, 0))[0] <= now or (api_key and checks.get(p.key, (0, 0))[1] <= now))
    ]
    # Never let an unavailable model crowd new local checks out of the batch.
    due.sort(key=lambda p: checks.get(p.key, (0, 0))[0])
    completed = 0
    for start in range(0, min(len(due), limit), review_ai.BATCH):
        originals = []
        for p in due[start : min(start + review_ai.BATCH, limit)]:
            if checks.get(p.key, (0, 0))[0] <= now and _local(path, p, archive, search):
                completed += 1
                continue
            originals.append(p)
        proposals: dict[str, Play] = {}
        if originals and ai == "ready":
            proposals, ai = _ai(db, originals, api_key, now)
        for p in originals:
            if p.key in proposals:
                _corrected(path, p, proposals[p.key], search, "openai")
            completed += 1
            if p.key not in proposals and checks.get(p.key, (0, 0))[0] > now:
                continue
            with db:
                db.execute(
                    """INSERT INTO checks(key,next_check) VALUES (?,?)
                       ON CONFLICT(key) DO UPDATE SET next_check=excluded.next_check""",
                    (p.key, now + 7 * DAY),
                )
    return ("limited" if completed < len(due) else "ready"), ai


def run(path: Path, source: Path, *, limit: int = 20) -> None:
    api_key = os.getenv("OPENAI_API_KEY", "").strip()
    ai = "waiting" if api_key else "off"
    now = int(time.time())
    cache = source / "track_cache.sqlite3"
    data = load_data(cache)
    snapshot = data["unmatched"]
    if not snapshot or data["cooldown_until"]:
        reviews.update_status(path, state="limited" if data["cooldown_until"] else "waiting", ai=ai)
        return
    plays = [
        Play(datetime.fromisoformat(s["played"]), s["artist"], s["title"])
        for s in snapshot["songs"]
        if s["source"] != "ignored"
        and all(0 < len(s[k]) <= 200 and s[k].isprintable() for k in ("artist", "title"))
    ]
    token = json.loads((source / ".token-cache").read_text())
    client = spotipy.Spotify(
        auth=token["access_token"], requests_timeout=12, retries=0, status_retries=0
    )
    with closing(sqlite3.connect(path)) as db:
        db.executescript(_SCHEMA)
        if token["expires_at"] < now + 30:
            reviews.update_status(path, state="waiting", ai=ai)
            return
        with closing(sqlite3.connect(cache.as_uri() + "?mode=ro", uri=True)) as src:
            archive = History(k for (k,) in src.execute("SELECT key FROM tracks WHERE uri IS NOT NULL"))
        calls = 0

        def search(q: str) -> list[dict]:
            nonlocal calls
            if token["expires_at"] <= time.time() + 20 or calls >= limit * 4:
                raise Paused
            time.sleep(0.65)
            calls += 1
            try:
                return client.search(q=q, type="track", limit=10)["tracks"]["items"]
            except SpotifyException as exc:
                if exc.http_status != 429:
                    raise
                delay = str((exc.headers or {}).get("Retry-After", "60"))
                _set_limit(
                    db,
                    "spotify",
                    int(time.time()) + (max(1, int(delay)) if delay.isdecimal() else 60) + 1,
                )
                raise Paused from None

        try:
            state, ai = process(path, db, plays, archive, search, api_key=api_key, now=now, limit=limit)
        except Paused:
            state = "limited"
        reviews.update_status(path, state=state, ai=ai)
        print(
            f"Review state={state} ai={ai} searches={calls} queue={len(reviews.dashboard(path)['candidates'])}"
        )


def main() -> int:
    logging.disable(logging.CRITICAL)
    path = Path("/reviews/review.sqlite3")
    with path.with_suffix(".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        reviews.initialize(path)
        try:
            run(path, Path("/source"), limit=max(1, min(100, int(os.getenv("REVIEW_LIMIT", "20")))))
        except Exception as exc:
            print(f"Review unavailable ({type(exc).__name__})")
            reviews.update_status(
                path, state="error", ai="waiting" if os.getenv("OPENAI_API_KEY") else "off"
            )
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
