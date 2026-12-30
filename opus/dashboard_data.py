"""Export safe sync metrics without loading the Spotify client or its credentials."""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

_PLAYLISTS = ("main", "dnb")
_METRICS = ("elapsed_ms", "rows", "unique", "matched", "distinct_tracks", "dnb")
_BLOCKED = {
    "LRT returned an empty or stale feed": "The LRT feed is empty or out of date.",
    "Fewer than half the LRT rows are usable": "Too few LRT entries could be read.",
    "LRT provided less than 24 hours of coverage": "LRT provided less than a day of airplay.",
    "No songs matched Spotify": "No songs matched the Spotify catalog.",
    "Fewer than half the songs matched. Check the feed and catalog.": "Under half the songs matched.",
}
_FAILED = {
    "PlaylistError": "Spotify playlist verification failed.",
    "RevisionChanged": "The Spotify playlist changed during sync.",
    "SpotifyException": "A Spotify request failed.",
    "SpotifyOauthError": "Spotify authorization failed.",
    "HTTPError": "An upstream service returned an error.",
    "ConnectionError": "A network connection failed.",
    "Timeout": "A network request timed out.",
    "ReadTimeout": "A network request timed out.",
    "ConnectTimeout": "A network request timed out.",
    "OperationalError": "The sync could not access its database.",
}


def _reason(status: str, reason: str) -> str:
    # Stored reasons can contain a list of Spotify URIs or other private details.
    if status == "blocked":
        if reason.startswith(("Review main removal of ", "Review dnb removal of ")):
            return "A large playlist removal needs review."
        if reason.startswith(("Unverified main addition.", "Unverified dnb addition.")):
            return "A previous playlist addition still needs verification."
        return _BLOCKED.get(reason, "A sync safety check blocked changes.")
    if status == "failed":
        return _FAILED.get(reason, "Sync failed. Check the service log on DietPi.")
    return ""


def _count(value: int) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("Invalid metric")
    return value


def _run(raw: str) -> dict:
    try:
        data = json.loads(raw)
        started = datetime.fromisoformat(data["started"])
        mode, status = data["mode"], data["status"]
        allowed = {"apply": ("applied", "unchanged"), "preview": ("preview",)}
        if started.tzinfo is None or status not in (*allowed[mode], "blocked", "failed"):
            raise ValueError
        if not isinstance(data["verified"], list) or not isinstance(data["playlists"], dict):
            raise ValueError
        playlists = {
            name: {key: _count(plan[key]) for key in ("before", "add", "remove", "projected")}
            for name, plan in data["playlists"].items()
            if name in _PLAYLISTS
        }
        return {
            "started": started.astimezone(UTC).isoformat(),
            "mode": mode,
            "status": status,
            "reason": _reason(status, data["reason"]),
            **{key: _count(data[key]) for key in _METRICS},
            "calls": sum(_count(n) for n in data["calls"].values()),
            "searches": _count(data["calls"].get("search", 0)),
            "cache": _count(data["sources"].get("cache", 0)),
            "verified": [name for name in playlists if name in data["verified"] and mode == "apply"],
            "playlists": playlists,
        }
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
        raise ValueError("Invalid sync summary") from None


def load_data(path: Path) -> dict:
    """Read a consistent snapshot, releasing SQLite before processing any JSON."""
    uri = path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=0.5)) as db:
        db.execute("BEGIN")
        summaries = db.execute("SELECT summary FROM runs ORDER BY id DESC LIMIT 100").fetchall()
        pending = db.execute("SELECT count(*) FROM appends").fetchone()[0]
        cooldown = db.execute(
            "SELECT until_epoch FROM cooldowns WHERE name='spotify' AND until_epoch > unixepoch()"
        ).fetchone()
    return {
        "runs": [_run(summary) for (summary,) in summaries],
        "pending": pending,
        "cooldown_until": datetime.fromtimestamp(cooldown[0], UTC).isoformat() if cooldown else None,
    }
