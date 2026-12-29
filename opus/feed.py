"""Decode LRT's Opus metadata into the latest airing of each recording."""

import logging
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import requests

VILNIUS_TZ = ZoneInfo("Europe/Vilnius")
WINDOW = timedelta(hours=72)
_ENDPOINT = "https://www.lrt.lt/api/json/rds?station=opus"
_LOG = logging.getLogger(__name__)
_CREDIT = re.compile(r"\((?:feat(?:uring)?|ft|aut)\.?\s+[^()]*\)\s*", re.IGNORECASE)
_YEAR = re.compile(r"\(\d{4}\)\s*$")
_VERSION = re.compile(r"(?:radio edit|live|(?:\d{4} )?remaster(?:ed)?|[^()]{0,40}?(?:remix|mix))", re.I)


@dataclass(frozen=True, slots=True)
class Play:
    played_at: datetime
    artist: str
    title: str

    def __post_init__(self) -> None:
        if self.played_at.utcoffset() is None:
            raise ValueError("Airplay timestamps must be timezone-aware")

    @property
    def key(self) -> str:
        # Keep the existing SQLite lookup format, including its lowercasing.
        return f"{self.artist.lower()} - {self.title.lower()}"


def fetch_opus() -> list[dict]:
    """Retry transient GET failures twice, never a rejection or malformed payload."""
    for attempt in range(3):
        try:
            response = requests.get(
                f"{_ENDPOINT}&v={time.time_ns() // 1_000_000}",
                headers={"Accept": "application/json"},
                timeout=(5, 15),
            )
            response.raise_for_status()
            break
        except (requests.Timeout, requests.ConnectionError, requests.HTTPError) as exc:
            if isinstance(exc, requests.HTTPError) and (
                exc.response is None or exc.response.status_code not in {500, 502, 503, 504}
            ):
                raise
            if attempt == 2:
                raise
            _LOG.warning("LRT request failed (%s), retrying in %ds", type(exc).__name__, 2**attempt)
            time.sleep(2**attempt)
    try:
        data = response.json()
    except ValueError as exc:
        raise ValueError("LRT returned invalid JSON") from exc
    if isinstance(data, dict):
        data = next(
            (data[k] for k in ("rdsList", "rds", "data", "items") if isinstance(data.get(k), list)),
            None,
        )
    if not isinstance(data, list) or not all(isinstance(row, dict) for row in data):
        raise ValueError("Expected an LRT list of song records")
    return data


def _timestamp(value: object) -> datetime | None:
    """LRT's unzoned times are Vilnius wall time. Compare elapsed hours in UTC."""
    try:
        if isinstance(value, str):
            value = value.strip()
            if value.isdigit():
                value = int(value)
            else:
                if ":" not in value:
                    return None
                if value[4:5] == ".":
                    value = value.replace(".", "-", 2)
                stamp = datetime.fromisoformat(value)
                if stamp.tzinfo is None:
                    # Use the first occurrence of a repeated hour. Skip nonexistent times.
                    stamp = stamp.replace(tzinfo=VILNIUS_TZ)
                    if stamp.astimezone(UTC).astimezone(VILNIUS_TZ) != stamp:
                        return None
                return stamp.astimezone(UTC)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            seconds = value / 1000 if value >= 1e11 else value
            return datetime.fromtimestamp(seconds, tz=UTC)
    except (ValueError, OverflowError, OSError):
        return None
    return None


def _split_song(song: str) -> tuple[str, str] | None:
    # Prefer the explicit separator for hyphenated artist names. In compact RDS
    # entries a lowercase name particle can precede the separator (Fasil-i Jazz).
    split = re.search(r"(?<=\s)[-–—](?=\s)", song)
    # A spaced dash can also introduce a version in a compact station credit.
    if split and _VERSION.fullmatch(_YEAR.sub("", song[split.end() :]).strip()):
        split = re.search(r"[-–—](?![a-z]\s+\w+[-–—])", song[: split.start()]) or split
    split = split or re.search(r"[-–—](?![a-z]\s+\w+[-–—])", song)
    if not split:
        return None
    artist = song[: split.start()].strip()
    title = _YEAR.sub("", _CREDIT.sub("", song[split.end() :])).strip()
    return (artist, title) if artist and title else None


@dataclass(frozen=True)
class Window:
    plays: list[Play]
    span: timedelta
    valid_rows: int


def window(records: list[dict], *, now: datetime) -> Window:
    """Measure coverage before deduplication so repeated plays count toward the time span."""
    if now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    now = now.astimezone(UTC)
    cutoff = now - WINDOW
    latest: dict[str, Play] = {}
    first = now
    valid = 0
    for row in records:
        if not isinstance(row, dict):
            continue
        stamp = _timestamp(row.get("dt") or row.get("time") or row.get("timestamp"))
        song = row.get("song") or row.get("name")
        if stamp is None or not cutoff <= stamp <= now or not isinstance(song, str):
            continue
        parts = _split_song(song)
        if not parts:
            continue
        play = Play(stamp, *parts)
        valid += 1
        first = min(first, stamp)
        previous = latest.get(play.key)
        if previous is None or play.played_at > previous.played_at:
            latest[play.key] = play
    plays = sorted(latest.values(), key=lambda p: p.played_at)
    return Window(plays, plays[-1].played_at - first if plays else timedelta(), valid)


def parse_records(records: list[dict], *, now: datetime) -> list[Play]:
    """Keep the last play per key from the past 72 hours, oldest to newest."""
    return window(records, now=now).plays
