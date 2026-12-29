"""One Spotify session per run. Retry safe reads and never replay a playlist mutation."""

from __future__ import annotations

import os
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import requests
import spotipy
from spotipy.cache_handler import CacheFileHandler
from spotipy.exceptions import SpotifyException, SpotifyOauthError
from spotipy.oauth2 import SpotifyOAuth

from .store import Store

SCOPE = "playlist-modify-public"


class ScheduledOAuth(SpotifyOAuth):
    def get_auth_response(self, open_browser=None):
        raise RuntimeError("Reauthorize Spotify using the authorize command.")

    def refresh_access_token(self, refresh_token):
        try:
            return super().refresh_access_token(refresh_token)
        except SpotifyOauthError as exc:
            if exc.error == "invalid_grant":
                raise RuntimeError(
                    "Spotify rejected the refresh token (invalid_grant). Reauthorize Spotify using the authorize command."
                ) from None
            raise


def get_spotify(cache_path: Path | None = None) -> spotipy.Spotify:
    if cache_path is None:
        cache_path = Path(os.getenv("CACHE_DIR", "/data")) / ".token-cache"
    cache = CacheFileHandler(cache_path=str(cache_path))
    auth = ScheduledOAuth(scope=SCOPE, cache_handler=cache, open_browser=False, requests_timeout=10)
    if not cache.get_cached_token() and os.getenv("SPOTIPY_REFRESH_TOKEN"):
        auth.refresh_access_token(os.environ["SPOTIPY_REFRESH_TOKEN"])
    auth.get_access_token(as_dict=False)
    return spotipy.Spotify(auth_manager=auth, requests_timeout=15, retries=0, status_retries=0)


class Gateway:
    """The same method calls and counters drive the demo and the network adapter."""

    def __init__(self, client: Any, store: Store, *, read_only: bool):
        self.client = client
        self.store = store
        self.read_only = read_only
        self.calls: Counter[str] = Counter()

    def _call(self, method: str, *args, write: bool = False, **kwargs) -> dict:
        if write and self.read_only:
            raise RuntimeError("A preview cannot write to Spotify")
        if self.store.paused("spotify", int(time.time())):
            raise RuntimeError("Spotify requested a cooldown. Retry later.")
        for attempt in range(3):
            self.calls[method] += 1
            try:
                return getattr(self.client, method)(*args, **kwargs)
            except (requests.Timeout, requests.ConnectionError, SpotifyException) as exc:
                if isinstance(exc, SpotifyException):
                    if exc.http_status == 429:
                        after = (exc.headers or {}).get("Retry-After", "60")
                        delay = max(1, int(after)) if str(after).isdecimal() else 60
                        until = int(time.time()) + delay + 1
                        self.store.pause("spotify", until)
                        self.store.checkpoint()
                        raise RuntimeError(
                            f"Spotify quota exhausted. Paused until {datetime.fromtimestamp(until, UTC).isoformat()}."
                        ) from None
                    if exc.http_status not in (500, 502, 503, 504):
                        raise
                if write or attempt == 2:
                    raise
                time.sleep(2**attempt)
        raise AssertionError("unreachable")

    def search(self, query: str) -> list[dict]:
        result = self._call("search", q=query, type="track", limit=5)
        items = result["tracks"]["items"]
        if not isinstance(items, list) or any(
            not isinstance(item, dict)
            or not isinstance(item.get("uri"), str)
            or not isinstance(item.get("name"), str)
            or not isinstance(item.get("artists"), list)
            for item in items
        ):
            raise ValueError("Malformed Spotify search results")
        return items

    def track(self, uri: str) -> dict:
        return self._call("track", uri)

    def artist(self, artist_id: str) -> dict:
        return self._call("artist", artist_id)

    def playlist(self, playlist_id: str, *, fields: str) -> dict:
        return self._call("playlist", playlist_id, fields=fields)

    def playlist_items(self, playlist_id: str, **kwargs) -> dict:
        return self._call("playlist_items", playlist_id, **kwargs)

    def playlist_add_items(self, playlist_id: str, items: list[str]) -> dict:
        return self._call("playlist_add_items", playlist_id, items, write=True)

    def playlist_remove_specific_occurrences_of_items(
        self, playlist_id: str, items: list[dict], *, snapshot_id: str
    ) -> dict:
        return self._call(
            "playlist_remove_specific_occurrences_of_items",
            playlist_id,
            items,
            snapshot_id=snapshot_id,
            write=True,
        )
