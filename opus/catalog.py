"""Resolve airplay to a recording, then optionally classify its artist genres."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .feed import VILNIUS_TZ, Play
from .matching import choose, queries
from .spotify import Gateway
from .store import Store

GENRES = {"drum and bass", "drum & bass", "dnb", "uk garage", "jungle"}


def load_overrides(path: Path) -> dict[str, str | None]:
    """Curated matches live outside the database. Null suppresses a false match."""
    if not path.exists():
        return {}

    def unique_keys(pairs: list[tuple[str, str | None]]) -> dict[str, str | None]:
        if len(pairs) != len(dict(pairs)):
            raise ValueError("Duplicate key in overrides")
        return dict(pairs)

    data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_keys)
    if not isinstance(data, dict):
        raise ValueError("Expected an object mapping artist - title to track URI or null")
    overrides: dict[str, str | None] = {}
    for key, uri in data.items():
        key = key.strip().lower()
        if " - " not in key or key in overrides:
            raise ValueError("Missing or duplicate artist - title in overrides")
        if uri is not None and (
            not isinstance(uri, str) or not re.fullmatch(r"spotify:track:[A-Za-z0-9]{22}", uri)
        ):
            raise ValueError("Expected a Spotify track URI or null in overrides")
        overrides[key] = uri
    return overrides


@dataclass(frozen=True, slots=True)
class Match:
    play: Play
    uri: str | None
    source: str
    dnb: bool | None
    rank: int | None = None


class Catalog:
    def __init__(
        self,
        spotify: Gateway,
        store: Store,
        now: datetime,
        overrides: dict[str, str | None],
        *,
        classify: bool,
        retry_misses: bool = False,
    ):
        self.spotify = spotify
        self.store = store
        self.now = now
        self.day = now.astimezone(VILNIUS_TZ).date().isoformat()
        self.overrides = overrides
        self.classify = classify
        self.retry_misses = retry_misses

    def resolve(self, play: Play) -> Match:
        key = play.key
        track = None
        rank = None
        if key in self.overrides:
            uri = self.overrides[key]
            source = "manual" if uri else "ignored"
        elif uri := self.store.lookup(key):
            source = "cache"
        elif not self.retry_misses and self.store.missed(key, self.day):
            return Match(play, None, "cached miss", None)
        else:
            source = "no results"
            for query in queries(play):
                items = self.spotify.search(query)
                if items:
                    source = "unverified"
                track = choose(play, items)
                if track:
                    rank = items.index(track) + 1
                    uri = track["uri"]
                    source = "search"
                    break
            self.store.remember(key, uri, self.day, reason=source if uri is None else None)
        dnb = self._dnb(uri, track) if uri and self.classify else None
        return Match(play, uri, source, dnb, rank)

    def _dnb(self, uri: str, track: dict | None) -> bool | None:
        cached = self.store.dnb(uri)
        if cached is not None:
            return cached
        epoch = int(self.now.timestamp())
        if self.store.paused(uri, epoch):
            return None
        track = track or self.spotify.track(uri)
        unknown = not track.get("artists")
        for artist in track.get("artists") or []:
            artist_id = artist.get("id")
            if not artist_id:
                unknown = True
                continue
            genres = self.store.genres(artist_id)
            if genres is None:
                genres = self.spotify.artist(artist_id).get("genres")
                if genres is None:
                    unknown = True
                    continue
                self.store.set_genres(artist_id, genres)
            if GENRES.intersection(g.casefold() for g in genres):
                self.store.set_dnb(uri, True)
                return True
        if unknown:
            self.store.pause(uri, epoch + 86400)
            return None
        self.store.set_dnb(uri, False)
        return False
