"""Combine safe sync summaries with the host's read-only systemd snapshot."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .dashboard_data import load_data

_TIMER = {"active": "active", "inactive": "stopped", "failed": "stopped", "deactivating": "stopped"}
_JOB = {
    "inactive": "idle",  # A one-shot job normally exits between runs.
    "failed": "failed",
    "activating": "running",
    "active": "running",
    "deactivating": "running",
}


def schedule(path: Path, now: datetime) -> dict:
    """The host updates every 30 seconds. Discard state after three missed polls."""
    unknown = {"timer": "unknown", "job": "unknown", "next": None}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        checked = raw["checked"]
        if type(checked) is not int or not -5 <= now.timestamp() - checked <= 100:
            return unknown
        timer, job = _TIMER[raw["timer"]], _JOB[raw["job"]]
        next_us = raw["next_us"]
        if next_us is not None and (type(next_us) is not int or next_us < 0):
            return unknown
        upcoming = None
        if timer == "active" and next_us:
            upcoming = datetime.fromtimestamp(next_us / 1_000_000, UTC).isoformat()
        return {"timer": timer, "job": job, "next": upcoming}
    except (OSError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
        return unknown


def health(data: dict, now: datetime) -> tuple[str, str]:
    """Only live runs determine sync health. A successful preview cannot clear an incident."""
    live = next((r for r in data["runs"] if r["mode"] == "apply"), None)
    if data["timer"] == "stopped":
        return "error", "The sync timer is stopped. Automatic runs are paused."
    if data["job"] == "running":
        return "running", "Sync in progress. Counts reflect the last verified playlists."
    if live and live["status"] in ("failed", "blocked"):
        return "error", live["reason"]
    if data["job"] == "failed":
        return "error", "The DietPi sync service failed. Check its journal."
    if data["cooldown_until"]:
        return "warning", "Spotify requested a pause. The sync will resume on a later timer run."
    if data["pending"]:
        return "warning", "Playlist additions are awaiting verification. Check the latest run."
    if data["timer"] == "unknown" or data["job"] == "unknown":
        return "warning", "The scheduler could not be checked."
    if not live:
        return "waiting", "Waiting for the first live sync."
    if now - datetime.fromisoformat(live["started"]) > timedelta(minutes=45):
        return "warning", "No live sync has run in the last 45 minutes."
    if not data["next"]:
        return "warning", "The next sync time is unavailable."
    return "healthy", ""


def collect(database: Path, schedule_file: Path) -> dict:
    data = load_data(database)
    now = datetime.now(UTC)
    data.update(schedule(schedule_file, now))
    data["generated"] = now.isoformat()
    data["health"], data["message"] = health(data, now)
    return data
