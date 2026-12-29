"""Synchronise LRT Opus recent playlist → public Spotify playlist.
Runs once; schedule every 15 min with cron/systemd or loop container.
Resilient to minor API changes in the LRT JSON endpoint.
"""
import argparse
import os
import logging
import sqlite3
import re
import json
from pathlib import Path
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from typing import List, Tuple, Dict, Any

import requests
import sentry_sdk
import spotipy
from spotipy.cache_handler import CacheFileHandler
from spotipy.exceptions import SpotifyOauthError
from spotipy.oauth2 import SpotifyOAuth
from dotenv import load_dotenv

# ──────────────────────────────────────────────────────────────────────────────
# Configuration & setup
# ──────────────────────────────────────────────────────────────────────────────

load_dotenv()

PLAYLIST_ID = os.environ["PLAYLIST_ID"]
DNB_PLAYLIST_ID = os.getenv("PLAYLIST_DNB_ID")

VILNIUS_TZ = ZoneInfo("Europe/Vilnius")
CUTOFF_HOURS = 72
DNB_MAX_TRACKS = 100  # Keep 100 tracks in DNB playlist regardless of age
BATCH_SIZE = 100
CACHE_DB = "track_cache.sqlite3"
CACHE_PATH = ".token-cache"  
SCOPE = "playlist-modify-public"

YEAR_RE        = re.compile(r"\(\d{4}\)\s*$")      # strips "(2025)" from the tail
FEAT_RE        = re.compile(r"\((?:feat|ft)\.?\s+.*?\)\s*", re.IGNORECASE)  # strips "(feat. Artist)" from title
ART_TITLE_RE   = re.compile(r"^\s*(.*?)\s*-\s*(.*?)\s*$")  # "Artist - Title"
AND_RE         = re.compile(r"\band\b", re.I) # remove literal "and"
MULTI_SPACE_RE = re.compile(r"\s{2,}")

TICK  = "\u2705"   # ✅
CROSS = "\u274C"   # ❌
RIGHT = "\u27A4"   # ➡

if os.getenv("SENTRY_DSN"):
    sentry_sdk.init(dsn=os.getenv("SENTRY_DSN"), data_collection={"stack_frame_variables": False})

CACHE_DIR = Path(os.getenv("CACHE_DIR", "/data"))
CACHE_DB   = str(CACHE_DIR / CACHE_DB)
CACHE_PATH = str(CACHE_DIR / CACHE_PATH)

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s")

# ──────────────────────────────────────────────────────────────────────────────
#   Drum‑and‑Bass detection helpers
# ──────────────────────────────────────────────────────────────────────────────

DNB_GENRE_KEYWORDS = {"drum and bass", "drum & bass", "dnb", "uk garage", "jungle"}

def ensure_cache():
    # Get the cache path from environment or use the module-level default
    cache_dir = Path(os.getenv("CACHE_DIR", "/data"))
    cache_db = os.getenv("CACHE_DB")

    # If CACHE_DB is not set in environment, construct it from CACHE_DIR
    if not cache_db:
        cache_db = str(cache_dir / "track_cache.sqlite3")

    conn = sqlite3.connect(cache_db)
    conn.execute("CREATE TABLE IF NOT EXISTS tracks (key TEXT PRIMARY KEY, uri TEXT)")
    # Add table for tracking songs not found in Spotify
    conn.execute("""CREATE TABLE IF NOT EXISTS not_found (
        key TEXT PRIMARY KEY, 
        last_search_date TEXT
    )""")
    # Add table for caching artist genres
    conn.execute("""CREATE TABLE IF NOT EXISTS artist_genres (
        artist_id TEXT PRIMARY KEY, 
        genres TEXT
    )""")
    # Add table for caching track DNB status
    conn.execute("""CREATE TABLE IF NOT EXISTS track_dnb_status (
        uri TEXT PRIMARY KEY,
        is_dnb INTEGER,
        track_data TEXT
    )""")
    conn.commit()
    return conn


def get_cached_artist_genres(conn, artist_id: str) -> List[str] | None:
    """Get cached genres for an artist. Returns None if not cached."""
    row = conn.execute("SELECT genres FROM artist_genres WHERE artist_id=?", (artist_id,)).fetchone()
    if row and row[0]:
        # Parse JSON array back to list
        return json.loads(row[0])
    return None


def cache_artist_genres(conn, artist_id: str, genres: List[str]):
    """Cache the genres for an artist."""
    genres_json = json.dumps(genres)
    conn.execute("INSERT OR REPLACE INTO artist_genres(artist_id, genres) VALUES (?, ?)", 
                (artist_id, genres_json))
    conn.commit()


def get_cached_track_dnb_status(conn, uri: str) -> Tuple[bool, Dict[str, Any]] | None:
    """Get cached DNB status and track data for a track. Returns None if not cached."""
    row = conn.execute("SELECT is_dnb, track_data FROM track_dnb_status WHERE uri=?", (uri,)).fetchone()
    if row:
        is_dnb = bool(row[0])
        track_data = json.loads(row[1]) if row[1] else None
        return (is_dnb, track_data)
    return None


def cache_track_dnb_status(conn, uri: str, is_dnb: bool, track_data: Dict[str, Any]):
    """Cache the DNB status and track data for a track."""
    track_data_json = json.dumps(track_data)
    conn.execute("INSERT OR REPLACE INTO track_dnb_status(uri, is_dnb, track_data) VALUES (?, ?, ?)", 
                (uri, int(is_dnb), track_data_json))
    conn.commit()


def is_dnb_track(sp: spotipy.Spotify, track: Dict[str, Any], conn) -> bool | None:
    """
    Heuristically decide whether the given track is Drum‑and‑Bass.
    • Accept if any artist on the track has a genre matching DNB_GENRE_KEYWORDS.
    The expensive sp.artist() calls are cached in the database.
    """
    unknown = False
    for artist in track["artists"]:
        aid = artist.get("id")
        if not aid:
            unknown = True
            continue

        # Check database cache first
        cached_genres = get_cached_artist_genres(conn, aid)
        if cached_genres is not None:
            is_dnb = bool(set(g.lower() for g in cached_genres) & DNB_GENRE_KEYWORDS)
            if is_dnb:
                return True
            continue

        # Not in cache, make API call
        genres = sp.artist(aid).get("genres")
        if genres is None:
            unknown = True
            continue

        # Cache the full genres list
        cache_artist_genres(conn, aid, genres)

        # Check if it's DNB
        is_dnb = bool(set(g.lower() for g in genres) & DNB_GENRE_KEYWORDS)
        if is_dnb:
            return True
    return None if unknown else False

def clear_track_dnb_status_cache(conn):
    """
    Clear all cached DNB status information to force re-evaluation with updated genre keywords.
    
    Parameters:
        conn: sqlite3.Connection
            The database connection object
            
    Returns:
        int: Number of cache entries cleared
    """
    cursor = conn.execute("DELETE FROM track_dnb_status")
    conn.commit()
    return cursor.rowcount

# ──────────────────────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────────────────────

class _ScheduledOAuth(SpotifyOAuth):
    """Keep automatic refresh, but never start an interactive login in systemd."""

    def get_auth_response(self, open_browser=None):
        # Spotipy normally prompts on stdin even when open_browser=False.
        raise RuntimeError(f"Reauthorize Spotify with {SCOPE} and update {CACHE_PATH}.")

    def refresh_access_token(self, refresh_token):
        try:
            return super().refresh_access_token(refresh_token)
        except SpotifyOauthError as exc:
            if exc.error == "invalid_grant":
                raise RuntimeError(
                    "Spotify rejected the refresh token (invalid_grant). "
                    f"Reauthorize Spotify and update {CACHE_PATH}."
                ) from None
            raise


def get_spotify() -> spotipy.Spotify:
    """Use the persistent token cache, including any refresh tokens Spotify rotates."""
    cache = CacheFileHandler(cache_path=CACHE_PATH)
    oauth = _ScheduledOAuth(
        client_id=os.environ["SPOTIPY_CLIENT_ID"],
        client_secret=os.environ["SPOTIPY_CLIENT_SECRET"],
        redirect_uri=os.environ["SPOTIPY_REDIRECT_URI"],
        scope=SCOPE,
        cache_handler=cache,
        open_browser=False,
        requests_timeout=10,
    )
    # Legacy installations may have only a refresh token in .env.
    if not cache.get_cached_token() and os.getenv("SPOTIPY_REFRESH_TOKEN"):
        oauth.refresh_access_token(os.environ["SPOTIPY_REFRESH_TOKEN"])

    oauth.get_access_token(as_dict=False)  # Fail before fetching any songs.
    # Avoid replaying playlist writes after an ambiguous timeout.
    return spotipy.Spotify(auth_manager=oauth, requests_timeout=15, retries=0, status_retries=0)


def cached_lookup(conn, key):
    row = conn.execute("SELECT uri FROM tracks WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def is_recently_not_found(conn, key):
    """Check if this song was searched today and not found."""
    today = datetime.now(tz=VILNIUS_TZ).date().isoformat()
    row = conn.execute("SELECT last_search_date FROM not_found WHERE key=?", (key,)).fetchone()
    return row and row[0] == today


def cache_not_found(conn, key):
    """Mark this song as not found today."""
    today = datetime.now(tz=VILNIUS_TZ).date().isoformat()
    conn.execute("INSERT OR REPLACE INTO not_found(key, last_search_date) VALUES (?, ?)", (key, today))
    conn.commit()


def cache_store(conn, key, uri):
    conn.execute("INSERT OR REPLACE INTO tracks(key, uri) VALUES (?, ?)", (key, uri))
    # Remove from not_found table if it exists (song was found now)
    conn.execute("DELETE FROM not_found WHERE key=?", (key,))
    conn.commit()


def search_track(sp, conn, artist: str, title: str, *, return_cache_flag=False, track_details=None):
    key = f"{artist.lower()} - {title.lower()}"

    # Check positive cache first
    uri = cached_lookup(conn, key)
    if uri:
        return (uri, True) if return_cache_flag else uri

    # Check if we already searched for this today and didn't find it
    if is_recently_not_found(conn, key):
        return (None, True) if return_cache_flag else None

    artist_q = clean_artist(artist)
    title_q = clean_artist(title)

    # First attempt: search with all artists
    res = sp.search(q=f'track:"{title_q}" artist:"{artist_q}"', type="track", limit=1)
    items = res.get("tracks", {}).get("items", [])
    
    # If no results and there are multiple artists (contains commas, 'and', '&', 'Vs', or '/')
    if not items and (',' in artist or ' and ' in artist.lower() or ' & ' in artist or ' Vs ' in artist or '/' in artist):
        # Extract first artist (before first comma, 'and', '&', 'Vs', or '/')
        first_artist = artist.split(',')[0].split(' and ')[0].split(' & ')[0].split(' Vs ')[0].split('/')[0].strip()
        first_artist_q = clean_artist(first_artist)
        
        # Try again with just the first artist
        res = sp.search(q=f'track:"{title_q}" artist:"{first_artist_q}"', type="track", limit=1)
        items = res.get("tracks", {}).get("items", [])
    
    if items:
        uri = items[0]["uri"]
        if track_details is not None and items[0].get("artists"):
            track_details[uri] = items[0]
        cache_store(conn, key, uri)          # insert into SQLite
        return (uri, False) if return_cache_flag else uri

    # Cache that we didn't find this song today
    cache_not_found(conn, key)
    return (None, False) if return_cache_flag else None

# ──────────────────────────────────────────────────────────────────────────────
# LRT Opus JSON handling (robust to schema drift)
# ──────────────────────────────────────────────────────────────────────────────

def fetch_opus() -> List[Dict[str, Any]]:
    """Download recent RDS payload from LRT Opus and return the raw list of items.
    The endpoint occasionally changes field names; we try a few fall‑backs.
    """
    ts_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    url   = f"https://www.lrt.lt/api/json/rds?station=opus&v={ts_ms}"
    logging.info("Fetching LRT data: %s", url)
    resp = requests.get(url, timeout=10, headers={"Accept": "application/json"})
    resp.raise_for_status()
    try:
        data = resp.json()
    except ValueError:
        logging.error("LRT endpoint returned non‑JSON payload: %s", resp.text[:200])
        return []

    # Common top‑level keys we have seen over the years
    for key in ("rdsList", "rds", "data", "items"):
        if key in data and isinstance(data[key], list):
            return data[key]

    # Some deployments just return the list itself
    if isinstance(data, list):
        return data

    logging.error("Unable to locate song list in JSON: keys=%s", list(data.keys())[:10])
    return []


def _parse_dt(dt_raw: Any) -> datetime | None:
    """Return timezone-aware datetime (Europe/Vilnius) or None on failure."""
    if isinstance(dt_raw, (int, float)):
        return datetime.fromtimestamp(dt_raw / 1000, tz=VILNIUS_TZ)

    if not isinstance(dt_raw, str):
        return None

    dt_raw = dt_raw.strip()

    # Current format: "2025.05.26 15:51"
    try:
        return datetime.strptime(dt_raw, "%Y.%m.%d %H:%M").replace(tzinfo=VILNIUS_TZ)
    except ValueError:
        pass

    return None


def parse_records(records: List[Dict[str, Any]]) -> List[Tuple[datetime, str, str]]:
    """Return (timestamp, artist, title) tuples — last 72 h, de-duplicated."""
    cutoff  = datetime.now(tz=VILNIUS_TZ) - timedelta(hours=CUTOFF_HOURS)
    latest: list[tuple[datetime, str, str]] = []

    for item in records:
        ts = _parse_dt(item.get("dt") or item.get("time") or item.get("timestamp"))
        if not ts or ts < cutoff:
            continue

        raw_song = (item.get("song") or item.get("name") or "").strip()
        if not raw_song:
            continue

        # Split on the *first* hyphen "Artist - Title".
        m = ART_TITLE_RE.match(raw_song)
        if not m:
            # give up if we can't recognise the pattern
            continue
        artist, title = m.groups()

        # Remove trailing "(2024)" and "(feat. Artist)" parts
        title = YEAR_RE.sub("", title).strip()
        title = FEAT_RE.sub("", title).strip()

        latest.append((ts, artist, title))

    # de-dupe in time order (keep earliest instance per song)
    seen, unique = set(), []
    for ts, art, tit in sorted(latest, key=lambda x: x[0]):
        key = f"{art.lower()} - {tit.lower()}"
        if key not in seen:
            unique.append((ts, art, tit))
            seen.add(key)

    return unique

# ──────────────────────────────────────────────────────────────────────────────
# Spotify helpers
# ──────────────────────────────────────────────────────────────────────────────


def clean_artist(a: str) -> str:
    """Remove the word 'and' and preserve whitespace (case‑insensitive)."""
    if "GandG" in a:
        a = a.replace("GandG", "G&G")
    cleaned = AND_RE.sub("", a)
    return cleaned.strip()


def playlist_snapshot(sp, playlist_id: str) -> List[Tuple[int, datetime | None, str]]:
    """Get current playlist snapshot with positions, timestamps, and URIs."""
    items, pos = [], 0
    page = sp.playlist_items(playlist_id, additional_types=["track"])
    expected = page.get("total")
    while page:
        for it in page["items"]:
            if "item" not in it and "track" not in it:
                raise ValueError("Unexpected Spotify playlist format")
            track = it.get("item") or it.get("track")
            if track and (track.get("uri") or "").startswith("spotify:track:"):
                added = it.get("added_at")
                added_at = datetime.fromisoformat(added).astimezone(VILNIUS_TZ) if added else None
                items.append((pos, added_at, track["uri"]))
            pos += 1
        page = sp.next(page)
    if expected is not None and pos != expected:
        raise ValueError("Spotify playlist changed during pagination. Retry the sync.")
    return items


def remove_old(sp, snapshot, playlist_id: str, cutoff_hours: int = CUTOFF_HOURS,
               max_tracks: int | None = None, *, dry_run=False):
    """Remove expired tracks or trim to the newest max_tracks, keeping undated entries."""
    dated = [row for row in snapshot if row[1] is not None]
    if max_tracks is not None:
        count = max(0, len(snapshot) - max_tracks)
        expired = sorted(dated, key=lambda row: row[1])[:count]
    else:
        cutoff = datetime.now(tz=VILNIUS_TZ) - timedelta(hours=cutoff_hours)
        expired = [row for row in dated if row[1] < cutoff]

    if dry_run:
        return len(expired)

    # Deleting from the end keeps all positions in later requests valid.
    expired.sort(key=lambda row: row[0], reverse=True)
    for start in range(0, len(expired), BATCH_SIZE):
        removals = {}
        for pos, _, uri in expired[start:start + BATCH_SIZE]:
            removals.setdefault(uri, []).append(pos)
        payload = [{"uri": uri, "positions": sorted(pos)} for uri, pos in removals.items()]
        sp.playlist_remove_specific_occurrences_of_items(playlist_id, payload)
    return len(expired)


def add_new(sp, uris, playlist_id: str):
    """Add new tracks to the playlist."""
    added = 0
    for chunk in (uris[i : i + BATCH_SIZE] for i in range(0, len(uris), BATCH_SIZE)):
        sp.playlist_add_items(playlist_id, chunk)
        added += len(chunk)
    return added


def log_song(action: str, artist: str, title: str, note: str = "", is_dnb: bool = False) -> None:
    """Uniform per-song debug line."""
    logging.info("%s %-35s – %-35s %-18s %s", action, artist[:35], title[:35], note, "DnB" if is_dnb else "--")

def sync_playlist(sp, playlist_id, uris, *, max_tracks=None, dry_run=False):
    """Append missing songs before cleanup, so failed additions leave old songs intact."""
    snapshot = playlist_snapshot(sp, playlist_id)
    existing = {uri for _, _, uri in snapshot}
    wanted = list(dict.fromkeys(uris))
    if max_tracks is not None:
        wanted = wanted[-max_tracks:]
    missing = [uri for uri in wanted if uri not in existing]
    added = len(missing) if dry_run else add_new(sp, missing, playlist_id)
    if max_tracks is None:
        # Keep songs still in the LRT window, including recent repeat plays.
        keep = set(wanted)
        snapshot = [row for row in snapshot if row[2] not in keep]
    else:
        # Appending at the end leaves the original positions intact.
        max_tracks -= added
    removed = remove_old(sp, snapshot, playlist_id, max_tracks=max_tracks, dry_run=dry_run)
    return added, removed


# ──────────────────────────────────────────────────────────────────────────────
# Main flow
# ──────────────────────────────────────────────────────────────────────────────

def main(*, dry_run=False):
    sp = get_spotify()
    conn = ensure_cache()

    if os.getenv("CLEAR_DNB_CACHE", "").lower() in ("1", "true", "yes"):
        cleared = clear_track_dnb_status_cache(conn)
        logging.info("Cleared %d DNB status cache entries", cleared)

    records = parse_records(fetch_opus())
    logging.info("Fetched %d recent records", len(records))

    new_uris, new_dnb_uris, misses = [], [], []
    track_details = {}

    for _, artist, title in records:
        uri, from_cache = search_track(
            sp, conn, artist, title, return_cache_flag=True, track_details=track_details
        )

        if uri:
            where = "CACHE" if from_cache else "SPOTIFY"

            # Check if we have DNB status cached
            cached_dnb_info = get_cached_track_dnb_status(conn, uri)

            if cached_dnb_info:
                # Use cached DNB status and track data
                is_dnb, track = cached_dnb_info
                where += "+DNB_CACHE"
            else:
                # Get track details for DNB detection
                track = track_details.pop(uri, None) or sp.track(uri)
                is_dnb = is_dnb_track(sp, track, conn)
                # Cache the DNB status and track data
                if is_dnb is not None:
                    cache_track_dnb_status(conn, uri, is_dnb, track)

            log_song(TICK, artist, title, f"found ({where})", is_dnb)
            new_uris.append(uri)
            if is_dnb:
                new_dnb_uris.append(uri)
        else:
            log_song(CROSS, artist, title, "not found")
            misses.append(f"{artist} – {title}")

    if not new_uris:
        logging.warning("No matched LRT songs. Skipping playlist changes.")
        return

    if dry_run:
        logging.info("DRY RUN. The following counts are planned changes only.")
    added, removed = sync_playlist(sp, PLAYLIST_ID, new_uris, dry_run=dry_run)
    dnb_added, dnb_removed = 0, 0
    if DNB_PLAYLIST_ID and new_dnb_uris:
        dnb_added, dnb_removed = sync_playlist(
            sp, DNB_PLAYLIST_ID, new_dnb_uris, max_tracks=DNB_MAX_TRACKS, dry_run=dry_run
        )

    summary = (
        f"\n{RIGHT}  **SYNC SUMMARY**  {RIGHT}\n"
        f"  Main playlist:\n"
        f"    Added      : {added}\n"
        f"    Removed    : {removed}\n"
    )

    if DNB_PLAYLIST_ID:
        summary += (
            f"  DNB playlist:\n"
            f"    Added      : {dnb_added}\n"
            f"    Removed    : {dnb_removed}\n"
        )

    summary += f"  Not found  : {len(misses)}\n"

    logging.info(summary.rstrip())
    if misses:
        logging.info("Missing: %s", "; ".join(misses))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Update caches and preview playlist changes")
    try:
        main(dry_run=parser.parse_args().dry_run)
    except Exception:
        logging.exception("Fatal error")
        raise
